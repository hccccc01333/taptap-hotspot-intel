import json
import sqlite3
import unittest
from collections import Counter
from pathlib import Path

from ops_eval.benchmark.dataset_registry import assert_event_isolation, assert_no_silver_in_gold
from ops_eval.schemas import G1, G3

WORKSPACE = Path(__file__).resolve().parents[2]
DB = WORKSPACE / 'data' / 'ops_eval' / 'opseval.sqlite'
MANIFEST = WORKSPACE / 'docs_local' / 'ops-eval-spec-20261127' / 'benchmark' / 'manifest.json'


@unittest.skipUnless(
    DB.is_file() and MANIFEST.is_file(),
    '本地评测库与基准清单不随仓库分发（data/ops_eval、docs_local），缺少时跳过',
)
class BenchBuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        conn = sqlite3.connect(str(DB))
        cls.cases = [json.loads(r[0]) for r in conn.execute(
            'select body from benchmark_cases')]
        cls.artifacts = [json.loads(r[0]) for r in conn.execute(
            'select body from agent_artifacts')]
        conn.close()

    def test_manifest_reports_honest_achieved_counts(self):
        data = json.loads(MANIFEST.read_text(encoding='utf-8'))
        self.assertEqual(data['achieved']['g1_cases'], 14)
        self.assertEqual(data['achieved']['g3_cases'], 112)
        self.assertEqual(data['achieved']['total_cases'], 126)
        self.assertEqual(data['achieved']['v4_artifacts_registered'], 44)
        self.assertEqual(data['targets_are_design_parameters']['judge_bench'], 3000)

    def test_all_cases_are_gold_grades(self):
        self.assertTrue(self.cases)
        self.assertTrue(all(c['evidence_grade'] in (G1, G3) for c in self.cases))

    def test_event_grouped_isolation(self):
        from ops_eval.benchmark._common import make_case
        objects = [make_case(
            case_id=c['case_id'], event_id=c['event_id'],
            task_type=c['task_type'], grade=c['evidence_grade'],
            inputs=c['inputs'], expected=c['expected'], split=c['split'])
            for c in self.cases]
        self.assertTrue(assert_event_isolation(objects))
        self.assertTrue(assert_no_silver_in_gold(objects))

    def test_split_counts_sum_to_all_cases(self):
        counts = Counter(c['split'] for c in self.cases)
        self.assertEqual(sum(counts.values()), len(self.cases))
        self.assertIn('frozen_holdout', counts)

    def test_v4_artifacts_registered_as_targets_not_cases(self):
        self.assertEqual(len(self.artifacts), 44)
        self.assertTrue(all(a.get('artifact_type') for a in self.artifacts))
        self.assertFalse(any(a.get('expected') for a in self.artifacts))

    def test_g3_cases_marked_synthetic(self):
        g3 = [c for c in self.cases if c['evidence_grade'] == G3]
        self.assertTrue(all(c['inputs'].get('synthetic') is True for c in g3))


if __name__ == '__main__':
    unittest.main()
