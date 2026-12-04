"""V4.23 受控实验与晋升测试（离线、fake runner、不联网）。"""
from __future__ import annotations

import json
import tempfile
import unittest

from research.adaptive_experiment import (
    GUARDRAILS,
    ExperimentConfig,
    ExperimentError,
    MetricSpec,
    Sample,
    build_plan,
    render_report,
    run_experiment,
    split_samples,
    wilson_bounds,
    wilson_lower,
    write_evaluation,
)


def proposal(**overrides):
    base = {
        'proposal_id': 'TAP-ADAPT-001',
        'kind': 'stage_context',
        'target': 'stage:long_term',
        'change': {'type': 'context_priority', 'stage': 'long_term',
                   'unit_ids': ['TAP-LONG-001']},
        'expected_metric': 'stage_match_rate',
        'guardrails': ['requires_human_approval', 'never_auto_apply'],
    }
    base.update(overrides)
    return base


def make_samples(n: int = 12, *, stage: str = 'long_term'):
    return tuple(
        Sample(f'S{i:02d}', {'title': f'线索 {i}', 'brief': '测试线索'},
               {'stage': stage})
        for i in range(1, n + 1))


class FakeRunner:
    def __init__(self, fn):
        self.fn = fn

    def run(self, arm, sample):
        return self.fn(arm, sample)


def score_runner(*, control=0.0, treatment=1.0,
                 control_risk=0.0, treatment_risk=0.0,
                 control_constraints=1.0, treatment_constraints=1.0,
                 control_valid=1.0, treatment_valid=1.0,
                 error_ids=()):
    error_ids = frozenset(error_ids)

    def run(arm, sample):
        if sample.sample_id in error_ids:
            raise RuntimeError('fake runner failure')
        is_control = arm.name == 'control'
        return {
            'stage_match_rate': control if is_control else treatment,
            'valid_json_rate': control_valid if is_control else treatment_valid,
            'risk_hits': control_risk if is_control else treatment_risk,
            'constraints_rate': (control_constraints if is_control
                                 else treatment_constraints),
        }

    return FakeRunner(run)


class SplitTests(unittest.TestCase):
    def test_split_is_deterministic_and_order_independent(self) -> None:
        samples = make_samples(12)
        first_tuning, first_holdout = split_samples(samples, seed=7)
        second_tuning, second_holdout = split_samples(
            tuple(reversed(samples)), seed=7)
        self.assertEqual([row.sample_id for row in first_tuning],
                         [row.sample_id for row in second_tuning])
        self.assertEqual([row.sample_id for row in first_holdout],
                         [row.sample_id for row in second_holdout])

    def test_split_is_disjoint_and_complete(self) -> None:
        samples = make_samples(12)
        tuning, holdout = split_samples(samples, seed=7)
        tuning_ids = {row.sample_id for row in tuning}
        holdout_ids = {row.sample_id for row in holdout}
        self.assertFalse(tuning_ids & holdout_ids)
        self.assertEqual(tuning_ids | holdout_ids,
                         {row.sample_id for row in samples})
        self.assertEqual(len(tuning), 6)
        self.assertEqual(len(holdout), 6)

    def test_different_seeds_change_assignment(self) -> None:
        samples = make_samples(12)
        tuning_a, _ = split_samples(samples, seed=1)
        tuning_b, _ = split_samples(samples, seed=2)
        self.assertNotEqual([row.sample_id for row in tuning_a],
                            [row.sample_id for row in tuning_b])

    def test_split_rejects_empty_samples(self) -> None:
        with self.assertRaises(ExperimentError):
            split_samples((), seed=7)

    def test_split_rejects_too_few_samples(self) -> None:
        with self.assertRaises(ExperimentError):
            split_samples(make_samples(5), seed=7)

    def test_split_stratifies_by_reference_stage(self) -> None:
        samples = tuple(
            Sample(f'S{i:02d}', {'title': 'x'},
                   {'stage': 'long_term' if i % 2 else 'testing'})
            for i in range(12))
        tuning, holdout = split_samples(samples, seed=7)
        for group in (tuning, holdout):
            stages = {row.stratum for row in group}
            self.assertEqual(stages, {'long_term', 'testing'})


class PlanTests(unittest.TestCase):
    def test_plan_has_generic_control_and_treatment_arms(self) -> None:
        plan = build_plan(proposal(), make_samples(12))
        self.assertEqual(plan.control.name, 'control')
        self.assertEqual(plan.control.role, 'control')
        self.assertEqual(plan.treatment.name, 'treatment')
        self.assertEqual(plan.treatment.policy['proposal_id'], 'TAP-ADAPT-001')
        self.assertEqual(plan.treatment.policy['change'],
                         proposal()['change'])

    def test_plan_records_metrics_budget_and_stop_conditions(self) -> None:
        plan = build_plan(proposal(), make_samples(12))
        self.assertEqual(plan.primary.name, 'stage_match_rate')
        self.assertEqual(plan.primary.kind, 'rate')
        self.assertEqual(plan.primary.direction, 'higher')
        self.assertEqual(plan.max_calls, 24)
        self.assertEqual(plan.risk_metric, 'risk_hits')
        self.assertEqual(plan.constraints_metric, 'constraints_rate')
        self.assertEqual(plan.guardrails, GUARDRAILS)
        for key in ('tuning', 'holdout', 'budget', 'data', 'promotion'):
            self.assertIn(key, plan.stop_conditions)

    def test_plan_accepts_prebuilt_proposal_dataclass(self) -> None:
        from research.adaptive_learning import Proposal

        item = Proposal(
            proposal_id='TAP-ADAPT-099', kind='json_contract',
            target='output:json', rationale='测试',
            change={'type': 'prompt_append', 'text': '只输出 JSON'},
            evidence=({'sample': 'S1', 'arm': 'A'},),
            expected_metric='valid_json_rate')
        plan = build_plan(item, make_samples(12))
        self.assertEqual(plan.proposal_id, 'TAP-ADAPT-099')
        self.assertEqual(plan.primary.name, 'valid_json_rate')

    def test_plan_rejects_bad_proposal_id(self) -> None:
        with self.assertRaises(ExperimentError):
            build_plan(proposal(proposal_id='ADAPT-001'), make_samples(12))

    def test_plan_rejects_empty_change(self) -> None:
        with self.assertRaises(ExperimentError):
            build_plan(proposal(change={}), make_samples(12))

    def test_plan_rejects_missing_expected_metric(self) -> None:
        payload = proposal()
        payload.pop('expected_metric')
        with self.assertRaises(ExperimentError):
            build_plan(payload, make_samples(12))

    def test_plan_rejects_duplicate_sample_ids(self) -> None:
        samples = list(make_samples(12))
        samples.append(samples[0])
        with self.assertRaises(ExperimentError):
            build_plan(proposal(), samples)

    def test_plan_rejects_empty_samples(self) -> None:
        with self.assertRaises(ExperimentError):
            build_plan(proposal(), ())

    def test_sample_requires_reference(self) -> None:
        with self.assertRaises(ExperimentError):
            Sample('S1', {'title': 'x'}, {})

    def test_plan_does_not_mutate_inputs(self) -> None:
        payload = proposal()
        samples = make_samples(12)
        before_payload = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        before_samples = [(row.sample_id, dict(row.features), dict(row.reference))
                          for row in samples]
        plan = build_plan(payload, samples)
        run_experiment(plan, score_runner())
        self.assertEqual(json.dumps(payload, sort_keys=True, ensure_ascii=False),
                         before_payload)
        self.assertEqual(
            [(row.sample_id, dict(row.features), dict(row.reference))
             for row in samples], before_samples)


class PromoteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plan = build_plan(proposal(), make_samples(12))

    def test_uplift_promotes_after_holdout(self) -> None:
        result = run_experiment(self.plan, score_runner())
        self.assertEqual(result.decision, 'promote')
        self.assertEqual(result.stage_reached, 'holdout')
        self.assertEqual(result.reasons[0]['code'], 'holdout_passed')
        self.assertTrue(result.metrics['tuning']['primary']['passed'])
        self.assertTrue(result.metrics['holdout']['primary']['passed'])
        self.assertEqual(result.evidence['calls'], 24)

    def test_promote_result_has_rollback_and_compliance(self) -> None:
        result = run_experiment(self.plan, score_runner())
        rollback = result.rollback_plan
        self.assertEqual(rollback['action'], 'restore_control')
        self.assertEqual(rollback['target'], 'control')
        self.assertTrue(rollback['required'])
        self.assertFalse(rollback['applied'])
        self.assertEqual(rollback['control_policy'],
                         dict(self.plan.control.policy))
        self.assertFalse(result.compliance['auto_apply'])
        self.assertFalse(result.compliance['production_config_modified'])
        self.assertTrue(result.compliance['requires_human_approval'])

    def test_risk_policy_proposal_uses_lower_direction(self) -> None:
        plan = build_plan(proposal(expected_metric='risk_hits'),
                          make_samples(12))
        self.assertEqual(plan.primary.direction, 'lower')
        result = run_experiment(
            plan, score_runner(control_risk=2.0, treatment_risk=0.0))
        self.assertEqual(result.decision, 'promote')
        self.assertGreater(result.metrics['holdout']['primary']['gain'], 0)

    def test_repeat_run_is_identical(self) -> None:
        runner = score_runner()
        first = run_experiment(self.plan, runner)
        second = run_experiment(self.plan, runner)
        self.assertEqual(first.as_dict(), second.as_dict())


class RejectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plan = build_plan(proposal(), make_samples(12))

    def test_equal_arms_reject_at_tuning(self) -> None:
        result = run_experiment(
            self.plan, score_runner(control=0.0, treatment=0.0))
        self.assertEqual(result.decision, 'reject')
        self.assertEqual(result.stage_reached, 'tuning')
        self.assertIn('tuning_no_gain',
                      [reason['code'] for reason in result.reasons])
        self.assertIsNone(result.metrics['holdout'])
        self.assertEqual(result.evidence['calls'], 12)

    def test_regression_rejects_at_tuning(self) -> None:
        result = run_experiment(
            self.plan, score_runner(control=1.0, treatment=0.0))
        self.assertEqual(result.decision, 'reject')
        self.assertEqual(result.stage_reached, 'tuning')
        self.assertIn('tuning_no_gain',
                      [reason['code'] for reason in result.reasons])

    def test_holdout_failure_rejects_after_tuning_passes(self) -> None:
        tuning_ids = set(self.plan.tuning_ids)

        def run(arm, sample):
            value = 0.0
            if arm.name == 'treatment' and sample.sample_id in tuning_ids:
                value = 1.0
            return {'stage_match_rate': value, 'valid_json_rate': 1.0,
                    'risk_hits': 0.0, 'constraints_rate': 1.0}

        result = run_experiment(self.plan, FakeRunner(run))
        self.assertEqual(result.decision, 'reject')
        self.assertEqual(result.stage_reached, 'holdout')
        self.assertIn('holdout_no_gain',
                      [reason['code'] for reason in result.reasons])
        self.assertTrue(result.metrics['tuning']['primary']['passed'])
        self.assertFalse(result.metrics['holdout']['primary']['passed'])
        self.assertEqual(result.evidence['calls'], 24)

    def test_risk_hit_rejects(self) -> None:
        result = run_experiment(
            self.plan, score_runner(treatment_risk=1.0))
        self.assertEqual(result.decision, 'reject')
        self.assertIn('risk_gate',
                      [reason['code'] for reason in result.reasons])
        self.assertEqual(result.stage_reached, 'tuning')

    def test_risk_regression_rejects_under_absolute_cap(self) -> None:
        plan = build_plan(
            proposal(), make_samples(12),
            config=ExperimentConfig(risk_max=1.0))
        result = run_experiment(
            plan, score_runner(control_risk=0.0, treatment_risk=1.0))
        self.assertEqual(result.decision, 'reject')
        self.assertIn('risk_gate',
                      [reason['code'] for reason in result.reasons])
        self.assertTrue(result.metrics['tuning']['risk']['regression'])

    def test_missing_risk_metric_rejects(self) -> None:
        def run(arm, sample):
            return {'stage_match_rate': 0.0 if arm.name == 'control' else 1.0,
                    'valid_json_rate': 1.0, 'constraints_rate': 1.0}

        result = run_experiment(self.plan, FakeRunner(run))
        self.assertEqual(result.decision, 'reject')
        self.assertIn('risk_gate',
                      [reason['code'] for reason in result.reasons])

    def test_constraints_missing_rejects(self) -> None:
        result = run_experiment(
            self.plan, score_runner(treatment_constraints=0.0))
        self.assertEqual(result.decision, 'reject')
        self.assertIn('constraints_gate',
                      [reason['code'] for reason in result.reasons])

    def test_constraints_metric_missing_rejects(self) -> None:
        def run(arm, sample):
            return {'stage_match_rate': 0.0 if arm.name == 'control' else 1.0,
                    'valid_json_rate': 1.0, 'risk_hits': 0.0}

        result = run_experiment(self.plan, FakeRunner(run))
        self.assertEqual(result.decision, 'reject')
        self.assertIn('constraints_gate',
                      [reason['code'] for reason in result.reasons])

    def test_budget_exhausted_rejects(self) -> None:
        plan = build_plan(proposal(), make_samples(12),
                          config=ExperimentConfig(max_calls=3))
        result = run_experiment(plan, score_runner())
        self.assertEqual(result.decision, 'reject')
        self.assertEqual(result.reasons[0]['code'], 'budget_exhausted')
        self.assertEqual(result.evidence['calls'], 3)
        self.assertTrue(result.evidence['budget_exhausted'])
        self.assertIsNone(result.metrics['holdout'])

    def test_budget_exhausted_in_holdout_rejects(self) -> None:
        # 12 条样本切 6/6：调参集正好 12 次调用，留出集只够再发起 1 次。
        plan = build_plan(proposal(), make_samples(12),
                          config=ExperimentConfig(max_calls=13))
        result = run_experiment(plan, score_runner())
        self.assertEqual(result.decision, 'reject')
        self.assertEqual(result.stage_reached, 'holdout')
        self.assertEqual(result.reasons[0]['code'], 'budget_exhausted')
        self.assertEqual(result.evidence['calls'], 13)
        self.assertTrue(result.metrics['tuning']['primary']['passed'])
        self.assertIsNone(result.metrics['holdout']['primary'])

    def test_runner_error_rejects(self) -> None:
        first_tuning = self.plan.tuning_ids[0]
        result = run_experiment(
            self.plan, score_runner(error_ids={first_tuning}))
        self.assertEqual(result.decision, 'reject')
        self.assertIn('incomplete_data',
                      [reason['code'] for reason in result.reasons])
        self.assertTrue(result.evidence['errors'])

    def test_bad_metric_value_rejects(self) -> None:
        def run(arm, sample):
            return {'stage_match_rate': 'high', 'valid_json_rate': 1.0,
                    'risk_hits': 0.0, 'constraints_rate': 1.0}

        result = run_experiment(self.plan, FakeRunner(run))
        self.assertEqual(result.decision, 'reject')
        self.assertIn('incomplete_data',
                      [reason['code'] for reason in result.reasons])

    def test_non_binary_rate_rejects(self) -> None:
        result = run_experiment(
            self.plan, score_runner(control=0.5, treatment=0.8))
        self.assertEqual(result.decision, 'reject')
        self.assertIn('incomplete_data',
                      [reason['code'] for reason in result.reasons])

    def test_missing_primary_metric_rejects(self) -> None:
        def run(arm, sample):
            return {'valid_json_rate': 1.0, 'risk_hits': 0.0,
                    'constraints_rate': 1.0}

        result = run_experiment(self.plan, FakeRunner(run))
        self.assertEqual(result.decision, 'reject')
        self.assertIn('incomplete_data',
                      [reason['code'] for reason in result.reasons])

    def test_secondary_regression_rejects_at_holdout(self) -> None:
        plan = build_plan(
            proposal(), make_samples(12),
            config=ExperimentConfig(
                secondary_metrics=(MetricSpec('valid_json_rate'),)))
        result = run_experiment(
            plan, score_runner(treatment_valid=0.0))
        self.assertEqual(result.decision, 'reject')
        self.assertEqual(result.stage_reached, 'holdout')
        self.assertIn('performance_regression',
                      [reason['code'] for reason in result.reasons])

    def test_secondary_missing_rejects(self) -> None:
        plan = build_plan(
            proposal(), make_samples(12),
            config=ExperimentConfig(
                secondary_metrics=(MetricSpec('valid_json_rate'),)))

        def run(arm, sample):
            return {'stage_match_rate': 0.0 if arm.name == 'control' else 1.0,
                    'risk_hits': 0.0, 'constraints_rate': 1.0}

        result = run_experiment(plan, FakeRunner(run))
        self.assertEqual(result.decision, 'reject')
        self.assertIn('incomplete_data',
                      [reason['code'] for reason in result.reasons])

    def test_reject_rollback_is_not_required(self) -> None:
        result = run_experiment(
            self.plan, score_runner(control=0.0, treatment=0.0))
        self.assertFalse(result.rollback_plan['required'])
        self.assertFalse(result.rollback_plan['applied'])
        self.assertEqual(result.rollback_plan['target'], 'control')

    def test_decision_reason_is_never_empty(self) -> None:
        promote = run_experiment(self.plan, score_runner())
        reject = run_experiment(
            self.plan, score_runner(control=0.0, treatment=0.0))
        self.assertTrue(promote.decision_reason)
        self.assertTrue(reject.decision_reason)


class AuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plan = build_plan(proposal(), make_samples(12))
        self.result = run_experiment(self.plan, score_runner())

    def test_as_dict_contains_decision_metrics_evidence_rollback(self) -> None:
        payload = self.result.as_dict()
        for key in ('decision', 'metrics', 'evidence', 'rollback_plan',
                    'compliance', 'plan'):
            self.assertIn(key, payload)
        self.assertEqual(payload['schema'],
                         'research-adaptive-experiment-v0.1')
        self.assertEqual(len(payload['evidence']['samples']), 12)
        for row in payload['evidence']['samples']:
            self.assertIn('control', row)
            self.assertIn('treatment', row)
            self.assertIn('split', row)

    def test_as_dict_is_json_serializable(self) -> None:
        payload = self.result.as_dict()
        text = json.dumps(payload, ensure_ascii=False)
        loaded = json.loads(text)
        self.assertEqual(loaded['decision'], 'promote')
        self.assertEqual(loaded['plan']['seed'], 20261204)
        self.assertEqual(len(loaded['evidence']['samples']), 12)

    def test_write_evaluation_writes_json_and_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            json_path, markdown_path = write_evaluation(
                self.result, tmp, stem='run',
                run={'generated_at': '2026-12-04T00:00:00+08:00'})
            self.assertTrue(json_path.is_file())
            self.assertTrue(markdown_path.is_file())
            payload = json.loads(json_path.read_text(encoding='utf-8'))
            self.assertEqual(payload['decision'], 'promote')
            self.assertEqual(payload['run']['generated_at'],
                             '2026-12-04T00:00:00+08:00')
            text = markdown_path.read_text(encoding='utf-8')
            self.assertIn('# V4.23', text)
            self.assertIn('回滚计划', text)
            self.assertIn('不自动应用', text)

    def test_render_report_states_offline_boundary(self) -> None:
        text = render_report(self.result)
        self.assertIn('TAP-ADAPT-001', text)
        self.assertIn('fake runner', text)
        self.assertIn('不自动应用', text)
        self.assertIn('生产默认值', text)

    def test_wilson_bounds_are_deterministic(self) -> None:
        lower, upper = wilson_bounds(10, 10)
        self.assertAlmostEqual(lower, 0.72246, places=5)
        self.assertAlmostEqual(upper, 1.0, places=5)
        self.assertEqual(wilson_lower(0, 10), 0.0)
        lower_5, upper_5 = wilson_bounds(5, 10)
        self.assertLess(lower_5, 0.5)
        self.assertGreater(upper_5, 0.5)
        self.assertEqual((lower, upper), wilson_bounds(10, 10))


if __name__ == '__main__':
    unittest.main()
