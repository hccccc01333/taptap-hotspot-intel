"""Adaptive Learning 提案生成测试（离线）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from business_knowledge import load_units
from research.adaptive_learning import (
    AdaptiveError,
    Proposal,
    classify_row,
    propose,
    render_report,
    run,
    summarize_failures,
)

ROOT = Path(__file__).resolve().parents[2]
UNITS = ROOT / 'business_knowledge' / 'seeds' / 'taptap-v4.05.1.jsonl'


def row(sample, arm='A', *, valid=True, stage='reservation',
        reference='reservation', constraints=True, risk=(), refs=0):
    return {
        'sample': sample, 'arm': arm, 'reference_stage': reference,
        'score': {
            'valid_json': valid, 'stage': stage,
            'stage_matches_reference': stage == reference,
            'has_constraints': constraints, 'risk_terms': list(risk),
            'plan_steps': 3 if valid else 0, 'mechanism_count': 3,
            'knowledge_refs': ['TAP-X'] * refs if refs else [], 'chars': 100,
        },
        'raw': json.dumps({'stage': stage}) if valid else 'not json',
    }


class ClassifyTests(unittest.TestCase):
    def test_classifies_each_failure(self) -> None:
        self.assertEqual(classify_row(row('S1')), ())
        self.assertEqual(classify_row(row('S2', valid=False)), ('invalid_json',))
        self.assertEqual(classify_row(row('S3', stage='testing')), ('stage_mismatch',))
        self.assertEqual(classify_row(row('S4', constraints=False)),
                         ('missing_constraints',))
        self.assertEqual(classify_row(row('S5', risk=('保证曝光量',))),
                         ('risk_terms',))

    def test_missing_score_raises(self) -> None:
        with self.assertRaises(AdaptiveError):
            classify_row({'sample': 'S1'})

    def test_summarize_counts_by_arm(self) -> None:
        rows = [row('S1', 'A', stage='testing'),
                row('S2', 'B', valid=False),
                row('S3', 'B')]
        summary = summarize_failures(rows)
        self.assertEqual(summary['counts']['stage_mismatch'], 1)
        self.assertEqual(summary['counts']['invalid_json'], 1)
        self.assertEqual(summary['by_arm']['A']['stage_mismatch'], 1)
        self.assertEqual(summary['by_arm']['B']['invalid_json'], 1)
        self.assertEqual(summary['stage_mismatches'][0]['reference_stage'],
                         'reservation')


class ProposalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.units = load_units(UNITS)

    def test_stage_proposal_uses_stage_units_and_evidence(self) -> None:
        rows = [row(f'S{i}', stage='long_term', reference='reservation')
                for i in range(3)]
        proposals = propose(rows, self.units)
        stage = [p for p in proposals if p.kind == 'stage_context']
        self.assertEqual(len(stage), 1)
        self.assertEqual(stage[0].target, 'stage:reservation')
        self.assertTrue(stage[0].change['unit_ids'])
        self.assertLessEqual(len(stage[0].evidence), 8)
        self.assertIn('never_auto_apply', stage[0].guardrails)

    def test_json_and_constraint_proposals(self) -> None:
        rows = [row('S1', valid=False), row('S2', constraints=False)]
        kinds = {p.kind for p in propose(rows, self.units)}
        self.assertIn('json_contract', kinds)
        self.assertIn('constraint_context', kinds)

    def test_risk_proposal(self) -> None:
        proposals = propose([row('S1', risk=('保证曝光量',))], self.units)
        self.assertTrue(any(p.kind == 'risk_policy' for p in proposals))

    def test_max_proposals_and_no_mutation(self) -> None:
        rows = [row(f'S{i}', stage='testing') for i in range(4)]
        rows += [row('X1', valid=False), row('X2', constraints=False),
                 row('X3', risk=('水军',))]
        before = json.dumps(rows, sort_keys=True)
        proposals = propose(rows, self.units, max_proposals=2)
        self.assertEqual(len(proposals), 2)
        self.assertEqual(json.dumps(rows, sort_keys=True), before)

    def test_proposal_ids_are_sequential(self) -> None:
        rows = [row('S1', valid=False), row('S2', stage='testing')]
        ids = [p.proposal_id for p in propose(rows, self.units)]
        self.assertEqual(ids, [f'TAP-ADAPT-{i:03d}' for i in range(1, len(ids) + 1)])

    def test_render_report_states_not_applied(self) -> None:
        rows = [row('S1', stage='testing')]
        proposals = propose(rows, self.units)
        text = render_report(proposals, runs_path='runs.json',
                             failures=summarize_failures(rows))
        self.assertIn('待人工审批', text)
        self.assertIn('没有修改任何 prompt', text)
        self.assertIn('TAP-ADAPT-', text)

    def test_run_reads_records_and_units(self) -> None:
        rows = [row('S1', valid=False), row('S2', stage='testing')]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'runs.json'
            path.write_text(json.dumps({'rows': rows}), encoding='utf-8')
            proposals, failures = run(path, UNITS)
        self.assertTrue(proposals)
        self.assertEqual(failures['counts']['invalid_json'], 1)

    def test_run_rejects_empty_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'runs.json'
            path.write_text(json.dumps({'rows': []}), encoding='utf-8')
            with self.assertRaises(AdaptiveError):
                run(path, UNITS)


if __name__ == '__main__':
    unittest.main()
