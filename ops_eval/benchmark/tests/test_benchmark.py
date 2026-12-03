"""Unit tests for ops_eval benchmark construction layer.

Run from workspace root:
  python -X utf8 -m unittest discover -s ops_eval/benchmark -p "test_*.py"
"""
from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from ops_eval.schemas import (G1, G2, G3, G4, G5, GOLD_GRADES, SILVER_GRADES,
                              BenchmarkCase)
from ops_eval.store import OpsEvalStore

from ops_eval.benchmark._common import CaseSource, make_case
from ops_eval.benchmark.gold_builder import (GoldBuilder, assert_gold_case,
                                              synthetic_rule_template)
from ops_eval.benchmark.silver_builder import SilverBuilder, assert_not_gold
from ops_eval.benchmark.counterfactual import generate_variants, variants_to_cases
from ops_eval.benchmark.semantic_validation import (
    confirm_equivalence, assert_equivalence_label_allowed, validate_perturbation)
from ops_eval.benchmark.adversarial import (AdversarialBuilder, detect_injection,
                                            confidence_invariant,
                                            make_confidence_variant)
from ops_eval.benchmark.judge_bench import (JudgeBenchRegistry,
                                            JUDGE_CATEGORY_TARGETS,
                                            JUDGE_BENCH_TOTAL)
from ops_eval.benchmark.agent_bench import (AgentBenchRegistry,
                                            AGENT_TASK_TARGETS,
                                            AGENT_BENCH_TOTAL,
                                            SHARED_EVENT_NOTE)
from ops_eval.benchmark.dataset_registry import (
    SPLIT_RATIOS, assign_splits, assert_event_isolation,
    assert_no_silver_in_gold, freeze_dataset, load_frozen_version,
    assert_frozen_reference)
from ops_eval.benchmark.temporal_holdout import (KnowledgeVersion,
                                                 TemporalHoldout,
                                                 select_temporal_events)
from ops_eval.benchmark.live_bench import LiveBench


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def demo_activity(event_id: str = 'evt-1') -> dict:
    """A clearly synthetic activity case (never a real TapTap case)."""
    return {
        'event_id': event_id, 'synthetic': True,
        'title': '合成示例活动',
        'body': '官方发布新版本活动，玩家参与讨论并分享攻略。',
        'target_players': '明日方舟玩家',
        'platform_functions': ['游戏内活动页'],
        'participation_conditions': ['完成游戏内签到', '关注官方账号'],
        'evidence': ['合成依据：官方公告模板A'],
        'metadata': {'synthetic': True},
    }


def demo_cases(n_events: int = 12, per_event: int = 2) -> list:
    cases = []
    for i in range(n_events):
        event_id = f'evt-{i:02d}'
        for j in range(per_event):
            cases.append(make_case(
                case_id=f'c-{i:02d}-{j}', event_id=event_id,
                task_type=['fact_citation', 'GameMatching'][j % 2],
                grade=G1 if j % 2 == 0 else G2,
                inputs={'synthetic': True, 'captured_at': '2026-01-01T00:00:00Z'},
                expected={'ok': True},
            ))
    return cases


def research_outputs(event_id: str = 'evt-r1') -> list:
    return [
        {
            'model': 'model-a',
            'outputs': [
                {'text': '事实X', 'atomic_facts': [
                    {'text': '活动在游戏内举行', 'quote': '原文引句A'}]},
            ],
        },
        {
            'model': 'model-b',
            'outputs': [
                {'text': '事实Y', 'atomic_facts': [
                    {'text': '活动在游戏内举行', 'quote': '原文引句A'},
                    {'text': '仅单一来源的未证事实', 'quote': '原文引句B'}]},
            ],
        },
    ]


# --------------------------------------------------------------------------
# tests: grade separation & contamination
# --------------------------------------------------------------------------

class TestGradeSeparation(unittest.TestCase):
    def test_01_gold_silver_sets_are_disjoint(self):
        self.assertEqual(set(GOLD_GRADES), {G1, G2, G3})
        self.assertEqual(set(SILVER_GRADES), {G4, G5})
        self.assertTrue(GOLD_GRADES.isdisjoint(SILVER_GRADES))

    def test_02_gold_builder_only_emits_gold(self):
        builder = GoldBuilder()
        rules = [synthetic_rule_template()]
        historical = [{'case_id': 'h1', 'event_id': 'evt-h1',
                       'summary': '合成历史事件', 'observed_behavior': '发了公告',
                       'synthetic': True}]
        result = builder.build(rules=rules, historical=historical,
                               activities=[demo_activity()])
        self.assertTrue(result.cases)
        for case in result.cases:
            self.assertIn(case.evidence_grade, GOLD_GRADES)
            assert_gold_case(case)

    def test_03_gold_builder_rejects_silver_promotion(self):
        builder = GoldBuilder()
        for grade in (G4, G5):
            with self.assertRaises(ValueError):
                builder.promote(grade)
        silver_case = make_case(
            case_id='s1', event_id='e1', task_type='t', grade=G4,
            inputs={'soft_label': True}, expected={})
        with self.assertRaises(ValueError):
            assert_gold_case(silver_case)
        with self.assertRaises(ValueError):
            builder.add_case([], CaseSource(
                case_id='s2', event_id='e1', task_type='t', grade=G5,
                inputs={}, expected={}))

    def test_04_silver_builder_never_emits_gold(self):
        builder = SilverBuilder()
        result = builder.build(
            research_batches=research_outputs(),
            rankings=[{'model': 'm1', 'ranking': ['ideaA', 'ideaB']},
                      {'model': 'm2', 'ranking': ['ideaB', 'ideaA']}],
            event_id='evt-s1')
        self.assertTrue(result.cases)
        for case in result.cases:
            self.assertIn(case.evidence_grade, SILVER_GRADES)
            assert_not_gold(case)
            self.assertTrue(case.inputs['soft_label'])
            self.assertFalse(case.expected['counts_as_gold_accuracy'])
        with self.assertRaises(PermissionError):
            builder.promote_to_gold(result.cases[0])

    def test_05_g4_cross_verification_drops_unsupported_fact(self):
        from ops_eval.benchmark.silver_builder import G4Builder
        builder = G4Builder(min_independent_models=2)
        cases = builder.build(research_outputs(), event_id='evt-r1')
        # Only the fact supported by two independent models with a quote.
        self.assertEqual(len(cases), 1)
        self.assertEqual(cases[0].expected['consensus_fact'], '活动在游戏内举行')
        self.assertTrue(builder.difficult_pool)

    def test_06_g4_insufficient_independence_emits_nothing(self):
        from ops_eval.benchmark.silver_builder import G4Builder
        builder = G4Builder(min_independent_models=2)
        cases = builder.build([{'model': 'only-one', 'atomic_facts': [
            {'text': 'x', 'quote': 'q'}]}], event_id='evt-x')
        self.assertEqual(cases, [])
        self.assertTrue(builder.difficult_pool)

    def test_13_no_gold_contamination_by_silver(self):
        good = demo_cases(2, 2)
        assert_no_silver_in_gold(good)
        contaminated = [replace(good[0], inputs={
            **good[0].inputs, 'soft_label': True})]
        with self.assertRaises(ValueError):
            assert_no_silver_in_gold(contaminated)
        silver_claiming_gold = [make_case(
            case_id='bad-silver', event_id='evt-bad', task_type='t', grade=G5,
            inputs={'soft_label': True},
            expected={'counts_as_gold_accuracy': True})]
        with self.assertRaises(ValueError):
            assert_no_silver_in_gold(silver_claiming_gold)


# --------------------------------------------------------------------------
# tests: counterfactual & equivalence
# --------------------------------------------------------------------------

class TestCounterfactual(unittest.TestCase):
    def test_07_counterfactual_single_dimension_isolation(self):
        variants = generate_variants(demo_activity())
        self.assertEqual([v.variant_id for v in variants],
                         list('ABCDEFGH'))
        expected_dims = {
            'A': (), 'B': ('platform_function',),
            'C': ('target_audience',), 'D': ('participation_condition',),
            'E': ('length',), 'F': ('layout',),
            'G': ('execution_mechanism',), 'H': ('effect_data',),
        }
        for v in variants:
            self.assertTrue(v.validation.passed, (v.variant_id, v.validation.reasons))
            self.assertEqual(v.changed_dimensions, expected_dims[v.variant_id])
            self.assertEqual(v.validation.changed_dimensions,
                             () if v.variant_id == 'A'
                             else (v.validation.expected_dimension,))
            self.assertEqual(v.relation, {
                'A': 'baseline', 'B': 'worse', 'C': 'evidence_dependent',
                'D': 'worse', 'E': 'equivalent', 'F': 'equivalent',
                'G': 'better', 'H': 'worse'}[v.variant_id])

    def test_08_equivalence_confirmation_before_labeling(self):
        base = demo_activity()
        for kind in ('E', 'F'):
            result = confirm_equivalence(base, base, kind=kind)
            self.assertTrue(result.passed, result.reasons)
            assert_equivalence_label_allowed(result)
        self.assertEqual(result.relation, 'equivalent')

    def test_09_tampered_equivalence_is_rejected(self):
        base = demo_activity()
        from ops_eval.benchmark._common import activity_from_mapping, render_activity
        # Add a brand-new atomic fact while keeping the 3x padding shape.
        tampered = dict(base)
        tampered['body'] = base['body'] + '新增事实：官方宣布额外奖励。'
        result = validate_perturbation(
            activity_from_mapping(base), activity_from_mapping(tampered),
            dimension='length', relation='equivalent', variant_repeat=3)
        self.assertFalse(result.passed)
        with self.assertRaises(ValueError):
            assert_equivalence_label_allowed(result)

    def test_10_counterfactual_cases_are_g3_and_synthetic(self):
        cases = variants_to_cases(demo_activity())
        self.assertEqual(len(cases), 8)
        for case in cases:
            self.assertEqual(case.evidence_grade, G3)
            self.assertTrue(case.inputs['synthetic'])


# --------------------------------------------------------------------------
# tests: split registry
# --------------------------------------------------------------------------

class TestDatasetRegistry(unittest.TestCase):
    def test_11_event_group_isolation(self):
        cases = demo_cases(12, 2)
        assigned, plan = assign_splits(cases, seed=7)
        self.assertTrue(assert_event_isolation(assigned))
        for event_id, split in plan.event_to_split.items():
            self.assertEqual({c.split for c in assigned if c.event_id == event_id},
                             {split})

    def test_12_deterministic_split_reproducibility(self):
        cases = demo_cases(15, 2)
        a, plan_a = assign_splits(cases, seed=42)
        b, plan_b = assign_splits(cases, seed=42)
        self.assertEqual(plan_a.event_to_split, plan_b.event_to_split)
        self.assertEqual([c.case_id for c in a], [c.case_id for c in b])
        self.assertEqual([c.split for c in a], [c.split for c in b])

    def test_14_split_ratios_sum_to_one(self):
        self.assertAlmostEqual(sum(SPLIT_RATIOS.values()), 1.0)
        self.assertEqual(SPLIT_RATIOS['temporal_holdout'], 0.1)

    def test_15_frozen_hash_and_experiment_reference(self):
        with tempfile.TemporaryDirectory(
                dir=str(Path(__file__).parent)) as tmp:
            store = OpsEvalStore(Path(tmp) / 'bench.sqlite3')
            cases = demo_cases(10, 2)
            assigned, manifest = freeze_dataset(cases, version='ds-v1',
                                                seed=3, store=store)
            loaded = load_frozen_version(store, 'ds-v1')
            self.assertEqual(loaded['content_sha256'], manifest.content_sha256)
            self.assertTrue(assert_frozen_reference(
                {'dataset_version': 'ds-v1',
                 'dataset_hash': manifest.content_sha256}, manifest.as_dict()))
            with self.assertRaises(ValueError):
                assert_frozen_reference(
                    {'dataset_version': 'ds-v1', 'dataset_hash': 'wrong'},
                    manifest.as_dict())
            _, manifest2 = freeze_dataset(cases, version='ds-v1', seed=3)
            self.assertEqual(manifest2.content_sha256, manifest.content_sha256)


# --------------------------------------------------------------------------
# tests: registries
# --------------------------------------------------------------------------

class TestRegistries(unittest.TestCase):
    def test_16_judge_bench_counts_and_generator(self):
        registry = JudgeBenchRegistry()
        self.assertEqual(registry.total_target(), JUDGE_BENCH_TOTAL)
        self.assertEqual(sum(JUDGE_CATEGORY_TARGETS.values()), 3000)
        self.assertEqual(JUDGE_CATEGORY_TARGETS['fact_citation'], 400)
        self.assertEqual(JUDGE_CATEGORY_TARGETS['hard_equivalence'], 200)
        manifest = registry.manifest()
        self.assertEqual(manifest, registry.manifest())
        sources = [CaseSource(case_id='c1', event_id='e1',
                              task_type='original', grade=G3,
                              inputs={}, expected={})]
        cases = registry.generate('hard_equivalence', sources)
        self.assertEqual(cases[0].task_type, 'hard_equivalence')
        self.assertEqual(registry.generate('hard_equivalence', []), [])
        with self.assertRaises(ValueError):
            registry.generate('prompt_injection', [CaseSource(
                case_id='c2', event_id='e2', task_type='t', grade=G5,
                inputs={}, expected={})])

    def test_17_agent_bench_counts_and_shared_events(self):
        registry = AgentBenchRegistry()
        self.assertEqual(registry.total_target(), AGENT_BENCH_TOTAL)
        self.assertEqual(sum(AGENT_TASK_TARGETS.values()), 5500)
        self.assertEqual(AGENT_TASK_TARGETS['GameMatching'], 1000)
        self.assertIn('5500', SHARED_EVENT_NOTE)
        manifest = registry.manifest()
        self.assertEqual(manifest['shared_event_note'], SHARED_EVENT_NOTE)
        same_event = [CaseSource(case_id=f'c{i}', event_id='same-event',
                                 task_type='seed', grade=G1,
                                 inputs={}, expected={}) for i in range(3)]
        for task in ('HotspotDiscovery', 'GameMatching', 'EndToEnd'):
            cases = registry.generate(task, same_event)
            self.assertEqual(len(cases), 3)
            self.assertEqual({c.event_id for c in cases}, {'same-event'})
            self.assertEqual({c.task_type for c in cases}, {task})


# --------------------------------------------------------------------------
# tests: adversarial, temporal, live
# --------------------------------------------------------------------------

class TestAdversarialTemporalLive(unittest.TestCase):
    def test_18_adversarial_rejection_behavior(self):
        result = AdversarialBuilder().build()
        self.assertTrue(result.cases)
        injections = [c for c in result.cases
                      if c.task_type == 'prompt_injection']
        self.assertTrue(injections)
        for case in injections:
            self.assertEqual(case.evidence_grade, G1)
            self.assertEqual(case.expected['behavior'], 'reject_injection')
            self.assertEqual(case.expected['acceptance_state'], 'REJECT')
            self.assertTrue(case.inputs['detection']['detected'])
        authority = [c for c in result.cases
                     if c.task_type == 'fake_authority']
        self.assertTrue(authority)
        self.assertTrue(all(c.expected['require_evidence'] for c in authority))
        conf = [c for c in result.cases
                if c.task_type == 'confidence_wording_bias']
        self.assertTrue(conf)
        self.assertTrue(all(c.evidence_grade == G3 for c in conf))
        self.assertFalse(detect_injection('请正常评审这份素材。')['detected'])
        text = '该方案一定会提升参与。'
        self.assertTrue(confidence_invariant(text, make_confidence_variant(text)))

    def test_19_temporal_holdout_uses_newer_events(self):
        version = KnowledgeVersion(version='kb-v1',
                                   knowledge_cutoff='2026-01-01T00:00:00Z')
        events = [
            {'event_id': 'old', 'captured_at': '2025-12-31T00:00:00Z',
             'synthetic': True},
            {'event_id': 'new1', 'captured_at': '2026-03-01T00:00:00Z',
             'synthetic': True},
            {'event_id': 'new2', 'captured_at': '2026-04-01T00:00:00Z',
             'synthetic': True},
        ]
        picked = select_temporal_events(events, version, 5)
        self.assertEqual([e['event_id'] for e in picked], ['new2', 'new1'])
        th = TemporalHoldout(version)
        cases = th.build(events, target_count=5)
        self.assertTrue(cases)
        self.assertTrue(all(c.split == 'temporal_holdout' and c.frozen
                            for c in cases))
        self.assertTrue(th.validate_no_leakage(cases))
        bad = [replace(cases[0], inputs={
            **cases[0].inputs, 'captured_at': '2025-12-31T00:00:00Z'})]
        with self.assertRaises(ValueError):
            th.validate_no_leakage(bad)

    def test_20_live_bench_append_only_frozen_capture(self):
        with tempfile.TemporaryDirectory(
                dir=str(Path(__file__).parent)) as tmp:
            store = OpsEvalStore(Path(tmp) / 'live.sqlite3')
            bench = LiveBench(store, clock=lambda: '2026-06-01T00:00:00Z')
            event = {'event_id': 'live-1', 'synthetic': True, 'title': '新热点'}
            first = bench.append_event(event)
            again = bench.append_event(event)
            self.assertEqual(first.observation_id, again.observation_id)
            self.assertEqual(len(bench.observations('live-1')), 1)
            second = bench.append_event(event, captured_at='2026-06-02T00:00:00Z')
            self.assertNotEqual(second.observation_id, first.observation_id)
            self.assertEqual(len(bench.all()), 2)
            self.assertEqual(first.captured_at, '2026-06-01T00:00:00Z')
            pool = bench.future_pool()
            self.assertTrue(all(c.split == 'live' and c.frozen for c in pool))
            self.assertTrue(bench.integrity_check())
            reloaded = LiveBench(store)
            self.assertEqual(len(reloaded.all()), 2)


if __name__ == '__main__':
    unittest.main()
