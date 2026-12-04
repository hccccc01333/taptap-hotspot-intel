"""Offline tests for ``ops_eval/referee.py`` (aggregation / arbitration / calibration).

既有 ``ops_eval/arbitration/`` 包保持不动；本模块命名为 ``referee``，避免被同名包遮蔽。
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from ops_eval import referee as arb

JudgeVerdict = arb.JudgeVerdict
CalibrationSample = arb.CalibrationSample
ArbitrationError = arb.ArbitrationError

CRITICAL = 'fact_accuracy'


def verdict(judge_id, dimension, *, score=None, passed=None, confidence=1.0,
            reason=''):
    return JudgeVerdict(judge_id, dimension, score=score, passed=passed,
                        confidence=confidence, reason=reason)


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class AggregationTests(unittest.TestCase):
    def test_single_verdict_aggregates_directly(self):
        result = arb.aggregate([verdict('j1', 'clarity', score=0.8)])
        dimension = result['dimensions']['clarity']
        self.assertTrue(dimension['covered'])
        self.assertEqual(dimension['score'], 0.8)
        self.assertEqual(dimension['judges'], 1)
        self.assertIsNone(dimension['spread'])          # one judge: no spread
        self.assertFalse(dimension['disagreement'])
        self.assertEqual(result['overall_score'], 0.8)
        self.assertEqual(result['coverage'], 1.0)
        self.assertEqual(result['judges'], ['j1'])

    def test_judge_weights_change_weighted_mean(self):
        result = arb.aggregate(
            [verdict('j1', 'clarity', score=0.2),
             verdict('j2', 'clarity', score=0.8)],
            judge_weights={'j2': 3.0},
        )
        # (0.2*1 + 0.8*3) / 4
        self.assertEqual(result['dimensions']['clarity']['score'], 0.65)
        self.assertEqual(result['dimensions']['clarity']['pass_rate'], 0.5)

    def test_confidence_scales_effective_weight(self):
        result = arb.aggregate(
            [verdict('j1', 'clarity', score=0.0, confidence=1.0),
             verdict('j2', 'clarity', score=1.0, confidence=0.0)],
        )
        dimension = result['dimensions']['clarity']
        self.assertEqual(dimension['score'], 0.0)       # j2 contributes nothing
        self.assertEqual(dimension['contributors'], ['j1'])
        self.assertEqual(dimension['confidence'], 1.0)  # contributors only
        self.assertEqual(dimension['judges'], 2)

    def test_dimension_only_zero_confidence_is_uncovered(self):
        result = arb.aggregate(
            [verdict('j1', 'clarity', score=1.0, confidence=0.0)])
        dimension = result['dimensions']['clarity']
        self.assertFalse(dimension['covered'])
        self.assertIsNone(dimension['score'])
        self.assertIsNone(result['overall_score'])
        self.assertEqual(result['coverage'], 0.0)
        self.assertEqual(result['missing_dimensions'], ['clarity'])

    def test_dimension_weights_change_overall_score(self):
        result = arb.aggregate(
            [verdict('j1', 'a', score=0.2), verdict('j1', 'b', score=0.8)],
            dimension_weights={'a': 3.0, 'b': 1.0},
        )
        # (3*0.2 + 1*0.8) / 4
        self.assertEqual(result['overall_score'], 0.35)
        self.assertEqual(result['pass_rate'], 0.25)
        self.assertEqual(result['coverage'], 1.0)

    def test_configured_dimension_without_verdict_is_missing_not_zero(self):
        result = arb.aggregate(
            [verdict('j1', 'a', score=0.8)],
            dimension_weights={'a': 1.0, 'b': 3.0},
        )
        # b is not scored and must NOT be filled with 0 (score stays 0.8),
        # it only lowers coverage: 1 / (1+3).
        self.assertEqual(result['overall_score'], 0.8)
        self.assertEqual(result['coverage'], 0.25)
        self.assertEqual(result['missing_dimensions'], ['b'])
        self.assertIsNone(result['dimensions']['b']['score'])

    def test_mapping_verdicts_equal_dataclass_verdicts(self):
        rows = [verdict('j1', 'a', score=0.6), verdict('j2', 'a', score=0.8)]
        as_mappings = [
            {'judge_id': 'j1', 'dimension': 'a', 'score': 0.6},
            {'judge_id': 'j2', 'dimension': 'a', 'score': 0.8},
        ]
        self.assertEqual(arb.aggregate(rows), arb.aggregate(as_mappings))

    def test_pass_rate_uses_declared_threshold(self):
        rows = [verdict('j1', 'a', score=0.55), verdict('j2', 'a', score=0.45)]
        self.assertEqual(
            arb.aggregate(rows)['dimensions']['a']['pass_rate'], 0.5)
        self.assertEqual(
            arb.aggregate(rows, pass_threshold=0.6)['dimensions']['a']['pass_rate'],
            0.0)

    def test_empty_aggregate_has_no_score(self):
        result = arb.aggregate([])
        self.assertEqual(result['judgments'], 0)
        self.assertIsNone(result['overall_score'])
        self.assertIsNone(result['pass_rate'])
        self.assertEqual(result['coverage'], 0.0)
        self.assertEqual(result['dimensions'], {})
        self.assertEqual(result['judges'], [])
        self.assertFalse(result['disagreement'])

    def test_duplicate_judge_dimension_raises(self):
        with self.assertRaises(ArbitrationError):
            arb.aggregate([verdict('j1', 'a', score=0.5),
                           verdict('j1', 'a', score=0.7)])

    def test_unknown_mapping_field_raises(self):
        with self.assertRaises(ArbitrationError):
            arb.aggregate([{'judge_id': 'j1', 'dimension': 'a',
                            'score': 0.5, 'surprise': 1}])

    def test_score_out_of_range_raises(self):
        for bad in (1.5, -0.1):
            with self.subTest(score=bad):
                with self.assertRaises(ArbitrationError):
                    verdict('j1', 'a', score=bad)

    def test_both_score_and_passed_raises(self):
        with self.assertRaises(ArbitrationError):
            verdict('j1', 'a', score=0.5, passed=True)

    def test_neither_score_nor_passed_raises(self):
        with self.assertRaises(ArbitrationError):
            verdict('j1', 'a')

    def test_bad_judgments_container_raises(self):
        for bad in ('abc', {'judge_id': 'j1'}, 42, None):
            with self.subTest(bad=type(bad).__name__):
                with self.assertRaises(ArbitrationError):
                    arb.aggregate(bad)

    def test_bad_confidence_or_passed_type_raises(self):
        for kwargs in ({'score': 0.5, 'confidence': True},
                       {'score': 0.5, 'confidence': 'high'},
                       {'passed': 1},
                       {'passed': 'yes'}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ArbitrationError):
                    verdict('j1', 'a', **kwargs)

    def test_bad_weight_raises(self):
        for weights in ({'a': 0}, {'a': -1.0}, {'a': 'x'}, {1: 1.0}):
            with self.subTest(weights=weights):
                with self.assertRaises(ArbitrationError):
                    arb.aggregate([verdict('j1', 'a', score=0.5)],
                                  dimension_weights=weights)


class DisagreementTests(unittest.TestCase):
    def test_spread_above_threshold_flags_disagreement(self):
        result = arb.aggregate([verdict('j1', 'a', score=0.9),
                                verdict('j2', 'a', score=0.6)])
        self.assertTrue(result['dimensions']['a']['disagreement'])
        self.assertTrue(result['disagreement'])
        self.assertEqual(result['disagreement_dimensions'], ['a'])
        self.assertEqual(result['max_spread'], 0.3)

    def test_spread_at_threshold_is_not_disagreement(self):
        # 0.75 - 0.50 is exactly 0.25, so it does not exceed the threshold.
        result = arb.aggregate([verdict('j1', 'a', score=0.75),
                                verdict('j2', 'a', score=0.5)])
        self.assertFalse(result['dimensions']['a']['disagreement'])
        self.assertEqual(result['max_spread'], 0.25)

    def test_disagreement_only_reports_offending_dimension(self):
        result = arb.aggregate([
            verdict('j1', 'a', score=0.9), verdict('j2', 'a', score=0.6),
            verdict('j1', 'b', score=0.5), verdict('j2', 'b', score=0.4),
        ])
        self.assertEqual(result['disagreement_dimensions'], ['a'])
        self.assertEqual(result['max_spread'], 0.3)
        self.assertEqual(result['mean_spread'], 0.2)

    def test_single_judge_never_disagrees(self):
        result = arb.aggregate([verdict('j1', 'a', score=0.2)])
        self.assertIsNone(result['max_spread'])
        self.assertFalse(result['disagreement'])


class ArbitrationTests(unittest.TestCase):
    def test_accept_when_score_and_majority_clear(self):
        rows = [
            verdict('j1', CRITICAL, score=0.95), verdict('j2', CRITICAL, score=0.90),
            verdict('j1', 'clarity', score=0.95), verdict('j2', 'clarity', score=0.90),
        ]
        result = arb.arbitrate(rows)
        self.assertEqual(result.decision, 'accept')
        self.assertEqual(result.basis, 'accept')
        self.assertEqual(result.contributors, ('j1', 'j2'))
        # margin factor: (0.925 - 0.85) / (1 - 0.85)
        self.assertEqual(result.confidence, 0.5)

    def test_reject_when_weighted_score_below_reject_threshold(self):
        result = arb.arbitrate([verdict('j1', CRITICAL, score=0.4)])
        self.assertEqual(result.decision, 'reject')
        self.assertEqual(result.basis, 'weighted_below_reject')
        self.assertAlmostEqual(result.confidence, 0.428571, places=6)
        self.assertIn('0.4000', result.reason)

    def test_review_when_score_is_between_thresholds(self):
        result = arb.arbitrate([verdict('j1', CRITICAL, score=0.75)])
        self.assertEqual(result.decision, 'review')
        self.assertEqual(result.basis, 'between_thresholds')
        self.assertEqual(result.confidence, arb.REVIEW_CONFIDENCE_CAP)

    def test_critical_explicit_fail_is_a_one_vote_veto(self):
        rows = [
            verdict('j1', CRITICAL, passed=True),
            verdict('j2', CRITICAL, passed=False, reason='引文不存在'),
            verdict('j3', 'clarity', score=0.95),
        ]
        result = arb.arbitrate(rows)
        self.assertEqual(result.decision, 'reject')
        self.assertEqual(result.basis, 'critical_veto')
        self.assertEqual(result.contributors, ('j2',))
        self.assertEqual(len(result.vetoes), 1)
        self.assertEqual(result.vetoes[0]['dimension'], CRITICAL)

    def test_numeric_critical_score_is_not_a_veto(self):
        result = arb.arbitrate([verdict('j1', CRITICAL, score=0.3),
                                verdict('j1', 'clarity', score=0.95)])
        self.assertEqual(result.vetoes, ())
        self.assertEqual(result.decision, 'reject')
        self.assertEqual(result.basis, 'weighted_below_reject')

    def test_disagreement_forces_review_even_when_score_high(self):
        result = arb.arbitrate([verdict('j1', CRITICAL, score=1.0),
                                verdict('j2', CRITICAL, score=0.7)])
        self.assertGreaterEqual(result.aggregate['overall_score'], arb.ACCEPT_SCORE)
        self.assertEqual(result.decision, 'review')
        self.assertEqual(result.basis, 'disagreement')
        self.assertEqual(result.contributors, ('j1', 'j2'))

    def test_empty_panel_never_accepts(self):
        result = arb.arbitrate([])
        self.assertEqual(result.decision, 'review')
        self.assertEqual(result.confidence, 0.0)
        self.assertEqual(result.contributors, ())
        self.assertEqual(result.basis, 'no_judgment')
        self.assertIsNone(result.aggregate['overall_score'])

    def test_missing_critical_dimension_blocks_accept(self):
        rows = [verdict('j1', 'clarity', score=0.95)]
        blocked = arb.arbitrate(rows)
        self.assertEqual(blocked.decision, 'review')
        self.assertEqual(blocked.basis, 'critical_dimension_missing')
        allowed = arb.arbitrate(rows, critical_dimensions=())
        self.assertEqual(allowed.decision, 'accept')

    def test_insufficient_coverage_blocks_accept(self):
        result = arb.arbitrate(
            [verdict('j1', CRITICAL, score=0.95)],
            dimension_weights={CRITICAL: 1.0, 'clarity': 1.0,
                               'usability': 1.0, 'timeliness': 1.0},
        )
        self.assertEqual(result.decision, 'review')
        self.assertEqual(result.basis, 'insufficient_coverage')
        self.assertEqual(result.aggregate['coverage'], 0.25)

    def test_majority_not_reached_blocks_accept(self):
        result = arb.arbitrate(
            [verdict('j1', CRITICAL, score=0.95),
             verdict('j2', CRITICAL, score=0.95)],
            pass_threshold=0.99,
        )
        self.assertEqual(result.aggregate['overall_score'], 0.95)
        self.assertEqual(result.decision, 'review')
        self.assertEqual(result.basis, 'majority_not_reached')

    def test_bad_thresholds_raise(self):
        row = [verdict('j1', CRITICAL, score=0.95)]
        for kwargs in ({'accept_score': 0.6, 'reject_score': 0.8},
                       {'min_coverage': 1.5},
                       {'majority_threshold': 'x'},
                       {'disagreement_threshold': -0.1}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ArbitrationError):
                    arb.arbitrate(row, **kwargs)

    def test_calibration_is_attached_but_never_applied(self):
        rows = [verdict('j1', CRITICAL, score=0.95)]
        without = arb.arbitrate(rows)
        calibration = arb.calibrate([])
        with_calibration = arb.arbitrate(rows, calibration=calibration)
        self.assertEqual(with_calibration.decision, without.decision)
        self.assertEqual(with_calibration.calibration, calibration)
        self.assertTrue(with_calibration.as_dict()['calibration']['uncalibrated'])
        with self.assertRaises(ArbitrationError):
            arb.arbitrate(rows, calibration=['not', 'a', 'mapping'])

    def test_result_contract_is_serialisable(self):
        result = arb.arbitrate([verdict('j1', CRITICAL, score=0.95)]).as_dict()
        for key in ('decision', 'confidence', 'reason', 'contributors',
                    'basis', 'vetoes', 'aggregate', 'schema'):
            self.assertIn(key, result)
        self.assertIn(result['decision'], arb.DECISIONS)
        self.assertIsInstance(result['contributors'], list)
        dumps(result)  # must be JSON serialisable


class CalibrationTests(unittest.TestCase):
    def test_agreement_and_deviation(self):
        rows = [CalibrationSample(0.9, 1), CalibrationSample(0.2, 0),
                CalibrationSample(0.6, 1)]
        result = arb.calibrate(rows)
        self.assertFalse(result['uncalibrated'])
        self.assertEqual(result['labeled'], 3)
        self.assertEqual(result['agreement'], 1.0)
        self.assertEqual(result['mean_abs_deviation'], 0.233333)
        self.assertEqual(result['mean_bias'], -0.1)

    def test_disagreement_case_counts_as_zero_agreement(self):
        result = arb.calibrate([CalibrationSample(0.6, 0)])
        self.assertEqual(result['agreement'], 0.0)
        self.assertEqual(result['mean_abs_deviation'], 0.6)

    def test_without_labels_stays_uncalibrated(self):
        for samples in ([], None, [CalibrationSample(0.7)],
                        [{'judge_score': 0.7}]):
            with self.subTest(samples=samples):
                result = arb.calibrate(samples)
                self.assertTrue(result['uncalibrated'])
                self.assertEqual(result['labeled'], 0)
                self.assertIsNone(result['agreement'])
                self.assertIsNone(result['mean_abs_deviation'])
                self.assertIsNone(result['mean_bias'])
                self.assertEqual(result['per_judge'], {})

    def test_per_judge_breakdown_and_unattributed(self):
        rows = [CalibrationSample(0.9, 1, 'j1'),
                CalibrationSample(0.3, 0, 'j1'),
                CalibrationSample(0.8, 1, 'j2'),
                CalibrationSample(0.8, 1)]
        result = arb.calibrate(rows)
        self.assertEqual(result['labeled'], 4)
        self.assertEqual(sorted(result['per_judge']), ['j1', 'j2'])
        self.assertEqual(result['per_judge']['j1']['labeled'], 2)
        self.assertEqual(result['per_judge']['j1']['agreement'], 1.0)
        self.assertEqual(result['unattributed'], 1)

    def test_bad_samples_raise(self):
        for samples in ('abc', [{'human_label': 1}],
                        [{'judge_score': 1.5}], ['x'],
                        [{'judge_score': 0.5, 'surprise': 1}]):
            with self.subTest(samples=samples):
                with self.assertRaises(ArbitrationError):
                    arb.calibrate(samples)


class DeterminismAndPolicyTests(unittest.TestCase):
    def test_module_file_is_the_tested_one(self):
        self.assertEqual(Path(arb.__file__).resolve().name, 'referee.py')
        self.assertEqual(Path(arb.__file__).resolve().parent.name, 'ops_eval')

    def test_same_input_identical_output_and_order_independent(self):
        rows = [verdict('j1', CRITICAL, score=0.95, reason='有来源'),
                verdict('j2', CRITICAL, score=0.90),
                verdict('j1', 'clarity', score=0.8),
                verdict('j2', 'clarity', score=0.7)]
        first = arb.arbitrate(rows)
        second = arb.arbitrate(rows)
        self.assertEqual(dumps(first.as_dict()), dumps(second.as_dict()))
        reversed_result = arb.arbitrate(list(reversed(rows)))
        self.assertEqual(dumps(first.as_dict()), dumps(reversed_result.as_dict()))

    def test_verdict_normalises_and_binarises(self):
        item = JudgeVerdict(' j1 ', ' clarity ', score=0.5, reason='  ok  ')
        self.assertEqual(item.judge_id, 'j1')
        self.assertEqual(item.dimension, 'clarity')
        self.assertEqual(item.reason, 'ok')
        self.assertEqual(item.normalized_score, 0.5)
        self.assertTrue(item.binary_pass())
        self.assertEqual(item.normalized_score, 0.5)
        self.assertFalse(JudgeVerdict('j1', 'a', passed=False).binary_pass())
        self.assertEqual(JudgeVerdict('j1', 'a', passed=True).normalized_score,
                         1.0)

    def test_policy_snapshot_is_isolated(self):
        snapshot = arb.policy()
        self.assertEqual(snapshot['accept_score'], arb.ACCEPT_SCORE)
        snapshot['accept_score'] = 0.0
        snapshot['critical_dimensions'].append('mock')
        fresh = arb.policy()
        self.assertEqual(fresh['accept_score'], arb.ACCEPT_SCORE)
        self.assertNotIn('mock', fresh['critical_dimensions'])
        self.assertEqual(arb.POLICY['accept_score'], arb.ACCEPT_SCORE)
        with self.assertRaises(TypeError):
            arb.POLICY['accept_score'] = 0.0   # read-only policy snapshot

    def test_thresholds_are_ordered_and_in_range(self):
        self.assertLess(arb.REJECT_SCORE, arb.ACCEPT_SCORE)
        for value in (arb.ACCEPT_SCORE, arb.REJECT_SCORE,
                      arb.MAJORITY_THRESHOLD, arb.DISAGREEMENT_THRESHOLD,
                      arb.MIN_COVERAGE_FOR_ACCEPT, arb.CALIBRATION_THRESHOLD,
                      arb.PASS_THRESHOLD):
            self.assertGreaterEqual(value, 0.0)
            self.assertLessEqual(value, 1.0)
        self.assertEqual(arb.CRITICAL_DIMENSIONS, (CRITICAL,))


if __name__ == '__main__':
    unittest.main()
