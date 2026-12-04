"""发布门禁测试（离线）。"""
from __future__ import annotations

import unittest

from release.gate import (
    EVIDENCE_SCHEMA,
    GateError,
    evaluate,
    render_report,
    validate_evidence,
)


def evidence(**overrides):
    payload = {
        'schema': EVIDENCE_SCHEMA,
        'generated_at': '2026-12-04T13:30:00+08:00',
        'tests': {'green': True, 'suites': {'knowledge': 71, 'scripts': 235,
                                            'research': 350}},
        'shadow': {'pairs_total': 25, 'matched_total': 25,
                   'production_history_pairs': 6, 'benchmark_pairs': 19,
                   'v3_same_input_rerun': True},
        'review': {'human_reviewed_deliveries': 12, 'reviewer': 'reviewer-a'},
        'production': {'default': 'V3', 'auto_publish': False},
        'rollback': {'documented': True, 'doc': 'docs/V4.14-发布门禁.md#回滚方案'},
        'cost_latency': {'v4_cost_measured': True, 'v4_latency_measured': True},
        'data': {'raw_content_in_repo': False, 'internal_data': False},
    }
    payload.update(overrides)
    return payload


class GateTests(unittest.TestCase):
    def test_all_pass_is_ready(self) -> None:
        result = evaluate(evidence())
        self.assertTrue(result['ready_for_release'])
        self.assertEqual(result['blocking_gates'], [])

    def test_missing_section_raises(self) -> None:
        payload = evidence()
        payload.pop('shadow')
        with self.assertRaises(GateError):
            evaluate(payload)

    def test_wrong_schema_raises(self) -> None:
        with self.assertRaises(GateError):
            evaluate(evidence(schema='other'))

    def test_each_gate_can_block(self) -> None:
        cases = {
            'G1': {'tests': {'green': False, 'suites': {}}},
            'G2': {'shadow': {'pairs_total': 5, 'matched_total': 5,
                              'production_history_pairs': 5, 'benchmark_pairs': 0,
                              'v3_same_input_rerun': True}},
            'G3': {'shadow': {'pairs_total': 25, 'matched_total': 25,
                              'production_history_pairs': 6, 'benchmark_pairs': 19,
                              'v3_same_input_rerun': False}},
            'G4': {'review': {'human_reviewed_deliveries': 0, 'reviewer': None}},
            'G5': {'rollback': {'documented': False, 'doc': ''}},
            'G6': {'production': {'default': 'V4', 'auto_publish': True}},
            'G7': {'cost_latency': {'v4_cost_measured': False,
                                    'v4_latency_measured': False}},
            'G8': {'data': {'raw_content_in_repo': True, 'internal_data': False}},
        }
        for gate_id, override in cases.items():
            result = evaluate(evidence(**override))
            self.assertFalse(result['ready_for_release'], gate_id)
            self.assertIn(gate_id, result['blocking_gates'])

    def test_missing_values_do_not_pass(self) -> None:
        payload = evidence()
        payload['shadow'] = {}
        result = evaluate(payload)
        self.assertIn('G2', result['blocking_gates'])
        self.assertIn('G3', result['blocking_gates'])

    def test_validate_returns_same_object(self) -> None:
        payload = evidence()
        self.assertIs(validate_evidence(payload), payload)


    def test_personal_profile_waives_g4(self) -> None:
        payload = evidence()
        payload['review'] = {'human_reviewed_deliveries': 0, 'reviewer': None}
        result = evaluate(payload, profile='personal')
        self.assertTrue(result['ready_for_release'])
        self.assertEqual(result['blocking_gates'], [])
        g4 = next(row for row in result['gates'] if row['gate_id'] == 'G4')
        self.assertEqual(g4['status'], 'waived')
        self.assertIn('未评估', g4['reason'])

    def test_production_profile_still_requires_g4(self) -> None:
        payload = evidence()
        payload['review'] = {'human_reviewed_deliveries': 0, 'reviewer': None}
        result = evaluate(payload, profile='production')
        self.assertFalse(result['ready_for_release'])
        self.assertIn('G4', result['blocking_gates'])

    def test_evidence_profile_is_honoured(self) -> None:
        payload = evidence()
        payload['profile'] = 'personal'
        payload['review'] = {'human_reviewed_deliveries': 0, 'reviewer': None}
        result = evaluate(payload)
        self.assertEqual(result['profile'], 'personal')
        self.assertTrue(result['ready_for_release'])

    def test_unknown_profile_rejected(self) -> None:
        with self.assertRaises(GateError):
            evaluate(evidence(), profile='enterprise')

    def test_report_marks_not_ready(self) -> None:
        result = evaluate(evidence(**{'shadow': {
            'pairs_total': 25, 'matched_total': 25,
            'production_history_pairs': 6, 'benchmark_pairs': 19,
            'v3_same_input_rerun': False}}))
        text = render_report(result)
        self.assertIn('不可发布', text)
        self.assertIn('G3', text)


if __name__ == '__main__':
    unittest.main()
