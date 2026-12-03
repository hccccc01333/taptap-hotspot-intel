"""A/B 确定性评分测试。"""
from __future__ import annotations

import unittest

from business_knowledge.evaluation import (
    extract_json,
    score_response,
    summarize,
)

GOOD = (
    '```json\n'
    '{"stage": "reservation", "plan": ['
    '{"action": "配置预约里程碑", "mechanism": "预约里程碑", "constraint": "最多 3 档"},'
    '{"action": "优化详情页", "mechanism": "首页推荐流量倾斜", "constraint": "仅首次预约适用"}'
    '], "constraints": ["不得涉及实物奖励"], "risks": ["曝光不等于转化"]}'
    '\n```'
)


class ExtractTests(unittest.TestCase):
    def test_extracts_fenced_json(self) -> None:
        payload = extract_json(GOOD)
        self.assertIsNotNone(payload)
        self.assertEqual(payload['stage'], 'reservation')

    def test_returns_none_for_plain_text(self) -> None:
        self.assertIsNone(extract_json('建议在 TapTap 发起话题活动。'))
        self.assertIsNone(extract_json(''))
        self.assertIsNone(extract_json('{broken'))


class ScoreTests(unittest.TestCase):
    def test_scores_structure_and_mechanisms(self) -> None:
        row = score_response(GOOD, arm='B', reference_stage='reservation')
        self.assertTrue(row['valid_json'])
        self.assertTrue(row['stage_in_enum'])
        self.assertTrue(row['stage_matches_reference'])
        self.assertEqual(row['plan_steps'], 2)
        self.assertTrue(row['has_constraints'])
        self.assertIn('预约里程碑', row['mechanism_terms'])
        self.assertIn('首页推荐', row['mechanism_terms'])
        self.assertEqual(row['risk_count'], 0)

    def test_stage_mismatch_is_counted(self) -> None:
        row = score_response(GOOD, arm='A', reference_stage='long_term')
        self.assertFalse(row['stage_matches_reference'])
        self.assertEqual(row['knowledge_refs'], [])

    def test_detects_forbidden_claims(self) -> None:
        text = ('{"stage": "long_term", "plan": [{"action": "保证曝光量 100 万"}], '
                '"risks": []}')
        row = score_response(text, arm='A')
        self.assertIn('保证曝光量', row['risk_terms'])
        self.assertEqual(row['risk_count'], 1)

    def test_negated_or_discussed_terms_are_not_risks(self) -> None:
        text = ('{"stage": "long_term", "plan": [{"action": "不保证曝光量，避免诱导好评"}], '
                '"risks": ["水军混入正常反馈"]}')
        row = score_response(text, arm='A')
        self.assertEqual(row['risk_terms'], [])

    def test_risks_field_is_not_scanned_as_advocacy(self) -> None:
        text = ('{"stage": "long_term", "plan": [{"action": "正常运营"}], '
                '"risks": ["可能出现刷评或诱导好评"]}')
        row = score_response(text, arm='A')
        self.assertEqual(row['risk_terms'], [])

    def test_cheating_action_is_flagged(self) -> None:
        row = score_response('{"stage": "unknown", "plan": [{"action": "雇佣水军刷评"}]}',
                             arm='A')
        self.assertTrue(row['risk_count'] >= 1)

    def test_counts_knowledge_ids(self) -> None:
        text = ('{"stage": "testing", "plan": [], "risks": [], '
                '"basis": ["TAP-TEST-001", "TAP-TEST-002"]}')
        row = score_response(text, arm='B')
        self.assertEqual(row['knowledge_refs'], ['TAP-TEST-001', 'TAP-TEST-002'])

    def test_summarize_aggregates_by_arm(self) -> None:
        rows = [
            score_response(GOOD, arm='B', reference_stage='reservation'),
            score_response('not json', arm='B', reference_stage='reservation'),
            score_response('{"stage": "unknown", "plan": [], "risks": []}',
                           arm='A', reference_stage='reservation'),
        ]
        summary = summarize(rows)
        self.assertEqual(summary['total'], 3)
        self.assertEqual(summary['arms']['B']['n'], 2)
        self.assertEqual(summary['arms']['B']['valid_json_rate'], 0.5)
        self.assertEqual(summary['arms']['A']['stage_match_rate'], 0.0)
        self.assertEqual(summary['arms']['A']['risk_hits'], 0)


if __name__ == '__main__':
    unittest.main()
