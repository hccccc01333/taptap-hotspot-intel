"""评测主链回放测试（离线，临时 store）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ops_eval.store import OpsEvalStore
from scripts.v4_eval_from_store import replay, verdicts_from_body


def body(ok=True):
    scores = []
    if ok:
        scores = [
            {'dimension': 'fact_accuracy', 'score': 0.9, 'confidence': 1.0,
             'reason': '来源一致'},
            {'dimension': 'source_traceability', 'score': 0.8, 'confidence': 1.0,
             'reason': '可定位'},
            {'dimension': 'actionability', 'score': 0.9, 'confidence': 1.0,
             'reason': '可执行'},
            {'dimension': 'risk_compliance', 'score': 0.9, 'confidence': 1.0,
             'reason': '无风险'},
        ]
    return {'delivery_id': 'd1', 'judge': {'judge_id': 'deepseek-chat',
                                           'scores': scores}}


class VerdictTests(unittest.TestCase):
    def test_converts_known_dimensions(self) -> None:
        rows = verdicts_from_body(body())
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0].dimension, 'fact_accuracy')

    def test_skips_unknown_and_missing_scores(self) -> None:
        data = body()
        data['judge']['scores'].append({'dimension': 'unknown', 'score': 1})
        data['judge']['scores'].append({'dimension': 'fact_accuracy'})
        self.assertEqual(len(verdicts_from_body(data)), 4)

    def test_empty_body(self) -> None:
        self.assertEqual(verdicts_from_body({}), [])


class ReplayTests(unittest.TestCase):
    def test_replays_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpsEvalStore(Path(tmp) / 'ops.sqlite')
            store.append('raw_judgments', judgment_id='j1', request_id='d1',
                         body=body())
            first = replay(store)
            second = replay(store)
            count = store.count('acceptance_results')
        self.assertEqual(first['replayed'], 1)
        self.assertEqual(second['replayed'], 0)
        self.assertEqual(count, 1)

    def test_no_scores_is_not_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpsEvalStore(Path(tmp) / 'ops.sqlite')
            store.append('raw_judgments', judgment_id='j1', request_id='d1',
                         body=body(ok=False))
            summary = replay(store)
            count = store.count('acceptance_results')
        self.assertEqual(summary['no_scores'], 1)
        self.assertEqual(count, 0)

    def test_dry_run_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpsEvalStore(Path(tmp) / 'ops.sqlite')
            store.append('raw_judgments', judgment_id='j1', request_id='d1',
                         body=body())
            summary = replay(store, dry_run=True)
            count = store.count('acceptance_results')
        self.assertEqual(summary['replayed'], 1)
        self.assertEqual(count, 0)


if __name__ == '__main__':
    unittest.main()
