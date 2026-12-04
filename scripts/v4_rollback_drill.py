"""V4.27 回滚演练：关闭 V4 调度、恢复默认 V3、回滚状态文件、确认不触碰 data/v3。

这不是「真跑一次生产回滚」，而是在离线环境里把回滚步骤**逐条执行并留证**：

1. 升级前：生产默认 V3，V4 调度关闭；保存可回滚的状态快照；
2. 升级后：打开 V4 调度并在途执行（用一个抛 KeyboardInterrupt 的假运行器
   模拟运维中断/进程被杀，状态文件停留在 ``running``）；
3. 停止：调用 ``v4_runtime.stop_scheduler``，在途任务转 ``interrupted``；
4. 验证停止生效：再跑一轮必须退出码 4、运行器 0 次调用、不产生 V4 产物；
5. 恢复默认 V3：写入生产开关（default=V3、auto_publish=false），并用
   ``release.gate`` 的 G6 语义复核（只读，不修改 release/）；
6. 状态文件回滚：用升级前快照覆盖状态文件，校验与快照一致；
7. 数据边界：演练前后对真实 ``data/v3`` 与模拟 V3 目录做只读元数据指纹比对。

用法::

    python -X utf8 scripts/v4_rollback_drill.py
    python -X utf8 scripts/v4_rollback_drill.py --out docs_local/evaluations/v4.27-rollback-drill

退出码：0=全部检查通过；1=存在未通过的检查。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import scripts.v4_runtime as runtime  # noqa: E402
from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402
from release.gate import EVIDENCE_SCHEMA, evaluate  # noqa: E402

SCHEMA = 'v4.27-rollback-drill-v0.1'
DEFAULT_OUT = 'docs_local/evaluations/v4.27-rollback-drill'
BASE_NOW = datetime(2026, 12, 4, 16, 0, tzinfo=runtime.TZ)


class CountingRunner:
    """成功但计数的假运行器：用于证明「停止后一次都没跑」。"""

    kind = 'drill-counting'

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, job, context):
        self.calls.append(job.id)
        return runtime.JobResult.success(provider_calls=1, estimated_cost_cny=0.01,
                                         elapsed_seconds=0.01)


class InterruptingRunner:
    """模拟在途进程被 Ctrl+C / 被杀：只抛 KeyboardInterrupt，不写任何产物。"""

    kind = 'drill-interrupt'

    def __init__(self) -> None:
        self.calls: list[str] = []

    def __call__(self, job, context):
        self.calls.append(job.id)
        raise KeyboardInterrupt('演练：模拟运维中断')


def tree_fingerprint(root: Path) -> dict[str, Any]:
    """只读元数据指纹（相对路径/大小/mtime）；不读取 600MB 级数据库内容。"""
    root = Path(root)
    if not root.exists():
        return {'exists': False, 'file_count': 0, 'bytes': 0, 'files': {}}
    files: dict[str, list[int]] = {}
    total = 0
    for path in sorted(root.rglob('*')):
        if not path.is_file():
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        files[path.relative_to(root).as_posix()] = [stat.st_size, stat.st_mtime_ns]
        total += stat.st_size
    return {'exists': True, 'file_count': len(files), 'bytes': total, 'files': files}


def fingerprint_digest(snapshot: dict[str, Any]) -> str:
    canonical = json.dumps(snapshot, ensure_ascii=False, sort_keys=True,
                           separators=(',', ':'))
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:16]


def state_digest(state: dict[str, Any]) -> str:
    canonical = json.dumps(state, ensure_ascii=False, sort_keys=True,
                           separators=(',', ':'))
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:16]


def _check(checks: list[dict[str, Any]], check_id: str, title: str,
           ok: bool, evidence: Any) -> None:
    checks.append({'id': check_id, 'title': title, 'ok': bool(ok),
                   'evidence': evidence})


def _write_plan(path: Path) -> None:
    payload = {
        'schema': runtime.SCHEMA_PLAN,
        'name': 'v4.27-rollback-drill',
        'defaults': {
            'max_attempts': 2,
            'timeout_seconds': 300,
            'max_concurrency': 1,
            'backoff_seconds': 30,
            'backoff_factor': 2,
            'backoff_max_seconds': 120,
            'out_root': 'out',
            'delivery_dir': 'deliveries',
        },
        'jobs': [
            {'id': 'evt_70', 'title': '明日方舟 制作组通讯#70期',
             'event_type': 'patch', 'planner': 'template'},
            {'id': 'evt_71', 'title': '明日方舟 新活动上线',
             'event_type': 'event', 'planner': 'template',
             'depends_on': ['evt_70']},
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                    encoding='utf-8')


def _g6_status(production: dict[str, Any]) -> tuple[str, str]:
    """复用发布门禁的 G6 判定（只读；其余门禁不评估）。"""
    evidence = {'schema': EVIDENCE_SCHEMA,
                'tests': {}, 'shadow': {}, 'review': {},
                'production': production, 'rollback': {},
                'cost_latency': {}, 'data': {}}
    result = evaluate(evidence)
    row = next(item for item in result['gates'] if item['gate_id'] == 'G6')
    return row['status'], row['reason']


def run_drill(out_dir: Path, *, now: datetime = BASE_NOW) -> dict[str, Any]:
    """执行演练并返回结构化结果（报告由调用方写出）。"""
    out_dir = Path(out_dir)
    work = out_dir / 'work'
    if work.exists():
        shutil.rmtree(work)
    for sub in ('backup', 'config', 'data/v3/experiments', 'runtime'):
        (work / sub).mkdir(parents=True, exist_ok=True)
    (work / 'data' / 'v3' / 'agent.sqlite3').write_bytes(
        b'V3 sentinel: drill must not touch this file\n')
    (work / 'data' / 'v3' / 'experiments' / 'note.txt').write_text(
        'V3 实验产物占位\n', encoding='utf-8')
    checks: list[dict[str, Any]] = []
    base_now = runtime.as_tz(now) or BASE_NOW

    real_v3_before = tree_fingerprint(ROOT / 'data' / 'v3')
    sim_v3_before = tree_fingerprint(work / 'data' / 'v3')

    plan_path = work / 'plan.json'
    _write_plan(plan_path)
    plan = runtime.load_plan(plan_path)
    state_path = work / 'state.json'
    backup_path = work / 'backup' / 'state.pre-v4.27.json'

    # ---- 1. 升级前：生产默认 V3，V4 调度关闭 -------------------------------
    pre_state = runtime.new_state(plan, now=base_now, plan_path=plan.path)
    pre_state['scheduler'].update({
        'enabled': False, 'stopped_at': runtime.iso(base_now),
        'stopped_reason': '升级前生产默认 V3，V4 调度关闭'})
    runtime.save_state(backup_path, pre_state, now=base_now)
    runtime.save_state(state_path, pre_state, now=base_now)
    production_before = {'default': 'V4', 'auto_publish': False,
                         'v4_scheduler': 'enabled'}
    production_after = {'default': 'V3', 'auto_publish': False,
                        'v4_scheduler': 'disabled'}
    (work / 'config' / 'production.json').write_text(
        json.dumps(production_before, ensure_ascii=False, indent=2),
        encoding='utf-8')

    # ---- 2. 升级后：打开 V4 调度，在途任务被中断 ---------------------------
    started = runtime.start_scheduler(state_path, now=base_now)
    interrupt_runner = InterruptingRunner()
    crashed = False
    try:
        runtime.run_tick(plan, state_path, interrupt_runner, now=base_now,
                         mode='run', out_dir=work / 'runtime',
                         runner_kind='drill-interrupt')
    except KeyboardInterrupt:
        crashed = True
    crashed_state = runtime.load_state(state_path) or {}
    crashed_job = crashed_state.get('jobs', {}).get('evt_70', {})
    _check(checks, 'C0', '模拟在途执行中断（状态停留在 running）',
           crashed
           and crashed_job.get('status') == 'running'
           and crashed_state.get('run', {}).get('status') == 'running'
           and crashed_job.get('attempts') == 1,
           {'interrupted_exception': crashed,
            'job_status': crashed_job.get('status'),
            'attempts': crashed_job.get('attempts'),
            'run_status': crashed_state.get('run', {}).get('status'),
            'scheduler_start_requeued': started.get('requeued')})

    # ---- 3. 停止 V4 调度 ---------------------------------------------------
    stop = runtime.stop_scheduler(state_path, now=base_now + timedelta(minutes=1),
                                  reason='V4.27 回滚演练：停止 V4 调度')
    stopped_state = runtime.load_state(state_path) or {}
    stopped_job = stopped_state.get('jobs', {}).get('evt_70', {})
    _check(checks, 'C1', '停止调度：在途任务转 interrupted、调度器关闭',
           stop.get('interrupted') == ['evt_70']
           and stopped_job.get('status') == 'interrupted'
           and stopped_state.get('scheduler', {}).get('enabled') is False
           and stopped_state.get('run', {}).get('status') == 'stopped',
           {'interrupted': stop.get('interrupted'),
            'job_status': stopped_job.get('status'),
            'scheduler_enabled': stopped_state.get('scheduler', {}).get('enabled'),
            'run_status': stopped_state.get('run', {}).get('status')})

    # ---- 4. 停止后不得再执行任何任务 ---------------------------------------
    idle_runner = CountingRunner()
    blocked_report = runtime.run_tick(
        plan, state_path, idle_runner, now=base_now + timedelta(minutes=2),
        mode='resume', out_dir=work / 'runtime', runner_kind='drill-counting')
    outputs_dir = work / 'out'
    _check(checks, 'C2', '停止后一轮：退出码 4、0 次运行器调用、无 V4 产物',
           blocked_report['exit_code'] == runtime.EXIT_STOPPED
           and idle_runner.calls == []
           and not outputs_dir.exists(),
           {'exit_code': blocked_report['exit_code'],
            'runner_calls': idle_runner.calls,
            'v4_output_exists': outputs_dir.exists(),
            'metrics_status': blocked_report['metrics']['status']})

    # ---- 5. 恢复默认 V3 ----------------------------------------------------
    (work / 'config' / 'production.json').write_text(
        json.dumps(production_after, ensure_ascii=False, indent=2),
        encoding='utf-8')
    production_now = json.loads(
        (work / 'config' / 'production.json').read_text(encoding='utf-8'))
    g6_status, g6_reason = _g6_status(production_now)
    _check(checks, 'C3', '恢复默认 V3：default=V3、auto_publish=false、V4 调度关闭',
           production_now.get('default') == 'V3'
           and production_now.get('auto_publish') is False
           and production_now.get('v4_scheduler') == 'disabled',
           {'production': production_now})
    _check(checks, 'C4', '发布门禁 G6 语义复核（只读）',
           g6_status == 'pass',
           {'g6_status': g6_status, 'reason': g6_reason,
            'note': '仅核验 G6 字段语义；其余门禁未评估。'})

    # ---- 6. 状态文件回滚 ---------------------------------------------------
    before_rollback_digest = state_digest(stopped_state)
    backup_state = runtime.load_state(backup_path)
    if backup_state is None:
        raise RuntimeError(f'回滚快照缺失：{backup_path}')
    runtime.save_state(state_path, backup_state, now=base_now)
    restored = runtime.load_state(state_path) or {}
    restored_job = restored.get('jobs', {}).get('evt_70', {})
    _check(checks, 'C5', '状态文件回滚：与升级前快照一致、无在途任务',
           state_digest(restored) == state_digest(backup_state)
           and restored_job.get('status') == 'pending'
           and restored_job.get('attempts') == 0
           and not any(entry.get('status') == 'running'
                       for entry in restored.get('jobs', {}).values()),
           {'before_rollback_digest': before_rollback_digest,
            'restored_digest': state_digest(restored),
            'backup_digest': state_digest(backup_state),
            'evt_70': {'status': restored_job.get('status'),
                       'attempts': restored_job.get('attempts')},
            'scheduler_enabled': restored.get('scheduler', {}).get('enabled')})

    # ---- 7. 回滚后调度仍关闭 -----------------------------------------------
    after_runner = CountingRunner()
    after_report = runtime.run_tick(
        plan, state_path, after_runner, now=base_now + timedelta(minutes=3),
        mode='resume', out_dir=work / 'runtime', runner_kind='drill-counting')
    _check(checks, 'C6', '回滚后仍不执行：退出码 4、0 次调用',
           after_report['exit_code'] == runtime.EXIT_STOPPED
           and after_runner.calls == []
           and not outputs_dir.exists(),
           {'exit_code': after_report['exit_code'],
            'runner_calls': after_runner.calls,
            'metrics_status': after_report['metrics']['status']})

    # ---- 8. data/v3 数据边界 ----------------------------------------------
    real_v3_after = tree_fingerprint(ROOT / 'data' / 'v3')
    sim_v3_after = tree_fingerprint(work / 'data' / 'v3')
    _check(checks, 'C7', '真实仓库 data/v3 未被触碰（只读元数据指纹）',
           fingerprint_digest(real_v3_before) == fingerprint_digest(real_v3_after),
           {'before': fingerprint_digest(real_v3_before),
            'after': fingerprint_digest(real_v3_after),
            'file_count': real_v3_after.get('file_count'),
            'bytes': real_v3_after.get('bytes'),
            'note': '只比路径/大小/mtime，不读取 600MB 数据库内容。'})
    _check(checks, 'C8', '模拟 V3 目录未被触碰',
           fingerprint_digest(sim_v3_before) == fingerprint_digest(sim_v3_after),
           {'before': fingerprint_digest(sim_v3_before),
            'after': fingerprint_digest(sim_v3_after),
            'file_count': sim_v3_after.get('file_count')})

    passed = all(item['ok'] for item in checks)
    return {
        'schema': SCHEMA,
        'generated_at': runtime.iso(base_now),
        'conclusion': 'pass' if passed else 'fail',
        'checks_passed': sum(1 for item in checks if item['ok']),
        'checks_total': len(checks),
        'checks': checks,
        'plan': {'path': str(plan_path), 'digest': plan.digest,
                 'jobs': [item['id'] for item in plan.as_dict()['jobs']]},
        'paths': {'work': str(work), 'state': str(state_path),
                  'backup': str(backup_path),
                  'metrics': str(work / 'runtime' / 'metrics.json'),
                  'health': str(work / 'runtime' / 'health.md')},
        'state_transitions': [
            '升级前：pending ×2，scheduler=disabled（生产默认 V3）',
            '升级后：evt_70=running（attempts=1），run.status=running（模拟中断）',
            '停止：evt_70=interrupted，scheduler=disabled，run.status=stopped',
            '回滚：evt_70=pending，attempts=0，scheduler=disabled',
        ],
        'production': {'before': production_before, 'after': production_after},
        'note': ('离线回滚演练：验证状态文件、停止开关与数据边界；'
                 '未验证真实 Windows 计划任务/常驻进程的停用，也未联网。'),
    }


def render_report(result: dict[str, Any]) -> str:
    lines = [
        '# V4.27 回滚演练报告（离线）',
        '',
        (f"> 结论：**{'全部通过' if result['conclusion'] == 'pass' else '存在失败'}**"
         f"（{result['checks_passed']}/{result['checks_total']} 项检查通过）  "),
        f"> 生成时间：{result['generated_at']}  ",
        '> 演练对象：V4 调度状态文件与调度开关；不联网、不调用模型、不改生产默认。',
        '',
        '## 1. 演练做了什么',
        '',
        '1. 以「生产默认 V3、V4 调度关闭」为升级前基线，保存可回滚状态快照；',
        '2. 打开 V4 调度并让 `evt_70` 在途执行，用假运行器抛 `KeyboardInterrupt`',
        '   模拟运维中断，状态文件停留在 `running`；',
        '3. 调用 `v4_runtime.stop_scheduler` 停止调度；',
        '4. 停止后再跑一轮，验证不执行任何任务、退出码 4、无 V4 产物；',
        '5. 写入生产开关 `default=V3 / auto_publish=false`，并用发布门禁 G6 语义复核；',
        '6. 用升级前快照覆盖状态文件，验证恢复一致、无在途任务；',
        '7. 对真实 `data/v3` 与模拟 V3 目录做只读元数据指纹比对。',
        '',
        '## 2. 检查结果',
        '',
        '| 编号 | 检查 | 结果 | 证据 |',
        '| --- | --- | --- | --- |',
    ]
    for item in result['checks']:
        evidence = json.dumps(item['evidence'], ensure_ascii=False,
                              sort_keys=True)
        if len(evidence) > 220:
            evidence = evidence[:217] + '...'
        evidence = evidence.replace('|', '/')
        lines.append(f"| {item['id']} | {item['title']} | "
                     f"{'通过' if item['ok'] else '**失败**'} | {evidence} |")
    lines += [
        '',
        '## 3. 状态迁移',
        '',
    ]
    lines += [f'- {item}' for item in result['state_transitions']]
    lines += [
        '',
        '## 4. 产物',
        '',
        f"- 演练工作目录：`{result['paths']['work']}`",
        f"- 停止前状态：`{result['paths']['state']}`",
        f"- 升级前快照：`{result['paths']['backup']}`",
        f"- 停止轮次指标：`{result['paths']['metrics']}`",
        f"- 停止轮次健康：`{result['paths']['health']}`",
        '',
        '## 5. 边界（这次没有证明什么）',
        '',
        '- 没有停用真实的 Windows 计划任务/常驻进程，只验证了状态文件层的停止开关；',
        '- 没有真实联网、模型调用或 e2e 研究，运行器是假运行器；',
        '- 没有验证 V3 自身能否重跑（G3 仍由发布门禁单独跟踪）；',
        '- `data/v3` 只做路径/大小/mtime 指纹，未做逐字节哈希（仓库内数据库约 600MB）；',
        '- 回滚验证的是状态文件一致性，不包含数据库迁移回退（本版不涉及数据库迁移）。',
        '',
        '## 6. 复现',
        '',
        '```powershell',
        'python -X utf8 scripts/v4_rollback_drill.py',
        '```',
        '',
        '退出码：0=全部检查通过；1=存在未通过检查。',
        '',
    ]
    return '\n'.join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--out', default=DEFAULT_OUT,
                        help=f'报告输出目录（默认 {DEFAULT_OUT}）')
    parser.add_argument('--now', default=None,
                        help='注入当前时间（ISO 8601，仅供离线演练）')
    args = parser.parse_args(argv)
    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = (ROOT / out_dir).resolve()
    now = runtime.as_tz(args.now) if args.now else BASE_NOW
    if now is None:
        parser.error('--now 不是合法时间')
    result = run_drill(out_dir, now=now)
    atomic_write_json(out_dir / 'drill.json', result)
    atomic_write_text(out_dir / 'report.md', render_report(result))
    for item in result['checks']:
        flag = 'PASS' if item['ok'] else 'FAIL'
        print(f"[{flag}] {item['id']} {item['title']}")
    print(f"[drill] {result['checks_passed']}/{result['checks_total']} 通过；"
          f"报告：{out_dir / 'report.md'}")
    return 0 if result['conclusion'] == 'pass' else 1


if __name__ == '__main__':
    raise SystemExit(main())
