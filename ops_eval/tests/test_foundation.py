import json
import tempfile
import unittest
from pathlib import Path

from ops_eval.config import load_config, parse_yaml
from ops_eval.schemas import (
    ACCEPTANCE_STATES, EVAL_MODES, GOLD_GRADES, JUDGE_ROLES, KNOWLEDGE_BASES,
    SILVER_GRADES, AcceptanceResult, BenchmarkCase, EvidenceRef, Judgment,
)
from ops_eval.store import OpsEvalStore, content_hash


class FoundationTests(unittest.TestCase):
    def test_parse_yaml_nested_and_scalars(self):
        cfg = parse_yaml('a:\n  b: true\n  c: 3\n  d: "x y"\ne: none\n')
        self.assertEqual(cfg, {'a': {'b': True, 'c': 3, 'd': 'x y'}, 'e': None})

    def test_real_config_guardrails(self):
        cfg = load_config(Path(__file__).resolve().parents[1] / 'config.yaml')
        self.assertFalse(cfg['evaluation']['human_review_required'])
        self.assertFalse(cfg['evaluation']['automatic_publication'])
        self.assertFalse(cfg['providers']['paid_fallback'])
        self.assertTrue(cfg['boundary']['equivalence_to_official_ops_unproven'])

    def test_grade_separation(self):
        self.assertFalse(GOLD_GRADES & SILVER_GRADES)

    def test_contract_enums(self):
        self.assertEqual(len(KNOWLEDGE_BASES), 7)
        self.assertEqual(len(JUDGE_ROLES), 7)
        self.assertEqual(len(ACCEPTANCE_STATES), 6)
        self.assertEqual(len(EVAL_MODES), 3)

    def test_acceptance_result_is_proxy(self):
        r = AcceptanceResult('a1', 'ABSTAIN')
        d = r.as_dict()
        self.assertTrue(d['proxy_only'])

    def test_store_append_only_and_versions(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OpsEvalStore(Path(tmp) / 's.sqlite')
            digest = store.append('benchmark_cases', case_id='c1', event_id='e1',
                                  split='development', grade='G1', version='v1',
                                  body={'inputs': {'q': 'x'}})
            self.assertEqual(len(digest), 64)
            store.append('benchmark_cases', case_id='c1', event_id='e1',
                         split='development', grade='G1', version='v2',
                         body={'inputs': {'q': 'y'}})
            rows = store.rows('benchmark_cases', where={'case_id': 'c1'})
            self.assertEqual(len(rows), 2)
            self.assertEqual(store.latest('benchmark_cases', 'case_id', 'c1')['version'], 'v2')

    def test_store_rejects_wrong_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = OpsEvalStore(Path(tmp) / 's.sqlite')
            with self.assertRaises(ValueError):
                store.append('judge_models', model_id='m1', wrong='x')

    def test_content_hash_stable(self):
        a = {'b': 2, 'a': 1}
        b = {'a': 1, 'b': 2}
        self.assertEqual(content_hash(a), content_hash(b))

    def test_evidence_ref_as_dict(self):
        ev = EvidenceRef('official_document', 'https://example.com', '原文',
                         '活动资源申请', evidence_status='verified')
        d = ev.as_dict()
        self.assertEqual(d['quote'], '原文')
        self.assertEqual(d['captured_at'], '')


if __name__ == '__main__':
    unittest.main()
