"""人工晋升闭环测试（临时记忆库；不联网、不写真实记忆）。"""
from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from memory.store import MemoryStore
from migration.promotion import (
    PromotionError,
    PromotionPlan,
    apply_promotions,
    approval_signed,
    plan_promotions,
)

REVIEWER = '张三'
SIGNATURE = 'signed-by-zhangsan'
SIGNED_AT = '2026-12-04T21:30:00+08:00'
REASON = '证据充分，可以进入对照实验。'


def approval(items, **overrides):
    payload = {
        'schema': 'v4-human-approval-v0.1',
        'reviewer': REVIEWER,
        'signed_at': SIGNED_AT,
        'signature': SIGNATURE,
        'items': list(items),
    }
    payload.update(overrides)
    return payload


def blank_template(item_ids):
    return {
        'schema': 'v4-human-approval-v0.1',
        'reviewer': '',
        'signed_at': '',
        'signature': '',
        'items': [{'item_id': item_id, 'decision': '', 'reason': ''}
                  for item_id in item_ids],
    }


def proposals(*item_ids):
    return [
        {'proposal_id': item_id, 'kind': 'dimension_improvement',
         'target': f'dimension_{index}', 'rationale': '低于阈值，建议补充证据。',
         'expected_metric': f'dimension_{index}',
         'evidence': {'samples': 10, 'average': 0.5, 'threshold': 0.7},
         'guardrails': ['requires_human_approval', 'never_auto_apply'],
         'status': 'proposed'}
        for index, item_id in enumerate(item_ids, 1)
    ]


def short_event(event_id, title='事件一', **extra):
    payload = {'source': 'v4_context_event', 'event_id': event_id,
               'title': title, 'url': f'https://example.com/{event_id}',
               'facts': 3, 'verified': False, **extra}
    return {'memory_id': f'stm_v4_event_{event_id}', 'kind': 'active_trend',
            'payload': payload}


def db_counts(path: Path) -> dict[str, int]:
    connection = sqlite3.connect(str(path))
    try:
        return {table: int(connection.execute(
            f'SELECT COUNT(*) FROM {table}').fetchone()[0])
            for table in ('knowledge_item', 'decision_memory',
                          'short_term_memory')}
    finally:
        connection.close()


def write_json(path: Path, payload) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    return path


def status_of(plan, item_id):
    return next(entry['status'] for entry in plan['promotions']
                if entry['item_id'] == item_id)


class PlanTests(unittest.TestCase):
    def test_without_approval_everything_is_pending(self) -> None:
        plan = plan_promotions([short_event('e1')], proposals('P1', 'P2'), None)
        self.assertFalse(plan['signed'])
        self.assertIn('缺少审批文件', plan['signature_problem'])
        self.assertEqual(plan['counts']['approved'], 0)
        self.assertEqual(plan['counts']['pending'], 3)
        self.assertEqual(plan['counts']['refused'], 0)
        self.assertFalse(plan['boundary']['auto_promotion'])

    def test_blank_template_is_unsigned_and_pending(self) -> None:
        template = blank_template(['P1', 'P2', 'P3', 'P4'])
        plan = plan_promotions([], proposals('P1', 'P2', 'P3', 'P4'), template)
        self.assertFalse(plan['signed'])
        self.assertIn('缺少签名', plan['signature_problem'])
        self.assertEqual(plan['counts']['approved'], 0)
        self.assertEqual(plan['counts']['pending'], 4)
        self.assertEqual(plan['counts']['refusal_records'], 0)
        self.assertEqual(plan['refusals'], [])

    def test_partial_approval_plans_only_approved(self) -> None:
        document = approval([
            {'item_id': 'P2', 'decision': 'approve', 'reason': REASON},
            {'item_id': 'P1', 'decision': 'reject',
             'reason': '样本不足，先补证据再提。'},
        ])
        plan = plan_promotions([], proposals('P1', 'P2', 'P3'), document)
        self.assertTrue(plan['signed'])
        self.assertEqual(status_of(plan, 'P1'), 'pending')
        self.assertEqual(status_of(plan, 'P2'), 'approved')
        self.assertEqual(status_of(plan, 'P3'), 'pending')
        self.assertEqual(plan['counts']['approved'], 1)
        self.assertEqual(plan['counts']['reviewer_rejections'], 1)

    def test_empty_reason_is_refused(self) -> None:
        document = approval([{'item_id': 'P1', 'decision': 'approve', 'reason': ''}])
        plan = plan_promotions([], proposals('P1'), document)
        self.assertEqual(status_of(plan, 'P1'), 'pending')
        self.assertEqual(plan['counts']['approved'], 0)
        self.assertEqual(plan['counts']['refusal_records'], 1)
        self.assertIn('理由', plan['refusals'][0]['reason'])

    def test_unknown_item_is_refused(self) -> None:
        document = approval([
            {'item_id': 'NOPE', 'decision': 'approve', 'reason': REASON},
        ])
        plan = plan_promotions([], proposals('P1'), document)
        self.assertEqual(plan['counts']['approved'], 0)
        self.assertEqual(plan['refusals'][0]['item_id'], 'NOPE')
        self.assertIn('未知', plan['refusals'][0]['reason'])

    def test_bad_schema_is_unsigned(self) -> None:
        document = approval(
            [{'item_id': 'P1', 'decision': 'approve', 'reason': REASON}],
            schema='v4-human-approval-v9')
        plan = plan_promotions([], proposals('P1'), document)
        self.assertFalse(plan['signed'])
        self.assertIn('schema', plan['signature_problem'])
        self.assertEqual(plan['counts']['approved'], 0)

    def test_bad_signed_at_is_unsigned(self) -> None:
        document = approval(
            [{'item_id': 'P1', 'decision': 'approve', 'reason': REASON}],
            signed_at='昨天')
        plan = plan_promotions([], proposals('P1'), document)
        self.assertFalse(plan['signed'])
        self.assertIn('signed_at', plan['signature_problem'])

    def test_approval_signed_helper(self) -> None:
        signed = approval([{'item_id': 'P1', 'decision': 'reject',
                            'reason': '先补样本再评审。'}])
        self.assertTrue(approval_signed(signed))
        self.assertFalse(approval_signed(blank_template(['P1'])))
        self.assertFalse(approval_signed(None))

    def test_duplicate_short_items_are_deduplicated(self) -> None:
        plan = plan_promotions([short_event('e1'), short_event('e1')], [], None)
        self.assertEqual(plan['counts']['candidates'], 1)
        self.assertEqual(plan['counts']['refusal_records'], 1)
        self.assertEqual(plan['refusals'][0]['scope'], 'candidate')

    def test_plan_as_dict_is_plain_json(self) -> None:
        plan = plan_promotions([short_event('e1')], proposals('P1'), None)
        data = plan.as_dict()
        self.assertIsInstance(data, dict)
        self.assertNotIsInstance(data, PromotionPlan)
        self.assertEqual(json.loads(json.dumps(data, ensure_ascii=False))['schema'],
                         plan['schema'])


class ApplyTests(unittest.TestCase):
    def test_approved_event_writes_verified_long_term(self) -> None:
        document = approval([
            {'item_id': 'e1', 'decision': 'approve', 'reason': '已核对来源，可入库。'},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            memory = MemoryStore(Path(tmp) / 'm.sqlite3')
            plan = plan_promotions([short_event('e1', '事件一')], [], document)
            self.assertEqual(plan['counts']['approved'], 1)
            report = apply_promotions(memory, plan, document)
            row = memory.db.query_one(
                "SELECT * FROM knowledge_item WHERE memory_type='business'"
                " AND subject='e1'")
            total = memory.db.query_one(
                'SELECT COUNT(*) AS n FROM knowledge_item')['n']
            memory.db.close()
        self.assertEqual(report['counts']['knowledge_written'], 1)
        self.assertEqual(total, 1)
        self.assertEqual(row['authority'], 'P2')
        self.assertEqual(row['source'], 'v4_migration')
        self.assertEqual(row['tier'], 'verified')
        self.assertEqual(row['verified_by'], REVIEWER)
        self.assertEqual(row['human_verified'], 1)
        self.assertIsNone(row['valid_to'])
        self.assertEqual(report['long_term']['knowledge_items'], 1)

    def test_approved_strategy_writes_decision_memory(self) -> None:
        document = approval([
            {'item_id': 'P1', 'decision': 'approve', 'reason': REASON},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            memory = MemoryStore(Path(tmp) / 'm.sqlite3')
            plan = plan_promotions([], proposals('P1'), document)
            report = apply_promotions(memory, plan, document)
            row = memory.db.query_one('SELECT * FROM decision_memory')
            memory.db.close()
        self.assertEqual(report['counts']['strategy_decisions_written'], 1)
        self.assertEqual(row['object_type'], 'strategy')
        self.assertEqual(row['object_id'], 'P1')
        self.assertEqual(row['decision'], 'approve')
        self.assertEqual(row['reviewer_role'], REVIEWER)
        self.assertTrue(row['source_ref'].startswith('approval:'))

    def test_reject_decision_never_written(self) -> None:
        document = approval([
            {'item_id': 'P1', 'decision': 'reject', 'reason': '理由不足，先补样本。'},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            memory = MemoryStore(Path(tmp) / 'm.sqlite3')
            plan = plan_promotions([], proposals('P1'), document)
            report = apply_promotions(memory, plan, document)
            decisions = memory.db.query_one(
                'SELECT COUNT(*) AS n FROM decision_memory')['n']
            memory.db.close()
        self.assertEqual(report['counts']['strategy_decisions_written'], 0)
        self.assertEqual(decisions, 0)

    def test_apply_twice_is_idempotent(self) -> None:
        document = approval([
            {'item_id': 'P1', 'decision': 'approve', 'reason': REASON},
            {'item_id': 'e1', 'decision': 'approve', 'reason': '来源已核对，可入库。'},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            memory = MemoryStore(Path(tmp) / 'm.sqlite3')
            first = apply_promotions(
                memory, plan_promotions([short_event('e1')], proposals('P1'), document),
                document)
            second = apply_promotions(
                memory, plan_promotions([short_event('e1')], proposals('P1'), document),
                document)
            knowledge = memory.db.query_one(
                'SELECT COUNT(*) AS n FROM knowledge_item')['n']
            decisions = memory.db.query_one(
                'SELECT COUNT(*) AS n FROM decision_memory')['n']
            version = memory.db.query_one(
                "SELECT version FROM knowledge_item WHERE subject='e1'")['version']
            memory.db.close()
        self.assertEqual(first['counts']['long_term_written'], 2)
        self.assertEqual(second['counts']['long_term_written'], 0)
        self.assertEqual(second['counts']['skipped_idempotent'], 2)
        self.assertEqual(knowledge, 1)
        self.assertEqual(decisions, 1)
        self.assertEqual(version, 1)

    def test_apply_unsigned_approval_raises_and_writes_nothing(self) -> None:
        signed = approval([
            {'item_id': 'P1', 'decision': 'approve', 'reason': REASON},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            memory = MemoryStore(Path(tmp) / 'm.sqlite3')
            plan = plan_promotions([], proposals('P1'), signed)
            with self.assertRaises(PromotionError):
                apply_promotions(memory, plan, blank_template(['P1']))
            counts = {'knowledge': memory.db.query_one(
                'SELECT COUNT(*) AS n FROM knowledge_item')['n'],
                'decisions': memory.db.query_one(
                    'SELECT COUNT(*) AS n FROM decision_memory')['n']}
            memory.db.close()
        self.assertEqual(counts, {'knowledge': 0, 'decisions': 0})

    def test_pii_short_item_is_refused_and_not_written(self) -> None:
        document = approval([
            {'item_id': 'e1', 'decision': 'approve', 'reason': '来源已核对，可入库。'},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            memory = MemoryStore(Path(tmp) / 'm.sqlite3')
            plan = plan_promotions(
                [short_event('e1', nickname='小明')], [], document)
            self.assertEqual(status_of(plan, 'e1'), 'refused')
            self.assertEqual(plan['counts']['approved'], 0)
            report = apply_promotions(memory, plan, document)
            knowledge = memory.db.query_one(
                'SELECT COUNT(*) AS n FROM knowledge_item')['n']
            memory.db.close()
        self.assertEqual(report['counts']['knowledge_written'], 0)
        self.assertEqual(knowledge, 0)

    def test_store_backstops_tampered_pii_plan(self) -> None:
        document = approval([
            {'item_id': 'e1', 'decision': 'approve', 'reason': '来源已核对，可入库。'},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            memory = MemoryStore(Path(tmp) / 'm.sqlite3')
            plan = plan_promotions(
                [short_event('e1', nickname='小明')], [], document)
            plan['promotions'][0]['status'] = 'approved'  # 模拟有人手改计划
            report = apply_promotions(memory, plan, document)
            knowledge = memory.db.query_one(
                'SELECT COUNT(*) AS n FROM knowledge_item')['n']
            memory.db.close()
        self.assertEqual(report['counts']['pii_rejected'], 1)
        self.assertEqual(report['counts']['knowledge_written'], 0)
        self.assertEqual(knowledge, 0)

    def test_apply_rejects_tampered_plan(self) -> None:
        document = approval([
            {'item_id': 'P1', 'decision': 'approve', 'reason': REASON},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            memory = MemoryStore(Path(tmp) / 'm.sqlite3')
            plan = plan_promotions([], proposals('P1', 'P2'), document)
            entry = next(item for item in plan['promotions']
                         if item['item_id'] == 'P2')
            entry['status'] = 'approved'
            with self.assertRaises(PromotionError):
                apply_promotions(memory, plan, document)
            decisions = memory.db.query_one(
                'SELECT COUNT(*) AS n FROM decision_memory')['n']
            memory.db.close()
        self.assertEqual(decisions, 0)

    def test_apply_rejects_plan_from_another_approval(self) -> None:
        document = approval([
            {'item_id': 'P1', 'decision': 'approve', 'reason': REASON},
        ])
        other = approval([
            {'item_id': 'P1', 'decision': 'approve', 'reason': REASON},
        ], signature='signed-by-lisi-2026')
        with tempfile.TemporaryDirectory() as tmp:
            memory = MemoryStore(Path(tmp) / 'm.sqlite3')
            plan = plan_promotions([], proposals('P1'), document)
            with self.assertRaises(PromotionError):
                apply_promotions(memory, plan, other)
            decisions = memory.db.query_one(
                'SELECT COUNT(*) AS n FROM decision_memory')['n']
            memory.db.close()
        self.assertEqual(decisions, 0)


class ScriptTests(unittest.TestCase):
    def _workspace(self, tmp: Path, approval_doc) -> tuple[Path, Path, Path]:
        memory_path = tmp / 'm.sqlite3'
        memory = MemoryStore(memory_path)
        memory.put_short_term('active_trend',
                              {'event_id': 'e1', 'title': '事件一'},
                              memory_id='stm_v4_event_e1')
        memory.db.close()
        approval_path = write_json(tmp / 'approval.json', approval_doc)
        proposals_path = write_json(tmp / 'proposals.json',
                                    {'schema': 'v4-live-strategy-proposal-v0.1',
                                     'proposals': proposals('P1')})
        return memory_path, approval_path, proposals_path

    def test_script_dry_run_writes_plan_but_not_memory(self) -> None:
        from scripts.v4_promote import main
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            memory_path, approval_path, proposals_path = self._workspace(
                tmp_path, blank_template(['P1']))
            before = db_counts(memory_path)
            out = tmp_path / 'out'
            with redirect_stdout(io.StringIO()):
                code = main(['--approval', str(approval_path),
                             '--proposals', str(proposals_path),
                             '--memory', str(memory_path),
                             '--dry-run', '--out', str(out)])
            after = db_counts(memory_path)
            plan = json.loads((out / 'promotion-plan.json').read_text(encoding='utf-8'))
            run = json.loads((out / 'run.json').read_text(encoding='utf-8'))
            self.assertTrue((out / 'report.md').exists())
        self.assertEqual(code, 0)
        self.assertEqual(before, after)
        self.assertEqual(after, {'knowledge_item': 0, 'decision_memory': 0,
                                 'short_term_memory': 1})
        self.assertEqual(plan['counts']['approved'], 0)
        self.assertEqual(plan['counts']['pending'], 2)
        self.assertFalse(plan['signed'])
        self.assertTrue(run['long_term_untouched'])

    def test_script_apply_writes_and_repeats_idempotently(self) -> None:
        from scripts.v4_promote import main
        document = approval([
            {'item_id': 'P1', 'decision': 'approve', 'reason': REASON},
            {'item_id': 'e1', 'decision': 'approve', 'reason': '来源已核对，可入库。'},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            memory_path, approval_path, proposals_path = self._workspace(
                tmp_path, document)
            argv = ['--approval', str(approval_path),
                    '--proposals', str(proposals_path),
                    '--memory', str(memory_path), '--apply',
                    '--out', str(tmp_path / 'out')]
            with redirect_stdout(io.StringIO()):
                first = main(argv)
            first_counts = db_counts(memory_path)
            first_report = json.loads((tmp_path / 'out' / 'apply-report.json')
                                      .read_text(encoding='utf-8'))
            with redirect_stdout(io.StringIO()):
                second = main(argv)
            final = db_counts(memory_path)
            second_report = json.loads((tmp_path / 'out' / 'apply-report.json')
                                       .read_text(encoding='utf-8'))
        self.assertEqual(first, 0)
        self.assertEqual(second, 0)
        self.assertEqual(first_counts, final)
        self.assertEqual(final['knowledge_item'], 1)
        self.assertEqual(final['decision_memory'], 1)
        self.assertEqual(first_report['counts']['knowledge_written'], 1)
        self.assertEqual(first_report['counts']['strategy_decisions_written'], 1)
        self.assertEqual(second_report['counts']['knowledge_written'], 0)
        self.assertEqual(second_report['counts']['skipped_idempotent'], 2)

    def test_script_apply_unsigned_exits_2_without_writes(self) -> None:
        from scripts.v4_promote import main
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            memory_path, approval_path, proposals_path = self._workspace(
                tmp_path, blank_template(['P1']))
            before = db_counts(memory_path)
            error = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(error):
                code = main(['--approval', str(approval_path),
                             '--proposals', str(proposals_path),
                             '--memory', str(memory_path), '--apply'])
            after = db_counts(memory_path)
        self.assertEqual(code, 2)
        self.assertIn('签名', error.getvalue())
        self.assertEqual(before, after)


if __name__ == '__main__':
    unittest.main()
