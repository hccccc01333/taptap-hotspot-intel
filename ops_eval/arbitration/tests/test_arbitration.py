"""Tests for automated, no-human arbitration (max 2 rounds, never forced)."""
from __future__ import annotations

import json
import unittest

from ops_eval.arbitration import (counterargument, disagreement,
                                  evidence_research, final_decision,
                                  independent_review)
from ops_eval.evaluation.acceptance import decide
from ops_eval.evaluation.common import load_config
from ops_eval.evaluation.factuality import SourceRecord
from ops_eval.schemas import (ABSTAIN, PAIRWISE, Artifact, Judgment,
                              RubricDimension)


class StubModelClient:
    """Injected model/fetch client: returns a fixed content string."""

    def __init__(self, content: str):
        self.content = content
        self.calls: list[dict] = []

    def complete(self, prompt, *, model='', session=''):
        self.calls.append({'prompt': prompt, 'model': model, 'session': session})
        return {'content': self.content}


class StubFetchClient:
    def __init__(self, status=200, text=''):
        self.status = status
        self.text = text

    def fetch(self, url):
        return {'status': self.status, 'text': self.text}


def judgment(model, family, verdict, scores=None, valid=True):
    return Judgment(request_id=f'{model}-single', judge_model=model,
                    judge_family=family, role='content', mode=PAIRWISE,
                    order='single', verdict=verdict, scores=scores or {},
                    valid=valid)


def dispute(did='d1', critical=True):
    return {
        'dispute_id': did, 'topic': 'fact_support', 'critical': critical,
        'severity': 'major',
        'positions': [
            {'judge_id': 'j1', 'family': 'fam1', 'value': 4.0, 'reason': '有逐字来源'},
            {'judge_id': 'j2', 'family': 'fam2', 'value': 1.0, 'reason': '来源缺失'},
        ],
    }


def walk(value):
    if isinstance(value, dict):
        yield value
        for nested in value.values():
            yield from walk(nested)
    elif isinstance(value, (list, tuple)):
        for nested in value:
            yield from walk(nested)


class DisagreementTests(unittest.TestCase):
    def test_extract_concrete_dispute_without_forced_resolution(self):
        judges = [judgment('j1', 'fam1', 'score', {'fact_support': 4, 'risk_discipline': 3}),
                  judgment('j2', 'fam2', 'score', {'fact_support': 1, 'risk_discipline': 3})]
        dims = {'fact_support': RubricDimension('fact_support', 1.0, 'content', veto=True),
                'risk_discipline': RubricDimension('risk_discipline', 1.0, 'risk')}
        result = disagreement.extract(judges, artifact_id='a1', dimensions=dims)
        self.assertEqual(len(result['disputes']), 1)
        row = result['disputes'][0]
        self.assertEqual(row['topic'], 'fact_support')
        self.assertTrue(row['critical'])
        self.assertIsNone(row['resolution'])
        self.assertFalse(row['forced'])
        self.assertFalse(result['forced'])


class EvidenceResearchTests(unittest.TestCase):
    def test_only_verbatim_verified_facts_count(self):
        disputes = [
            {'dispute_id': 'd1', 'claims': [{'quote': '公告原文在此。', 'source_id': 's1'}]},
            {'dispute_id': 'd2', 'claims': [{'quote': '模型自称已核实', 'source_id': 's1'}]},
        ]
        sources = [SourceRecord('s1', '公告原文在此。', url='https://example.test/a')]
        result = evidence_research.research(disputes, sources=sources)
        self.assertEqual(len(result['verified_facts']), 1)
        self.assertEqual(result['verified_facts'][0]['dispute_id'], 'd1')
        self.assertTrue(any(item['reason'] == 'quote_not_found_verbatim'
                            for item in result['unverifiable']))
        self.assertFalse(result['api_key_used'])
        self.assertFalse(result['model_self_report_used_as_verification'])

    def test_online_fetch_only_when_client_injected(self):
        disputes = [{'dispute_id': 'd1', 'claims': [
            {'quote': '实时公告', 'url': 'https://example.test/live'}]}]
        offline = evidence_research.research(disputes, online=True)
        self.assertEqual(offline['verified_facts'], [])
        online = evidence_research.research(
            disputes, online=True,
            fetch_client=StubFetchClient(200, '实时公告全文'))
        self.assertEqual(len(online['verified_facts']), 1)


class CounterargumentTests(unittest.TestCase):
    def test_both_sides_required_and_failures_recorded(self):
        row = dispute()
        good = counterargument.build(row, model_client=StubModelClient(
            json.dumps({'pro': '支持高', 'con': '支持低'}, ensure_ascii=False)))
        self.assertTrue(good['balanced'])
        self.assertTrue(good['independently_generated'])
        partial = counterargument.build(row, model_client=StubModelClient(
            json.dumps({'pro': '只有正方'}, ensure_ascii=False)))
        self.assertFalse(partial['balanced'])
        self.assertTrue(partial['model_call_failures'])
        heuristic = counterargument.build(row)
        self.assertEqual(heuristic['source'], 'heuristic_derived_from_positions')
        self.assertTrue(heuristic['balanced'])
        self.assertFalse(heuristic['independently_generated'])


class IndependentReviewTests(unittest.TestCase):
    def test_first_round_must_be_fully_independent(self):
        row = dispute()
        client = StubModelClient(json.dumps(
            {'verdict': 'position_0', 'reason': '来源逐字匹配'}, ensure_ascii=False))
        reused = independent_review.review(
            row, judge_client=client, judge_id='m1', judge_family='fam1',
            prior_families=('fam1',), round_index=1)
        self.assertFalse(reused['independent'])
        self.assertFalse(reused['valid'])
        self.assertEqual(client.calls, [])
        fresh = independent_review.review(
            row, judge_client=client, judge_id='m2', judge_family='fam9',
            prior_families=('fam1', 'fam2'), round_index=1)
        self.assertTrue(fresh['independent'])
        self.assertTrue(fresh['valid'])
        self.assertEqual(fresh['verdict'], 'j1')
        self.assertEqual(fresh['round'], 1)


class FinalDecisionTests(unittest.TestCase):
    def test_max_rounds_two_and_verified_evidence_wins(self):
        config = load_config()
        row = dispute()
        research = {'verified_by_dispute': {'d1': [
            {'quote': '公告原文', 'dispute_id': 'd1'}]}, 'fetch_failures': []}
        reviews = [
            {'dispute_id': 'd1', 'round': 1, 'family': 'fam3',
             'valid': True, 'independent': True, 'verdict': 'j2'},
            {'dispute_id': 'd1', 'round': 3, 'family': 'fam4',
             'valid': True, 'independent': True, 'verdict': 'j1'},
        ]
        result = final_decision.finalize(
            [row], research=research,
            arguments={'d1': [{'balanced': True}]}, reviews=reviews, config=config)
        self.assertEqual(result['status'], 'resolved')
        self.assertEqual(result['rounds_used'], 1)
        self.assertEqual(result['max_rounds'], 2)
        self.assertTrue(result['round_violations'])
        self.assertEqual(result['outcomes'][0]['basis'], 'verified_facts')
        self.assertFalse(result['forced'])

    def test_majority_alone_does_not_resolve_without_evidence(self):
        row = dispute()
        reviews = [
            {'dispute_id': 'd1', 'round': 1, 'family': 'fam3', 'valid': True,
             'independent': True, 'verdict': 'j1'},
            {'dispute_id': 'd1', 'round': 2, 'family': 'fam4', 'valid': True,
             'independent': True, 'verdict': 'j1'},
        ]
        result = final_decision.finalize(
            [row], research={'verified_by_dispute': {}, 'verified_facts': []},
            arguments={'d1': [{'balanced': False}]}, reviews=reviews)
        self.assertEqual(result['status'], 'unresolved')
        self.assertFalse(result['forced'])
        self.assertLessEqual(result['confidence'], 0.4)

    def test_unresolved_critical_dispute_maps_to_abstain(self):
        row = dispute()
        result = final_decision.finalize([row], research={}, reviews=[])
        decision = decide(
            Artifact(artifact_id='a1', event_id='e1', content='正文', artifact_type='intelligence'),
            aggregated={'score': 95, 'consensus': {'strength': 0.9, 'judge_count': 3,
                                                   'critical_dimensions_ok': True},
                        'dimension_scores': {}, 'coverage': 1.0},
            pointwise={'business_qualified': True, 'vetoes': []},
            factuality={'status': 'verified', 'confirmed_issues': []},
            applicability={'status': 'APPLICABLE'},
            arbitration=result)
        self.assertEqual(decision.result.status, ABSTAIN)
        forced = decide(
            Artifact(artifact_id='a2', event_id='e1', content='正文', artifact_type='intelligence'),
            aggregated={'score': 95, 'consensus': {'strength': 0.9, 'judge_count': 3,
                                                   'critical_dimensions_ok': True},
                        'dimension_scores': {}, 'coverage': 1.0},
            pointwise={'business_qualified': True, 'vetoes': []},
            factuality={'status': 'verified', 'confirmed_issues': []},
            applicability={'status': 'APPLICABLE'},
            arbitration={'forced': True, 'status': 'failed'})
        self.assertEqual(forced.result.status, ABSTAIN)

    def test_force_decision_request_is_refused(self):
        config = dict(load_config())
        config['arbitration'] = dict(config['arbitration'])
        config['arbitration']['force_decision'] = True
        result = final_decision.finalize([dispute()], research={}, reviews=[], config=config)
        self.assertTrue(result['force_decision_requested'])
        self.assertFalse(result['forced'])
        self.assertEqual(result['status'], 'unresolved')


class AuthorizationGuardTests(unittest.TestCase):
    def test_no_approval_field_ever_true_in_any_output(self):
        outputs = [
            final_decision.finalize([dispute()], research={}, reviews=[]),
            disagreement.extract([], artifact_id='a1'),
            evidence_research.research([]),
            counterargument.build(dispute()),
            independent_review.review(dispute(), judge_client=None,
                                      judge_id='m1', judge_family='fam1'),
        ]
        approval_keys = {'approved', 'publication', 'published',
                         'production_config_modified', 'human_operators_involved'}
        found = 0
        for output in outputs:
            for row in walk(output):
                for key, value in row.items():
                    if key in approval_keys:
                        found += 1
                        self.assertIs(value, False, f'{key} must never be true')
                    if key == 'production_default':
                        self.assertEqual(value, 'V3')
                    if key == 'proxy_only':
                        self.assertIs(value, True)
        self.assertGreater(found, 0)


if __name__ == '__main__':
    unittest.main()
