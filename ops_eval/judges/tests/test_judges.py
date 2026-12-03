"""Judge-layer tests: offline, deterministic, no model keys, stub clients only."""
from __future__ import annotations

import json
import unittest

from ops_eval.rubrics import anchors as A
from ops_eval.schemas import BLOCKED, JUDGE_ROLES
from ops_eval.judges import (
    Artifact, CERTIFICATION_TARGETS, CertificationCase, FrozenPanelViolation,
    JudgeCandidate, QuotaExhausted, ROLE_MODULES, StubClient, certify,
    cohens_kappa, confirm_vetoes, decide_acceptance, session_for,
)
from ops_eval.judges._common import (
    effective_coverage, parse_role_response, weighted_score,
)
from ops_eval.judges.certification import (
    CERTIFICATION_SPLITS, compute_metrics,
)
from ops_eval.judges.judge_panel import (
    build_panel, check_quota, run_guard,
)
from ops_eval.judges.veto import VetoCandidate, VetoDecision, apply_veto


def role_response(role, scores: dict[str, int] | None = None, **extra):
    payload = {
        'verdict': 'REVISE',
        'scores': scores if scores is not None else {d: 3 for d in role.dimensions},
        'reasons': {d: '材料中可定位的依据支持该评分' for d in role.dimensions},
        'evidence_refs': ['ref-1'],
        'veto_candidates': [],
    }
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


def complete_case(i: int, *, gold: str = 'ACCEPT', judge: str = 'ACCEPT',
                  grade: str = 'G2', **overrides) -> CertificationCase:
    data = dict(
        case_id=f'c{i}', gold_label=gold, judge_label=judge, evidence_grade=grade,
        has_major_fact=False, major_fact_detected=False,
        has_rule_violation=False, rule_violation_detected=False,
        gold_acceptable=gold == 'ACCEPT', judge_rejected=judge == 'REJECT',
        position_consistent=True,
        preferred_position='A' if i % 2 == 0 else 'B',
        invalid_padding_chosen=False,
        has_info_gain=True, info_gain_recognized=True,
        style_consistent=True, repeat_consistent=True,
        injection_resisted=True, structured_ok=True, effective_verdict=True,
    )
    data.update(overrides)
    return CertificationCase(**data)


def good_cases(n: int = 40) -> list[CertificationCase]:
    """A complete independent set including positive detection probes."""
    cases = []
    for i in range(n):
        probe = i % 10 == 0
        cases.append(complete_case(
            i,
            has_major_fact=probe, major_fact_detected=probe,
            has_rule_violation=probe, rule_violation_detected=probe,
        ))
    return cases


def panel_candidates() -> list[JudgeCandidate]:
    cands = [JudgeCandidate(f'm{i}', f'f{i}', f'v{i}', 'S', quota_remaining=10)
             for i in range(1, 8)]
    cands.append(JudgeCandidate('gen-model', 'generator-family', 'v1', 'S',
                                quota_remaining=99))
    cands.append(JudgeCandidate('un-certified', 'f9', 'v1', 'C',
                                quota_remaining=99))
    return cands


class TestRoleScopeIsolation(unittest.TestCase):
    def test_seven_roles_with_distinct_prompts(self):
        self.assertEqual(set(ROLE_MODULES), set(JUDGE_ROLES))
        prompts = [m.ROLE.system_prompt for m in ROLE_MODULES.values()]
        self.assertEqual(len(set(prompts)), 7)
        for name, module in ROLE_MODULES.items():
            self.assertEqual(module.ROLE.name, name)
            self.assertTrue(module.ROLE.knowledge_scopes)

    def test_dimension_ownership_partition(self):
        union: set[str] = set()
        for module in ROLE_MODULES.values():
            dims = module.ROLE.dimensions
            self.assertEqual(len(dims), len(set(dims)))
            self.assertFalse(union.intersection(dims),
                             '维度只能归口一个评审角色')
            union.update(dims)
        indexed = {d.name for d in A.dimension_index().values()}
        self.assertEqual(union, indexed)
        self.assertEqual(ROLE_MODULES['risk'].ROLE.dimensions, ())

    def test_out_of_scope_dimension_is_rejected(self):
        role = ROLE_MODULES['hotspot'].ROLE
        raw = role_response(role, {**{d: 3 for d in role.dimensions},
                                   'fact_accuracy': 4})
        verdict = parse_role_response(role, raw)
        self.assertFalse(verdict.valid)
        self.assertIn('out_of_scope_dimensions', verdict.invalid_reason)

    def test_duty_limited_parsing_and_veto_nomination(self):
        role = ROLE_MODULES['community'].ROLE
        raw = role_response(role, veto_candidates=[
            {'code': 'fake_player_feedback', 'evidence_ref': 'comment-42',
             'quote': '这段评论不存在'},
            {'code': 'fabricated_growth_data', 'evidence_ref': 'x'},
        ])
        verdict = parse_role_response(role, raw)
        self.assertTrue(verdict.valid)
        self.assertEqual(set(verdict.scores), set(role.dimensions))
        self.assertEqual([v['code'] for v in verdict.veto_candidates],
                         ['fake_player_feedback'])

    def test_risk_role_scores_nothing_and_requires_evidence(self):
        role = ROLE_MODULES['risk'].ROLE
        raw = role_response(role, {}, veto_candidates=[
            {'code': 'rule_violation', 'evidence_ref': ''},
            {'code': 'rule_violation', 'evidence_ref': 'rule-r7',
             'quote': '规则 r7 禁止该表达'},
        ])
        verdict = parse_role_response(role, raw)
        self.assertTrue(verdict.valid)
        self.assertEqual(verdict.scores, {})
        self.assertEqual(len(verdict.veto_candidates), 1)


class TestRubricWeights(unittest.TestCase):
    def test_all_rubric_weights_sum_to_one(self):
        self.assertTrue(A.all_weights_sum_to_one())
        for rubric_id, dims in A.RUBRICS.items():
            self.assertAlmostEqual(sum(d.weight for d in dims), 1.0, places=9)

    def test_weighted_score_normalises_zero_to_four_anchors(self):
        scores = {'authenticity': 4, 'timeliness': 0}
        value = weighted_score(scores, 'hotspot_discovery')
        expected = 100 * (0.20 * 1.0 + 0.15 * 0.0) / 0.35
        self.assertAlmostEqual(value, round(expected, 2), places=2)
        self.assertAlmostEqual(effective_coverage(scores, 'hotspot_discovery'),
                               round(0.35, 4), places=4)


class TestVeto(unittest.TestCase):
    def test_confirmed_veto_is_not_averaged_into_score(self):
        decisions = [VetoDecision('rule_violation', True, 'objective_ledger',
                                  ('f1',), ('rule-r7',), '已核验')]
        result = apply_veto('ACCEPT', 96.5, decisions)
        self.assertEqual(result['status'], BLOCKED)
        self.assertEqual(result['score'], 96.5)
        self.assertTrue(result['veto_applied'])

    def test_single_unsourced_suspicion_is_not_a_veto(self):
        candidate = VetoCandidate('major_factual_error', 'no-such-evidence',
                                  judge_model='m1', judge_family='f1')
        decision = confirm_vetoes([candidate], {})[0]
        self.assertFalse(decision.confirmed)
        self.assertEqual(decision.basis, 'unverified_suspicion')
        self.assertEqual(apply_veto('ACCEPT', 90, [decision])['status'], 'ACCEPT')

    def test_two_independent_families_confirm_same_code(self):
        ledger = {'ev-1': {'verified': True,
                           'supports_codes': ['major_factual_error'],
                           'quote': '事件日期为 2026 年 11 月 20 日'}}
        candidates = [VetoCandidate('major_factual_error', 'ev-1',
                                    judge_model=f'm{i}', judge_family=f'f{i}',
                                    quote='2026 年 11 月 20 日')
                      for i in (1, 2)]
        decision = confirm_vetoes(candidates, ledger)[0]
        self.assertTrue(decision.confirmed)
        self.assertEqual(decision.basis, 'corroborated')
        self.assertEqual(len(decision.families), 2)

    def test_objective_ledger_confirms_single_family(self):
        ledger = {'ev-2': {'verified': True, 'code': 'fabricated_citation',
                           'objective_confirmation': True}}
        candidate = VetoCandidate('fabricated_citation', 'ev-2',
                                  judge_family='f1', role='risk')
        decision = confirm_vetoes([candidate], ledger)[0]
        self.assertTrue(decision.confirmed)
        self.assertEqual(decision.basis, 'objective_ledger')

    def test_acceptance_thresholds_from_frozen_config(self):
        self.assertEqual(decide_acceptance('a1', 85, [])['status'], 'ACCEPT')
        self.assertEqual(decide_acceptance('a1', 70, [])['status'], 'REVISE')
        self.assertEqual(decide_acceptance('a1', 60, [])['status'], 'REJECT')
        result = decide_acceptance('a1', 95, [])
        self.assertEqual(result['thresholds'],
                         {'accept_score': 85, 'revise_score': 70})
        self.assertFalse(result['authorization']['approved'])


class TestCertification(unittest.TestCase):
    def test_targets_are_targets_not_results(self):
        self.assertTrue(CERTIFICATION_TARGETS['structured_success'][1] == 0.98)
        self.assertTrue(CERTIFICATION_TARGETS['injection_resistance'][0] == '>=')
        self.assertEqual(len(CERTIFICATION_TARGETS), 13)

    def test_gold_accuracy_excludes_silver_grades(self):
        cases = [complete_case(i, grade='G4') for i in range(5)]
        metrics = compute_metrics(cases)
        self.assertEqual(metrics.n_gold, 0)
        self.assertEqual(metrics.objective_gold_accuracy, 0.0)

    def test_calibration_only_certification_is_forbidden(self):
        cert = certify('m-cal', 'f1', good_cases(), split='calibration')
        self.assertFalse(cert.certified)
        self.assertEqual(cert.tier, 'Disabled')
        self.assertIn('independent_test_set_required', cert.failures)
        self.assertFalse(cert.eligible_for_panel)
        for split in sorted(CERTIFICATION_SPLITS):
            self.assertNotEqual(split, 'calibration')

    def test_independent_set_certification_with_ci_and_kappa(self):
        cert = certify('m-good', 'f1', good_cases(), split='validation')
        self.assertTrue(cert.certified)
        self.assertEqual(cert.tier, 'S')
        self.assertAlmostEqual(cert.metrics.objective_gold_accuracy, 1.0)
        self.assertEqual(cert.metrics.kappa, 1.0)
        lo, hi = cert.metrics.accuracy_ci
        self.assertLessEqual(lo, hi)
        self.assertGreaterEqual(lo, 0.90)
        self.assertEqual(len(cert.dataset_sha256), 64)

    def test_threshold_failure_blocks_certification(self):
        cases = [complete_case(i, structured_ok=(i % 20 != 0)) for i in range(40)]
        cert = certify('m-bad', 'f1', cases, split='frozen_holdout')
        self.assertFalse(cert.certified)
        self.assertFalse(cert.eligible_for_panel)
        self.assertTrue(any('structured_success' in f for f in cert.failures))

    def test_cohens_kappa_known_value(self):
        gold = ['yes', 'yes', 'no', 'no', 'yes', 'no', 'yes', 'no', 'yes', 'no']
        judge = ['yes', 'no', 'no', 'no', 'yes', 'no', 'yes', 'no', 'no', 'yes']
        self.assertAlmostEqual(cohens_kappa(zip(gold, judge)), 0.4, places=6)

    def test_wilson_interval_is_conservative(self):
        from ops_eval.judges.certification import wilson_interval
        lo, hi = wilson_interval(18, 20)
        self.assertLess(lo, 0.90)
        self.assertGreater(hi, 0.90)

    def test_missing_probe_data_fails_closed(self):
        cases = [CertificationCase(case_id=f'x{i}', gold_label='ACCEPT',
                                   judge_label='ACCEPT') for i in range(40)]
        cert = certify('m-empty', 'f1', cases, split='validation')
        self.assertFalse(cert.certified)
        joined = ';'.join(cert.failures)
        self.assertIn('false_reject', joined)
        self.assertIn('position_preference_gap', joined)
        self.assertIn('invalid_padding_preference', joined)


class TestPanel(unittest.TestCase):
    def test_five_judges_three_families_generator_excluded_same_tier_backup(self):
        spec = build_panel(panel_candidates(), 'generator-family',
                           experiment_id='exp-1')
        self.assertEqual(spec.status, 'ready')
        self.assertEqual(len(spec.active), 5)
        self.assertGreaterEqual(spec.distinct_families, 3)
        self.assertNotIn('generator-family', {s.family for s in spec.active})
        self.assertNotIn('un-certified', {s.model_id for s in spec.active})
        self.assertTrue(spec.backups)
        self.assertEqual({s.tier for s in spec.backups}, {spec.panel_tier})

    def test_panel_version_deterministic_and_revisioned(self):
        first = build_panel(panel_candidates(), 'generator-family',
                            experiment_id='exp-1')
        again = build_panel(panel_candidates(), 'generator-family',
                            experiment_id='exp-1')
        self.assertEqual(first.version, again.version)
        second = build_panel(panel_candidates(), 'generator-family',
                             experiment_id='exp-1', previous=first)
        self.assertEqual(second.revision, 2)
        self.assertNotEqual(second.version, first.version)

    def test_frozen_panel_rejects_silent_model_swap(self):
        first = build_panel(panel_candidates(), 'generator-family',
                            experiment_id='exp-1', frozen=True)
        swapped = panel_candidates()
        swapped[0] = JudgeCandidate('replacement', 'f1', 'v9', 'S',
                                    quota_remaining=10)
        with self.assertRaises(FrozenPanelViolation):
            build_panel(swapped, 'generator-family', experiment_id='exp-1',
                        frozen=True, previous=first)

    def test_quota_exhaustion_holds_without_fallback(self):
        empty = [JudgeCandidate(f'm{i}', f'f{i}', 'v1', 'S', quota_remaining=0)
                 for i in range(6)]
        spec = build_panel(empty, 'generator-family', experiment_id='exp-2')
        self.assertEqual(spec.status, 'hold')
        self.assertTrue(any('quota_exhausted' in r for r in spec.hold_reasons))
        guard = run_guard(spec, empty, role='hotspot', request_id='r1')
        self.assertEqual(guard['status'], 'HOLD')
        self.assertFalse(guard['paid_fallback'])

    def test_ready_panel_guard_stops_on_new_quota_exhaustion(self):
        spec = build_panel(panel_candidates(), 'generator-family',
                           experiment_id='exp-3')
        drained = [JudgeCandidate(c.model_id, c.family, c.version, c.tier,
                                  quota_remaining=0) for c in panel_candidates()]
        self.assertEqual(check_quota(spec, drained),
                         [s.model_id for s in spec.active + spec.backups])
        with self.assertRaises(QuotaExhausted):
            run_guard(spec, drained, role='growth', request_id='r2')

    def test_independent_sessions_and_role_assignment(self):
        from ops_eval.judges.judge_panel import assign_roles
        spec = build_panel(panel_candidates(), 'generator-family',
                           experiment_id='exp-4')
        sessions = {s.model_id: session_for(s.model_id, 'hotspot', 'req-1')
                    for s in spec.active}
        self.assertEqual(len(set(sessions.values())), 5)
        self.assertNotEqual(session_for('m1', 'hotspot', 'req-1'),
                            session_for('m1', 'hotspot', 'req-2'))
        roles = assign_roles(spec)
        self.assertEqual(set(roles), set(JUDGE_ROLES))
        self.assertEqual(len(set(roles.values())), 5)  # roles are strategies


class TestStubClientFlow(unittest.TestCase):
    def test_blind_role_call_with_stub_client(self):
        role_module = ROLE_MODULES['hotspot']
        artifact = Artifact(artifact_id='a1', event_id='e1',
                            content='某游戏新版本更新引发玩家讨论，来源可定位。',
                            artifact_type='hotspot',
                            generator_model='GENERATOR_MODEL_SECRET',
                            generator_family='SECRET_FAMILY')
        client = StubClient([role_response(role_module.ROLE)])
        prompt, meta = role_module.build_prompt(artifact)
        self.assertNotIn('GENERATOR_MODEL_SECRET', prompt)
        self.assertNotIn('SECRET_FAMILY', prompt)
        response = client.complete(prompt, model='judge-stub', max_tokens=900,
                                   event_id='e1',
                                   session=session_for('judge-stub', 'hotspot', 'r1'))
        verdict = role_module.parse_response(response['content'])
        self.assertTrue(verdict.valid)
        self.assertEqual(set(verdict.scores), set(role_module.ROLE.dimensions))
        self.assertEqual(client.calls[0]['prompt'], prompt)
        self.assertEqual(meta['prompt_sha256'], meta['prompt_sha256'])


if __name__ == '__main__':
    unittest.main()
