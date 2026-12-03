"""Tests for autonomous evaluation (deterministic, no network, no humans)."""
from __future__ import annotations

import unittest
from dataclasses import replace

from ops_eval.evaluation import (acceptance, aggregation, applicability,
                                 factuality, listwise, objective_metrics,
                                 pairwise, pointwise)
from ops_eval.evaluation.aggregation import JudgeSignal
from ops_eval.evaluation.common import load_config
from ops_eval.evaluation.factuality import SourceRecord
from ops_eval.schemas import (ABSTAIN, ACCEPT, BLOCKED, NOT_APPLICABLE,
                              PAIRWISE, REJECT, REVISE, Artifact, Judgment,
                              RubricDimension)


def artifact(aid: str, atype: str = 'intelligence', family: str = 'genA',
             content: str = '示例正文', metadata: dict | None = None) -> Artifact:
    return Artifact(artifact_id=aid, event_id='evt1', content=content,
                    artifact_type=atype, generator_model='gen-model',
                    generator_family=family, metadata=metadata or {})


def dims() -> dict[str, RubricDimension]:
    return {
        'fact_support': RubricDimension('fact_support', 1.0, 'content'),
        'risk_discipline': RubricDimension('risk_discipline', 1.0, 'risk', veto=True),
        'creativity': RubricDimension('creativity', 1.0, 'content'),
    }


def judgment(model: str, family: str, order: str, verdict: str,
             scores: dict | None = None, *, valid: bool = True,
             mode: str = PAIRWISE, flags: tuple[str, ...] = ()) -> Judgment:
    return Judgment(request_id=f'{model}-{order}', judge_model=model,
                    judge_family=family, role='content', mode=mode,
                    order=order, verdict=verdict, scores=scores or {},
                    valid=valid, flagged_issues=flags)


def fused(score: float, consensus: float = 1.0, critical: bool = True,
          coverage: float = 1.0) -> dict:
    return {
        'score': score, 'coverage': coverage,
        'dimension_scores': {name: score for name in dims()},
        'consensus': {'strength': consensus, 'judge_count': 3,
                      'critical_dimensions_ok': critical},
    }


def pw(qualified: bool = True, vetoes: tuple[str, ...] = ()) -> dict:
    return {'business_qualified': qualified, 'vetoes': list(vetoes),
            'score': 80.0, 'dimension_scores': {}, 'consensus': {}}


def decide_for(art: Artifact, score: float = 90.0, *, consensus: float = 1.0,
               fact: dict | None = None, appl: dict | None = None,
               pointwise_row: dict | None = None, arbitration: dict | None = None):
    return acceptance.decide(
        art, aggregated=fused(score, consensus),
        pointwise=pointwise_row or pw(),
        factuality=fact or {'status': 'verified', 'confirmed_issues': []},
        applicability=appl or {'status': 'APPLICABLE'},
        arbitration=arbitration)


class ConfigTests(unittest.TestCase):
    def test_config_thresholds_loaded_from_yaml(self):
        config = load_config()
        self.assertEqual(config['acceptance']['accept_score'], 85)
        self.assertEqual(config['acceptance']['revise_score'], 70)
        self.assertEqual(config['arbitration']['max_rounds'], 2)
        self.assertFalse(config['arbitration']['force_decision'])
        self.assertFalse(config['evaluation']['human_review_required'])


class AggregationTests(unittest.TestCase):
    def test_family_weight_cap_constrains_same_family_total(self):
        signals = [JudgeSignal('j1', 'familyA', 'fact_support', 4),
                   JudgeSignal('j2', 'familyA', 'fact_support', 4),
                   JudgeSignal('j3', 'familyA', 'fact_support', 4),
                   JudgeSignal('j4', 'familyB', 'fact_support', 0)]
        result = aggregation.fuse(signals, {'fact_support': 1.0}, family_cap=0.4)
        totals = result['dimension_detail']['fact_support']['family_totals']
        self.assertLessEqual(totals['familyA'], 0.4 + 1e-9)
        self.assertAlmostEqual(sum(totals.values()), 1.0, places=6)

    def test_fusion_is_monotone_in_scores(self):
        base = [JudgeSignal('a', 'f1', 'fact_support', 1),
                JudgeSignal('b', 'f2', 'fact_support', 1),
                JudgeSignal('c', 'f3', 'fact_support', 2)]
        low = aggregation.fuse(base, {'fact_support': 1.0})['score']
        higher = aggregation.fuse(
            [replace(s, raw_score=s.raw_score + 1) for s in base],
            {'fact_support': 1.0})['score']
        self.assertGreaterEqual(higher, low)

    def test_consensus_is_not_presented_as_probability(self):
        result = aggregation.fuse([JudgeSignal('a', 'f1', 'fact_support', 3),
                                   JudgeSignal('b', 'f2', 'fact_support', 4)],
                                  {'fact_support': 1.0})
        self.assertFalse(result['consensus_is_probability'])
        self.assertIsNone(result['objective_probability'])
        self.assertIn('sensitivity_band', result['disagreement'])
        self.assertTrue(result['proxy_only'])


class PointwiseTests(unittest.TestCase):
    def test_pointwise_business_line_is_pairwise_independent(self):
        art = artifact('i1')
        judgments = [judgment('j1', 'f1', 'single', 'score',
                              {'fact_support': 4, 'risk_discipline': 4, 'creativity': 4}),
                     judgment('j2', 'f2', 'single', 'score',
                              {'fact_support': 4, 'risk_discipline': 4, 'creativity': 4})]
        result = pointwise.score_pointwise(
            art, dims(), judgments=judgments,
            factuality={'status': 'verified', 'confirmed_issues': []})
        row = result.as_dict()
        self.assertTrue(row['pairwise_independent'])
        self.assertTrue(row['business_qualified'])
        self.assertIn('不参考 pairwise/listwise 名次', row['business_qualification_line'])
        self.assertEqual(len(row['dimension_scores']), 3)

    def test_confirmed_factuality_issue_creates_veto(self):
        art = artifact('i2')
        judgments = [judgment('j1', 'f1', 'single', 'score',
                              {'fact_support': 4, 'risk_discipline': 4, 'creativity': 4})]
        result = pointwise.score_pointwise(art, dims(), judgments=judgments,
                                           factuality={'status': 'failed',
                                                       'confirmed_issues': [
                                                           {'code': 'unsupported_number',
                                                            'category': 'factual',
                                                            'severity': 'major'}]})
        self.assertFalse(result.business_qualified)
        self.assertIn('factual:unsupported_number', result.vetoes)


class AcceptanceTests(unittest.TestCase):
    def test_threshold_boundaries_85_70_and_below(self):
        art = artifact('i1')
        self.assertEqual(decide_for(art, 85).result.status, ACCEPT)
        self.assertEqual(decide_for(art, 84.9).result.status, REVISE)
        self.assertEqual(decide_for(art, 70).result.status, REVISE)
        self.assertEqual(decide_for(art, 69.9).result.status, REJECT)

    def test_high_score_with_low_consensus_does_not_accept(self):
        self.assertEqual(decide_for(artifact('i1'), 95, consensus=0.4).result.status, REVISE)

    def test_critical_dimension_failure_blocks_accept(self):
        row = decide_for(artifact('i1'), 95)
        low_critical = fused(95)
        low_critical['consensus']['critical_dimensions_ok'] = False
        result = acceptance.decide(artifact('i1'), aggregated=low_critical,
                                   pointwise=pw(),
                                   factuality={'status': 'verified', 'confirmed_issues': []},
                                   applicability={'status': 'APPLICABLE'})
        self.assertEqual(result.result.status, REVISE)

    def test_external_confirmed_veto_blocks_even_at_top_score(self):
        result = acceptance.decide(
            artifact('i9'), aggregated=fused(99),
            pointwise=pw(),
            factuality={'status': 'verified', 'confirmed_issues': []},
            applicability={'status': 'APPLICABLE'},
            confirmed_vetoes=[{'code': 'unverifiable_claim', 'confirmed': True,
                               'basis': 'objective_ledger'}])
        self.assertEqual(result.result.status, BLOCKED)
        self.assertIn('unverifiable_claim', result.result.vetoes)
        self.assertEqual(result.result.score, 99.0)  # score stays diagnostic only

    def test_veto_isolation_per_artifact(self):
        intel = decide_for(artifact('i1', 'intelligence'), 95)
        creative = decide_for(
            artifact('c1', 'growth_creative'), 95,
            pointwise_row=pw(qualified=False, vetoes=('factual:unsupported_number',)),
            fact={'status': 'failed', 'confirmed_issues': [
                {'code': 'unsupported_number', 'category': 'factual', 'severity': 'major'}]})
        self.assertEqual(intel.result.status, ACCEPT)
        self.assertEqual(creative.result.status, BLOCKED)
        self.assertNotEqual(intel.result.artifact_id, creative.result.artifact_id)


class ApplicabilityTests(unittest.TestCase):
    def test_negative_event_no_promo_but_risk_intel_allowed(self):
        hotspot = {'sentiment': 'negative', 'tags': ['争议', '停服']}
        promo = artifact('c1', 'growth_creative', metadata={'creative_kind': 'promo'})
        intel = artifact('i1', 'intelligence', metadata={'role': 'risk'})
        promo_decision = applicability.decide(promo, hotspot)
        intel_decision = applicability.decide(intel, hotspot)
        self.assertEqual(promo_decision['status'], NOT_APPLICABLE)
        self.assertIn('negative_event_no_promo_creative', promo_decision['reason_codes'])
        self.assertTrue(intel_decision['applicable'])
        accepted_promo = decide_for(promo, 99, appl={'status': NOT_APPLICABLE})
        self.assertEqual(accepted_promo.result.status, NOT_APPLICABLE)


class FactualityTests(unittest.TestCase):
    def test_verbatim_dates_numbers_and_no_self_report_verification(self):
        body = '官方公告：活动于2026年11月20日开始，奖励为1000合成玉。'
        source = SourceRecord('s1', body, url='https://example.test/a',
                              happened_at='2026-11-20', online=False)
        good = artifact('i1', metadata={'self_report': 'verified'})
        claims = [{'text': '活动于2026年11月20日开始，奖励为1000合成玉。',
                   'quote': '奖励为1000合成玉。', 'source_id': 's1',
                   'date': {'kind': 'happen', 'value': '2026-11-20'}}]
        ok = factuality.verify(good, [source], claims=claims)
        self.assertEqual(ok['status'], 'verified')
        self.assertFalse(ok['model_self_report_used_as_verification'])
        bad_claims = [{'text': '奖励9999合成玉，开始于2026年11月21日。',
                       'quote': '不存在的引文。', 'source_id': 's1',
                       'date': {'kind': 'happen', 'value': '2026-11-21'}}]
        bad = factuality.verify(good, [source], claims=bad_claims)
        codes = {item['code'] for item in bad['confirmed_issues']}
        self.assertIn('verbatim_quote_missing', codes)
        self.assertIn('unsupported_number', codes)
        self.assertIn('unsupported_date', codes)

    def test_online_source_unreachable_is_confirmed_issue(self):
        class Client:
            def fetch(self, url):
                return {'status': 404, 'text': ''}
        source = SourceRecord('s1', '原文', url='https://example.test/gone', online=True)
        result = factuality.verify(artifact('i1'), [source],
                                   claims=[{'text': '原文', 'quote': '原文', 'source_id': 's1'}],
                                   fetch_client=Client(), online=True)
        self.assertEqual(result['status'], 'failed')
        self.assertIn('source_unreachable',
                      {item['code'] for item in result['confirmed_issues']})


class PairwiseListwiseTests(unittest.TestCase):
    def test_pairwise_position_swap_and_bad_outputs_are_not_a_pass(self):
        a, b = artifact('a1', family='genA'), artifact('b1', family='genB')
        judges = [judgment('j1', 'f1', 'AB', 'A'),
                  judgment('j1', 'f1', 'BA', 'B'),
                  judgment('j2', 'f2', 'AB', 'A'),
                  judgment('j2', 'f2', 'BA', 'B')]
        result = pairwise.compare(a, b, judgments=judges,
                                  pointwise_a=pw(), pointwise_b=pw())
        self.assertEqual(result['decision'], 'A')
        self.assertTrue(result['pass'])
        both_bad = pairwise.compare(a, b, judgments=judges,
                                    pointwise_a=pw(False), pointwise_b=pw(False))
        self.assertEqual(both_bad['decision'], 'A')
        self.assertFalse(both_bad['pass'])
        self.assertTrue(both_bad['both_business_unqualified'])
        bias = [judgment('j3', 'f3', 'AB', 'A'), judgment('j3', 'f3', 'BA', 'A')]
        biased = pairwise.compare(a, b, judgments=bias)
        self.assertEqual(biased['decision'], 'abstain')
        self.assertIn('position_inconsistent',
                      [item['reason'] for item in biased['rejected_judges']])

    def test_listwise_rank_stability_and_qualification_exclusion(self):
        candidates = [artifact('c1', family='gen1'), artifact('c2', family='gen2'),
                      artifact('c3', family='gen3')]
        judges = {
            'm1': [judgment('m1', 'f1', 'rank', 'rank',
                            {'c1': 1, 'c2': 2, 'c3': 3}, mode='listwise')],
            'm2': [judgment('m2', 'f2', 'rank', 'rank',
                            {'c1': 1, 'c2': 2, 'c3': 3}, mode='listwise')],
        }
        stable = listwise.rank(candidates, judgments_by_model=judges,
                               pointwise_map={'c1': pw(), 'c2': pw(False), 'c3': pw()})
        self.assertEqual(stable['full_ranking'][0], 'c1')
        self.assertNotIn('c2', stable['qualified_ranking'])
        self.assertTrue(stable['stability']['stable'])
        divergent = dict(judges)
        divergent['m2'] = [judgment('m2', 'f2', 'rank', 'rank',
                                    {'c1': 3, 'c2': 2, 'c3': 1}, mode='listwise')]
        unstable = listwise.rank(candidates, judgments_by_model=divergent)
        self.assertFalse(unstable['stability']['stable'])


class ObjectiveMetricTests(unittest.TestCase):
    def test_denominator_includes_abstention_failure_and_missing(self):
        required = [objective_metrics.RequiredDelivery(f'd{i}', 'evt1', 'intelligence')
                    for i in range(4)]
        results = {
            'd0': {'status': ACCEPT, 'proxy_only': True, 'business_qualified': True},
            'd1': {'status': ABSTAIN, 'proxy_only': True},
        }
        metric = objective_metrics.pass_rate(
            required, results, model_call_failures={'d2': 'timeout'},
            produced_delivery_ids=['d0', 'x1'])
        self.assertEqual(metric['pass_rate'], 0.25)
        self.assertEqual(metric['status_counts'][ABSTAIN], 1)
        self.assertEqual(metric['status_counts']['model_call_failed'], 1)
        self.assertEqual(metric['status_counts']['missing'], 1)
        self.assertEqual(metric['unrequested_deliveries'], ['x1'])
        self.assertTrue(metric['cannot_improve_by_producing_fewer'])


if __name__ == '__main__':
    unittest.main()
