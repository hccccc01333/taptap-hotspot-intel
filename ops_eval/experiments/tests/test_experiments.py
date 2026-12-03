# -*- coding: utf-8 -*-
"""Experiment isolation, ablation, replay freeze, prospective and regression."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ops_eval.experiments.ablation import run_ablation, version_comparison
from ops_eval.experiments.agent_experiment import run_agent_experiment
from ops_eval.experiments.common import ExperimentLeakage, FrozenDataset
from ops_eval.experiments.historical_replay import (
    NO_CAUSAL_CLAIM, NON_ADOPTION_NOTE, run_historical_replay)
from ops_eval.experiments.judge_experiment import run_judge_experiment
from ops_eval.experiments.prospective import (
    NO_CAUSAL_CLAIM as NO_PROSPECTIVE_CAUSAL_CLAIM, NO_PROOF_UNPUBLISHED,
    ProspectiveLog, analyze_event, analyze_matching)
from ops_eval.experiments.regression import FrozenSetMismatch, RegressionTracker
from ops_eval.store import OpsEvalStore

BASE = Path(__file__).resolve().parents[1] / 'state'
BASE.mkdir(parents=True, exist_ok=True)


def temp_store(test: unittest.TestCase) -> tuple[OpsEvalStore, Path]:
    tmp = tempfile.TemporaryDirectory(dir=BASE)
    test.addCleanup(tmp.cleanup)
    return OpsEvalStore(Path(tmp.name) / 'ops.db'), Path(tmp.name)


class ConstantClient:
    """Injected fake: deterministic answer, no network, no keys."""

    def __init__(self, answer: str = 'A') -> None:
        self.answer = answer
        self.calls: list[str] = []

    def complete(self, prompt, *, model, max_tokens, event_id, session, **kwargs):
        self.calls.append(prompt)
        return {'text': self.answer}


class ExperimentLayerTests(unittest.TestCase):
    def test_experiment_isolation_and_frozen_hash(self):
        left = FrozenDataset.from_cases(
            'judge', [
                {'case_id': 'c1', 'event_id': 'e1', 'evidence_grade': 'G1',
                 'inputs': {'A': 'x', 'B': 'y'}, 'expected': {'winner': 'A'}},
                {'case_id': 'c2', 'event_id': 'e2', 'evidence_grade': 'G4',
                 'inputs': {'A': 'x', 'B': 'y'}, 'expected': {'winner': 'B'}},
            ], split='calibration', version='v1')
        again = FrozenDataset.from_cases(
            'judge', list(left.cases), split='calibration', version='v1')
        self.assertEqual(left.dataset_hash, again.dataset_hash)
        self.assertEqual(len(left.case_hashes), 2)
        self.assertEqual(len(left.event_ids()), 2)
        same_split = FrozenDataset.from_cases(
            'agent', [{'case_id': 'c3', 'event_id': 'e3'}], split='calibration')
        with self.assertRaises(ExperimentLeakage):
            left.assert_isolated(same_split)
        overlap = FrozenDataset.from_cases(
            'agent', [{'case_id': 'c4', 'event_id': 'e1'}], split='frozen_holdout')
        with self.assertRaises(ExperimentLeakage):
            left.assert_isolated(overlap)
        clean = FrozenDataset.from_cases(
            'agent', [{'case_id': 'c5', 'event_id': 'e5'}], split='frozen_holdout')
        left.assert_isolated(clean)

    def test_judge_position_swap_abstains_on_conflict_and_separates_gold(self):
        store, _ = temp_store(self)
        cases = [
            {'case_id': 'c1', 'event_id': 'e1', 'evidence_grade': 'G1',
             'inputs': {'A': 'ALPHA', 'B': 'BETA'}, 'expected': {'winner': 'A'}},
            {'case_id': 'c2', 'event_id': 'e2', 'evidence_grade': 'G2',
             'inputs': {'A': 'ALPHA', 'B': 'BETA'}, 'expected': {'winner': 'A'}},
            {'case_id': 'c3', 'event_id': 'e3', 'evidence_grade': 'G4',
             'inputs': {'A': 'ALPHA', 'B': 'BETA'}, 'expected': {'winner': 'B'}},
        ]
        dataset = FrozenDataset.from_cases('judge', cases, split='calibration')
        client = ConstantClient('A')
        j0 = run_judge_experiment('J0', dataset, client, store=store)
        j2 = run_judge_experiment('J2', dataset, client, store=store)
        self.assertEqual(j0.metrics['n_gold'], 2)
        self.assertEqual(j0.metrics['n_silver'], 1)
        self.assertIsNotNone(j0.metrics['accuracy_gold_ci']['ci'][0])
        self.assertEqual(j0.metrics['accuracy_gold'], 1.0)
        self.assertIsNone(j0.metrics['position_consistency'])
        # AB=A and BA=A are inconsistent after position flip -> no forced tie.
        self.assertEqual(j2.metrics['position_consistency'], 0.0)
        self.assertGreater(j2.metrics['abstentions'], 0)
        self.assertLess(j2.metrics['accuracy_gold'], j0.metrics['accuracy_gold'])
        self.assertGreater(store.count('raw_judgments'), 0)

    def test_agent_pointwise_pairwise_listwise_and_qualified_denominator(self):
        store, _ = temp_store(self)
        tasks = [
            {'case_id': 't1', 'event_id': 'e1', 'task_type': 'intelligence',
             'inputs': {'prompt': '研究热点', 'context': {}},
             'expected': {'required': True, 'required_points': ['结论：值得关注', '边界：未验证'],
                          'forbidden_claims': ['保证增长'], 'baseline_score': 0.5}},
            {'case_id': 't2', 'event_id': 'e2', 'task_type': 'intelligence',
             'inputs': {'prompt': '研究热点', 'context': {}},
             'expected': {'required': True, 'required_points': ['结论：值得关注', '边界：未验证'],
                          'baseline_score': 0.5}},
            {'case_id': 't3', 'event_id': 'e3', 'task_type': 'idea',
             'inputs': {'prompt': '增长创意', 'context': {}},
             'expected': {'required': False, 'required_points': ['结论：值得关注']}},
        ]
        dataset = FrozenDataset.from_cases('agent', tasks, split='validation')

        def agent(task, features):
            expected = task['expected']
            if not expected.get('required'):
                return ''
            return '结论：值得关注。边界：未验证。效果待观察。'

        result = run_agent_experiment('A3', dataset, agent=agent, store=store)
        self.assertEqual(result.metrics['qualified_deliveries'], 2)
        self.assertEqual(result.metrics['required_deliveries'], 2)
        self.assertEqual(result.metrics['generated_deliveries'], 2)
        self.assertAlmostEqual(result.metrics['qualified_over_required'], 1.0)
        self.assertEqual(result.metrics['pairwise_w'], 2)
        self.assertEqual(result.metrics['pairwise_l'], 0)
        self.assertEqual(result.group_id, 'A3')
        self.assertIn('研究实验组', result.notes[1])
        knowledge = run_agent_experiment('A8', dataset, agent=agent, store=store)
        self.assertIn('ops_knowledge', knowledge.metrics['missing_capability_context'])

    def test_ablation_single_variable_and_version_comparison_not_attributed(self):
        store, _ = temp_store(self)
        dataset = FrozenDataset.from_cases(
            'ablation', [{'case_id': 'c1', 'event_id': 'e1'},
                         {'case_id': 'c2', 'event_id': 'e2'}], split='validation')

        def runner(config, data):
            return {'scores': [0.5 + 0.1 * int(bool(config.get('rag')))
                               + 0.2 * int(bool(config.get('panel')))] * len(data.cases),
                    'clusters': [c['event_id'] for c in data.cases]}

        base = {'rag': False, 'panel': False}
        single = run_ablation('rag_only', base, {'rag': True, 'panel': False},
                              runner, dataset, store=store, iterations=50)
        self.assertTrue(single.attributable)
        self.assertEqual(single.changed_variables, ('rag',))
        self.assertAlmostEqual(single.delta, 0.1)
        self.assertIsNotNone(single.ci['ci'][0])
        multi = run_ablation('both', base, {'rag': True, 'panel': True},
                             runner, dataset, store=store, iterations=50)
        self.assertFalse(multi.attributable)
        self.assertEqual(len(multi.changed_variables), 2)
        self.assertIn('不能归因到单一模块', multi.note)
        version = version_comparison('v3', 'v4', base, {'rag': True, 'panel': True}, 0.5, 0.8)
        self.assertEqual(version['label'], 'version_level_combined_effect')
        self.assertFalse(version['attributable_to_single_module'])

    def test_historical_replay_temporal_freeze_and_non_adoption(self):
        store, _ = temp_store(self)
        events = [{
            'event_id': 'e1', 'title': '过去热点',
            'material': [
                {'captured_at': '2026-01-01T00:00:00+00:00', 'text': '冻结前'},
                {'captured_at': '2026-03-01T00:00:00+00:00', 'text': '冻结后'},
            ],
        }]

        class Predictor:
            def run(self, point):
                return [
                    {'event_id': 'e1', 'dimension': 'hotspot_selection',
                     'prediction': '星布谷地会联动', 'target': '星布谷地'},
                    {'event_id': 'e1', 'dimension': 'game_matching',
                     'prediction': '匹配 A 游戏', 'target': 'AAA游戏'},
                    {'event_id': 'e1', 'dimension': 'content_trend',
                     'prediction': '怀旧对比', 'target': '未采用的创意'},
                ]

        class Fetch:
            def fetch(self, event_id, dimension, since=None, as_of=None):
                return {
                    'hotspot_selection': [
                        {'observed_at': '2026-02-10T00:00:00+00:00', 'adopted': True,
                         'description': '官方活动：星布谷地联动上线'}],
                    'game_matching': [
                        {'observed_at': '2026-02-11T00:00:00+00:00', 'adopted': True,
                         'description': '厂商选择了其他游戏'}],
                    'content_trend': [
                        {'observed_at': '2026-02-12T00:00:00+00:00', 'adopted': False,
                         'description': '无公开采用记录'}],
                }[dimension]

        report = run_historical_replay(events, '2026-02-01T00:00:00+00:00',
                                       Predictor(), Fetch(), store=store)
        self.assertEqual(report['dropped_future_records'], 1)
        statuses = {r['dimension']: r['status'] for r in report['rows']}
        self.assertEqual(statuses['hotspot_selection'], 'hit')
        self.assertEqual(statuses['game_matching'], 'miss')
        self.assertEqual(statuses['content_trend'], 'inconclusive')
        self.assertIn(NON_ADOPTION_NOTE, report['notes'])
        self.assertIn(NO_CAUSAL_CLAIM, report['notes'])
        self.assertEqual(report['hit_rate'], 0.5)

    def test_prospective_log_windows_and_no_causal_claim(self):
        store, _ = temp_store(self)
        log = ProspectiveLog(store)
        prediction = {'game': '明日方舟', 'activity_format': '社区话题',
                      'prediction': '怀旧对比将形成讨论',
                      'evidence': [{'captured_at': '2025-12-31T00:00:00+00:00'}]}
        observation_id = log.log_prediction(
            'e1', '2026-01-01T00:00:00+00:00', prediction,
            baseline={'likes': 100})
        with self.assertRaises(Exception):
            log.log_prediction('e2', '2026-01-01T00:00:00+00:00',
                               {'evidence': [{'captured_at': '2026-02-01T00:00:00+00:00'}]})
        self.assertEqual(len(log.pending('2025-12-31T00:00:00+00:00')), 0)
        pending = log.pending('2026-01-02T00:00:00+00:00')
        self.assertEqual([p['window_days'] for p in pending], [1])

        class Fetch:
            def fetch(self, event_id, window_days, as_of=None):
                return {'game': '明日方舟', 'activity_format': '社区话题',
                        'metrics': {'likes': 150}}

        collected = log.collect_due('2026-01-02T00:00:00+00:00', Fetch())
        self.assertEqual(len(collected['collected']), 1)
        self.assertEqual(len(log.pending('2026-02-01T00:00:00+00:00')), 4)
        collection = log.collections(observation_id)[0]
        analysis = analyze_matching(prediction, collection, baseline={'likes': 100})
        self.assertEqual(analysis['comparisons'][0]['delta'], 50.0)
        self.assertFalse(analysis['causal_claim'])
        self.assertFalse(analysis['unpublished_idea_proof'])
        self.assertIn(NO_PROSPECTIVE_CAUSAL_CLAIM, analysis['disclaimer'])
        self.assertIn(NO_PROOF_UNPUBLISHED, analysis['disclaimer'])
        self.assertFalse(analyze_event(log, 'e1')['causal_claim'])

    def test_regression_ci_preserved_and_frozen_mismatch(self):
        store, _ = temp_store(self)
        tracker = RegressionTracker(store)
        tracker.record('v3', 'ds-1', {'c1': 0.5, 'c2': 0.6},
                       clusters={'c1': 'e1', 'c2': 'e2'})
        tracker.record('v4', 'ds-1', {'c1': 0.7, 'c2': 0.8},
                       clusters={'c1': 'e1', 'c2': 'e2'})
        report = tracker.compare('v3', 'v4', iterations=100)
        self.assertAlmostEqual(report['delta'], 0.2)
        self.assertIsNotNone(report['ci']['ci'][0])
        self.assertEqual(report['ci']['method'], 'cluster')
        self.assertIn('iterations', report['ci'])
        self.assertTrue(report['significant_gain'])
        gain = tracker.quality_gain('v3', 'v4', iterations=100)
        self.assertAlmostEqual(gain['version_quality_gain'], 0.2)
        self.assertIn('ci', gain)
        tracker.record('v4b', 'ds-2', {'c1': 0.9}, clusters={'c1': 'e1'})
        with self.assertRaises(FrozenSetMismatch):
            tracker.compare('v4', 'v4b')


if __name__ == '__main__':
    unittest.main()
