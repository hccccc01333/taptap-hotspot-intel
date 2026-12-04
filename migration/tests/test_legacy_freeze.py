"""migration/legacy_freeze.py 的测试。

覆盖：计划读取/坏计划、任务状态解析、V3 库指纹未变、安全动作白名单、
禁止删库（静态 + 行为）、dry-run、幂等、V4 未就绪时阻断、写权冻结只给命令。
"""
from __future__ import annotations

import ast
import json
import tempfile
import unittest
from pathlib import Path

from migration.legacy_freeze import (
    ACTIONS_BY_CHAIN,
    DEFAULT_PLAN,
    ENV_FLAG,
    PLAN_SCHEMA_PREFIX,
    ROOT,
    SAFE_ACTIONS,
    V3_TASK,
    V4_TASK,
    FreezeError,
    PlanError,
    UnsafeAction,
    apply_safe_freezes,
    check_status,
    compare_fingerprint,
    fingerprint_file,
    freeze_write_instructions,
    normalize_task_state,
    query_scheduled_tasks,
    read_plan,
)

PLAN_SCHEMA = f'{PLAN_SCHEMA_PREFIX}-v0.1'


def make_chain(chain_id: str, **overrides):
    item = {
        'id': chain_id,
        'capability': '能力',
        'v3': 'v3/example.py',
        'v4': 'v4/example.py',
        'disposition': 'V3 保留；V4 冻结',
        'action': 'keep_v3_freeze_v4',
        'delete_data': False,
        'note': '',
    }
    item.update(overrides)
    return item


def write_plan(tmp: str | Path, chains=None, *, schema=PLAN_SCHEMA) -> Path:
    payload = {
        'schema': schema,
        'generated_at': '2026-12-04T21:00:00+08:00',
        'scope': '测试计划',
        'chains': chains if chains is not None else [
            make_chain('D1'),
            make_chain('D4', disposition='V3 保留写权'),
            make_chain('D5', action='review'),
            make_chain('D8'),
        ],
    }
    path = Path(tmp) / 'legacy_freeze.json'
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    return path


def write_db(tmp: str | Path, payload: bytes = b'sqlite-fake-bytes') -> Path:
    path = Path(tmp) / 'agent.sqlite3'
    path.write_bytes(payload)
    return path


def baseline_of(path: Path) -> dict:
    fp = fingerprint_file(path)
    return {'size': fp['size'], 'mtime': fp['mtime'], 'sha256': fp['sha256']}


class FakeTasks:
    """伪计划任务源：可注入到 check_status / apply_safe_freezes。"""

    def __init__(self, states):
        self.states = states  # 共享引用：外部改动（如停用任务）立刻可见
        self.calls: list[list[str]] = []

    def __call__(self, names):
        self.calls.append(list(names))
        return {name: {'state': self.states.get(name, 'NotFound')} for name in names}


class FakePowerShell:
    """记录命令；按需模拟停用任务。"""

    def __init__(self, on_call=None):
        self.calls: list[str] = []
        self._on_call = on_call

    def __call__(self, script, **_kwargs):
        self.calls.append(script)
        if self._on_call is not None:
            self._on_call(script)
        return 'ok'


# --------------------------------------------------------------------------
# 计划读取
# --------------------------------------------------------------------------


class ReadPlanTests(unittest.TestCase):
    def test_reads_real_plan_with_ten_chains(self) -> None:
        plan = read_plan(DEFAULT_PLAN, root=ROOT)
        self.assertEqual(plan['count'], 10)
        ids = [chain['id'] for chain in plan['chains']]
        self.assertEqual(ids, [f'D{i}' for i in range(1, 11)])
        for chain in plan['chains']:
            self.assertFalse(chain['delete_data'])
            self.assertIn('disposition', chain)
            self.assertIn('action', chain)
            self.assertEqual(chain['status'], 'unchecked')
        by_id = {chain['id']: chain for chain in plan['chains']}
        self.assertEqual(by_id['D4']['safe_actions'], ['freeze_v3_writes'])
        self.assertEqual(by_id['D8']['safe_actions'], ['disable_scheduler'])
        self.assertEqual(by_id['D5']['action'], 'review')
        self.assertEqual(by_id['D1']['safe_actions'], [])

    def test_missing_file_raises_plan_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(PlanError):
                read_plan(Path(tmp) / 'nope.json')

    def test_bad_json_raises_plan_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'legacy_freeze.json'
            path.write_text('{not json', encoding='utf-8')
            with self.assertRaises(PlanError):
                read_plan(path)

    def test_delete_data_true_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_plan(tmp, [make_chain('D1', delete_data=True)])
            with self.assertRaises(PlanError) as ctx:
                read_plan(path)
            self.assertIn('delete_data', str(ctx.exception))

    def test_missing_required_field_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            broken = make_chain('D1')
            broken.pop('action')
            path = write_plan(tmp, [broken])
            with self.assertRaises(PlanError):
                read_plan(path)

    def test_missing_delete_data_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            broken = make_chain('D1')
            broken.pop('delete_data')
            path = write_plan(tmp, [broken])
            with self.assertRaises(PlanError):
                read_plan(path)

    def test_duplicate_ids_are_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_plan(tmp, [make_chain('D1'), make_chain('D1')])
            with self.assertRaises(PlanError):
                read_plan(path)

    def test_empty_chain_list_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_plan(tmp, [])
            with self.assertRaises(PlanError):
                read_plan(path)

    def test_schema_mismatch_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_plan(tmp, schema='something-else-v9')
            with self.assertRaises(PlanError):
                read_plan(path)

    def test_destructive_action_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = write_plan(tmp, [make_chain('D1', action='delete_v3_database')])
            with self.assertRaises(UnsafeAction):
                read_plan(path)


# --------------------------------------------------------------------------
# 计划任务状态解析
# --------------------------------------------------------------------------


class TaskStateTests(unittest.TestCase):
    def test_normalize_aliases(self) -> None:
        self.assertEqual(normalize_task_state('ready'), 'Ready')
        self.assertEqual(normalize_task_state(' Disabled '), 'Disabled')
        self.assertEqual(normalize_task_state({'state': 'Running'}), 'Running')
        self.assertEqual(normalize_task_state(None), 'NotFound')
        self.assertEqual(normalize_task_state(''), 'Unknown')
        self.assertEqual(normalize_task_state('bogus'), 'Unknown')

    def test_query_parses_powershell_json(self) -> None:
        payload = json.dumps([
            {'name': V3_TASK, 'state': 'Disabled'},
        ])
        tasks = query_scheduled_tasks((V3_TASK, V4_TASK), runner=lambda names: payload)
        self.assertEqual(tasks[V3_TASK]['state'], 'Disabled')
        self.assertTrue(tasks[V3_TASK]['exists'])
        self.assertEqual(tasks[V4_TASK]['state'], 'NotFound')
        self.assertFalse(tasks[V4_TASK]['exists'])

    def test_query_rejects_bad_task_name(self) -> None:
        with self.assertRaises(FreezeError):
            query_scheduled_tasks(("x'; Remove-Item -Recurse C:\\; '",),
                                  runner=lambda names: [])


# --------------------------------------------------------------------------
# V3 库指纹
# --------------------------------------------------------------------------


class DbFingerprintTests(unittest.TestCase):
    def test_unchanged_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = write_db(tmp)
            live = fingerprint_file(db)
            self.assertEqual(live['sha256'], fingerprint_file(db)['sha256'])
            result = compare_fingerprint(live, baseline_of(db))
        self.assertTrue(result['unchanged'])
        self.assertEqual(result['mismatches'], [])

    def test_size_and_hash_changes_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = write_db(tmp)
            baseline = baseline_of(db)
            db.write_bytes(b'sqlite-fake-bytes-plus-more')
            live = fingerprint_file(db)
            result = compare_fingerprint(live, baseline)
        self.assertFalse(result['unchanged'])
        fields = {item['field'] for item in result['mismatches']}
        self.assertIn('size', fields)
        self.assertIn('sha256', fields)

    def test_missing_db_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            baseline = {'size': 1, 'mtime': '2026-12-03T20:49:53+08:00',
                        'sha256': '0' * 64}
            status = check_status(
                read_plan(write_plan(tmp)),
                tasks={V3_TASK: 'Disabled', V4_TASK: 'Ready'},
                env={}, db_path=Path(tmp) / 'missing.sqlite3',
                db_baseline=baseline)
        self.assertFalse(status['checks']['v3_db']['unchanged'])
        self.assertFalse(status['gate_ok'])
        self.assertIn('v3_db', status['blocked_by'])


# --------------------------------------------------------------------------
# 状态核对
# --------------------------------------------------------------------------


class CheckStatusTests(unittest.TestCase):
    def _status(self, tmp, *, v3='Disabled', v4='Ready', env=None):
        db = write_db(tmp)
        return check_status(
            read_plan(write_plan(tmp)),
            tasks={V3_TASK: v3, V4_TASK: v4},
            env={} if env is None else env,
            db_path=db, db_baseline=baseline_of(db),
        )

    def test_chain_statuses_and_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status = self._status(tmp)
        by_id = {chain['id']: chain for chain in status['chains']}
        self.assertEqual(by_id['D1']['status'], 'no_safe_action')
        self.assertEqual(by_id['D4']['status'], 'safe_to_apply')
        self.assertEqual(by_id['D5']['status'], 'manual_review')
        self.assertEqual(by_id['D8']['status'], 'satisfied')
        self.assertTrue(by_id['D8']['executed'])
        self.assertFalse(by_id['D4']['executed'])
        self.assertIn('Enable-ScheduledTask', by_id['D8']['reversible'][0])
        summary = status['summary']
        self.assertEqual(summary['total'], 4)
        self.assertEqual(summary['satisfied'], 1)
        self.assertEqual(summary['safe_to_apply'], 1)
        self.assertEqual(summary['manual_review'], 1)
        self.assertEqual(summary['no_safe_action'], 1)
        self.assertTrue(status['gate_ok'])
        self.assertEqual(status['checked_at'][-6:], '+08:00')

    def test_flag_enabled_marks_chain_satisfied(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status = self._status(tmp, env={ENV_FLAG: '1'})
        by_id = {chain['id']: chain for chain in status['chains']}
        self.assertEqual(by_id['D4']['status'], 'satisfied')
        self.assertTrue(status['checks']['v3_delivery_frozen']['enabled'])

    def test_v4_not_ready_blocks_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            status = self._status(tmp, v4='Disabled')
        self.assertFalse(status['gate_ok'])
        self.assertIn('v4_task', status['blocked_by'])
        self.assertFalse(status['checks']['v4_task']['ok'])
        self.assertTrue(status['checks']['v4_task']['exists'])

    def test_db_changed_blocks_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = write_db(tmp)
            baseline = baseline_of(db)
            db.write_bytes(b'changed-after-baseline')
            status = check_status(
                read_plan(write_plan(tmp)),
                tasks={V3_TASK: 'Disabled', V4_TASK: 'Ready'}, env={},
                db_path=db, db_baseline=baseline)
        self.assertFalse(status['gate_ok'])
        self.assertIn('v3_db', status['blocked_by'])


# --------------------------------------------------------------------------
# 安全执行
# --------------------------------------------------------------------------


class ApplySafeFreezesTests(unittest.TestCase):
    def _plan(self, tmp):
        return read_plan(write_plan(tmp))

    def test_whitelist_is_exactly_two_actions(self) -> None:
        self.assertEqual(SAFE_ACTIONS, ('disable_scheduler', 'freeze_v3_writes'))
        declared = {action for actions in ACTIONS_BY_CHAIN.values() for action in actions}
        self.assertTrue(declared <= set(SAFE_ACTIONS))

    def test_unknown_action_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = self._plan(tmp)
            with self.assertRaises(UnsafeAction):
                apply_safe_freezes(plan, actions=['delete_database'])

    def test_action_without_chain_declaration_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = read_plan(write_plan(tmp, [make_chain('D1')]))
            with self.assertRaises(UnsafeAction):
                apply_safe_freezes(plan, actions=['freeze_v3_writes'])

    def test_dry_run_does_not_touch_system(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = write_db(tmp)
            plan = self._plan(tmp)
            shell = FakePowerShell()
            report = apply_safe_freezes(
                plan, dry_run=True,
                tasks={V3_TASK: 'Ready', V4_TASK: 'Ready'}, env={},
                db_path=db, db_baseline=baseline_of(db), powershell=shell)
            self.assertTrue(Path(db).exists())
        self.assertTrue(report['dry_run'])
        self.assertEqual(report['applied'], [])
        self.assertEqual(shell.calls, [])
        results = {item['action']: item for item in report['results']}
        self.assertEqual(results['disable_scheduler']['result'], 'would_disable')
        self.assertFalse(results['disable_scheduler']['applied'])
        self.assertIsNone(report['status_after'])
        guarantees = report['guarantees']
        self.assertEqual(guarantees['files_deleted'], 0)
        self.assertFalse(guarantees['database_modified'])
        self.assertFalse(guarantees['env_var_persisted'])

    def test_disable_scheduler_applies_once_then_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = write_db(tmp)
            plan = self._plan(tmp)
            states = {V3_TASK: 'Ready', V4_TASK: 'Ready'}
            tasks = FakeTasks(states)
            shell = FakePowerShell(
                on_call=lambda script: states.__setitem__(V3_TASK, 'Disabled'))
            first = apply_safe_freezes(
                plan, tasks=states, env={}, task_runner=tasks,
                db_path=db, db_baseline=baseline_of(db), powershell=shell,
                verify_after=False)
            second = apply_safe_freezes(
                plan, tasks=states, env={}, task_runner=tasks,
                db_path=db, db_baseline=baseline_of(db), powershell=shell,
                verify_after=False)
        first_result = {item['action']: item for item in first['results']}
        self.assertEqual(first_result['disable_scheduler']['result'], 'disabled')
        self.assertTrue(first_result['disable_scheduler']['applied'])
        self.assertEqual(len(shell.calls), 1)
        self.assertIn('Disable-ScheduledTask', shell.calls[0])
        self.assertIn(V3_TASK, shell.calls[0])
        self.assertNotIn('Remove-Item', shell.calls[0])
        self.assertEqual(first['applied'], ['disable_scheduler'])
        second_result = {item['action']: item for item in second['results']}
        self.assertEqual(second_result['disable_scheduler']['result'],
                         'already_disabled')
        self.assertEqual(len(shell.calls), 1)
        self.assertEqual(second['applied'], [])

    def test_disable_blocked_when_v4_not_ready(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = write_db(tmp)
            plan = self._plan(tmp)
            shell = FakePowerShell()
            report = apply_safe_freezes(
                plan, tasks={V3_TASK: 'Ready', V4_TASK: 'Disabled'}, env={},
                db_path=db, db_baseline=baseline_of(db), powershell=shell,
                verify_after=False)
            with self.assertRaises(UnsafeAction):
                apply_safe_freezes(
                    plan, tasks={V3_TASK: 'Ready', V4_TASK: 'Disabled'}, env={},
                    db_path=db, db_baseline=baseline_of(db), powershell=shell,
                    verify_after=False, strict=True)
        self.assertEqual(shell.calls, [])
        results = {item['action']: item for item in report['results']}
        self.assertEqual(results['disable_scheduler']['result'], 'blocked')
        self.assertIn('ArkIntelV4Daily', results['disable_scheduler']['detail'])
        self.assertEqual(report['blocked'], ['disable_scheduler'])

    def test_disable_blocked_when_db_changed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = write_db(tmp)
            baseline = baseline_of(db)
            db.write_bytes(b'mutated')
            shell = FakePowerShell()
            report = apply_safe_freezes(
                self._plan(tmp), tasks={V3_TASK: 'Ready', V4_TASK: 'Ready'},
                env={}, db_path=db, db_baseline=baseline, powershell=shell,
                verify_after=False)
        results = {item['action']: item for item in report['results']}
        self.assertEqual(results['disable_scheduler']['result'], 'blocked')
        self.assertEqual(shell.calls, [])

    def test_freeze_writes_instruction_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = write_db(tmp)
            env: dict[str, str] = {}
            report = apply_safe_freezes(
                self._plan(tmp), tasks={V3_TASK: 'Disabled', V4_TASK: 'Ready'},
                env=env, db_path=db, db_baseline=baseline_of(db),
                powershell=FakePowerShell())
            enabled_report = apply_safe_freezes(
                self._plan(tmp), tasks={V3_TASK: 'Disabled', V4_TASK: 'Ready'},
                env={ENV_FLAG: '1'}, db_path=db, db_baseline=baseline_of(db),
                powershell=FakePowerShell())
        result = {item['action']: item for item in report['results']}['freeze_v3_writes']
        self.assertEqual(result['result'], 'instruction_only')
        self.assertFalse(result['applied'])
        self.assertFalse(result['persisted'])
        self.assertFalse(result['instructions']['persisted'])
        self.assertEqual(result['instructions']['env_var'], ENV_FLAG)
        self.assertIn(ENV_FLAG, result['instructions']['session_powershell'])
        self.assertIn('Remove-Item', result['instructions']['rollback'])
        self.assertEqual(env, {})  # 没有往真实/传入的环境映射里写
        enabled = {i['action']: i for i in enabled_report['results']}['freeze_v3_writes']
        self.assertEqual(enabled['result'], 'already_enabled')

    def test_apply_never_deletes_or_rewrites_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = write_db(tmp)
            before = fingerprint_file(db)
            plan = self._plan(tmp)
            report = apply_safe_freezes(
                plan, tasks={V3_TASK: 'Disabled', V4_TASK: 'Ready'}, env={},
                db_path=db, db_baseline=baseline_of(db),
                powershell=FakePowerShell())
            after = fingerprint_file(db)
            self.assertTrue(Path(db).exists())
        self.assertEqual(before['size'], after['size'])
        self.assertEqual(before['mtime'], after['mtime'])
        self.assertEqual(before['sha256'], after['sha256'])
        self.assertEqual(report['guarantees']['files_deleted'], 0)
        self.assertFalse(report['guarantees']['database_modified'])

    def test_module_has_no_destructive_calls(self) -> None:
        source = (ROOT / 'migration' / 'legacy_freeze.py').read_text(encoding='utf-8')
        tree = ast.parse(source)
        forbidden = {'unlink', 'rmtree', 'remove', 'rmdir', 'truncate', 'drop'}
        offenders: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in forbidden:
                    offenders.append(f'{node.func.attr}@L{node.lineno}')
        self.assertEqual(offenders, [])

    def test_real_plan_safe_apply_on_disabled_v3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = write_db(tmp)
            plan = read_plan(DEFAULT_PLAN, root=ROOT)
            report = apply_safe_freezes(
                plan, tasks={V3_TASK: 'Disabled', V4_TASK: 'Ready'}, env={},
                db_path=db, db_baseline=baseline_of(db),
                powershell=FakePowerShell())
        results = {item['action']: item for item in report['results']}
        self.assertEqual(results['disable_scheduler']['result'], 'already_disabled')
        self.assertEqual(results['freeze_v3_writes']['result'], 'instruction_only')
        self.assertEqual(report['applied'], [])
        self.assertEqual(len(report['results']), 2)

    def test_instructions_helper_is_inert(self) -> None:
        instructions = freeze_write_instructions()
        self.assertFalse(instructions['persisted'])
        self.assertEqual(instructions['env_var'], ENV_FLAG)
        self.assertIn('session_powershell', instructions)
        self.assertIn('rollback', instructions)


if __name__ == '__main__':
    unittest.main()
