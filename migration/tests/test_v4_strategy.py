"""真实评测策略提案测试（离线）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ops_eval.store import OpsEvalStore
from migration.v4_strategy import propose, summarize


def judge_body(fact=0.5, source=0.9):
    return {'judge': {'judge_id': 'deepseek-chat', 'scores': [
        {'dimension': 'fact_accuracy', 'score': fact},
        {'dimension': 'source_traceability', 'score': source},
        {'dimension': 'actionability', 'score': 0.9},
        {'dimension': 'risk_compliance', 'score': 0.9},
    ]}}


class StrategyTests(unittest.TestCase):
    def test_summarize_and_propose_low_dimension(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpsEvalStore(Path(tmp) / 'ops.sqlite')
            store.append('raw_judgments', judgment_id='j1', request_id='d1',
                         body=judge_body(0.5, 0.9))
            store.append('acceptance_results', artifact_id='d1',
                         status='reject', body={'request_id': 'd1'})
            summary = summarize(store)
            proposals = propose(summary)
        self.assertEqual(summary['acceptance'], {'reject': 1})
        self.assertEqual(summary['averages']['fact_accuracy'], 0.5)
        self.assertEqual(len(proposals), 1)
        self.assertEqual(proposals[0]['target'], 'fact_accuracy')
        self.assertIn('never_auto_apply', proposals[0]['guardrails'])

    def test_no_proposals_when_all_high(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpsEvalStore(Path(tmp) / 'ops.sqlite')
            store.append('raw_judgments', judgment_id='j1', request_id='d1',
                         body=judge_body(0.95, 0.95))
            self.assertEqual(propose(summarize(store)), [])

    def test_bad_body_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpsEvalStore(Path(tmp) / 'ops.sqlite')
            store.append('raw_judgments', judgment_id='j1', request_id='d1',
                         body={'judge': {'scores': [{'dimension': 'fact_accuracy',
                                                     'score': 'bad'}]}})
            summary = summarize(store)
        self.assertEqual(summary['counts']['fact_accuracy'], 0)

    def test_proposal_ids_are_stable_and_sequential(self) -> None:
        summary = {'acceptance': {}, 'counts': {'fact_accuracy': 1,
                                                'source_traceability': 1,
                                                'actionability': 1,
                                                'risk_compliance': 1},
                   'averages': {'fact_accuracy': 0.5, 'source_traceability': 0.5,
                                'actionability': 0.5, 'risk_compliance': 0.5}}
        proposals = propose(summary)
        self.assertEqual([p['proposal_id'] for p in proposals],
                         [f'TAP-V4-STRAT-{i:03d}' for i in range(1, 5)])


if __name__ == '__main__':
    unittest.main()
