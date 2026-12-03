"""Tests for the statistics layer — pure functions, no model key."""
from __future__ import annotations

import unittest

from ops_eval.statistics import (agreement, bootstrap, calibration, preference_model,
                                 reliability, sensitivity, significance)


class AgreementTests(unittest.TestCase):
    def test_cohens_kappa_known_value(self):
        a = ['Y'] * 25 + ['N'] * 75
        b = ['Y'] * 20 + ['N'] * 5 + ['Y'] * 10 + ['N'] * 65
        result = agreement.cohens_kappa(a, b, iterations=0)
        self.assertEqual(result['n'], 100)
        self.assertAlmostEqual(result['observed_agreement'], 0.85)
        self.assertAlmostEqual(result['expected_agreement'], 0.60)
        self.assertAlmostEqual(result['kappa'], 0.625)

    def test_krippendorff_alpha_known_values(self):
        perfect = agreement.krippendorff_alpha([['A', 'A', 'A']] * 4, iterations=0)
        self.assertAlmostEqual(perfect['alpha'], 1.0)
        # 4 units x 2 raters: coincidence cells o11=o22=o12=o21=2 -> alpha=0.125
        data = [['1', '1'], ['1', '2'], ['2', '1'], ['2', '2']]
        partial = agreement.krippendorff_alpha(data, iterations=0)
        self.assertEqual(partial['n_pairable'], 8)
        self.assertAlmostEqual(partial['alpha'], 0.125)

    def test_kendalls_tau_perfect_forward_reverse_and_ties(self):
        a = [1, 2, 3, 4, 5]
        self.assertAlmostEqual(agreement.kendalls_tau(a, a, iterations=0)['tau'], 1.0)
        self.assertAlmostEqual(agreement.kendalls_tau(a, a[::-1], iterations=0)['tau'], -1.0)
        tied = agreement.kendalls_tau([1, 1, 2, 3], [1, 2, 2, 3], iterations=0)
        self.assertGreater(tied['ties_a'], 0)
        self.assertLess(tied['tau'], 1.0)


class BootstrapTests(unittest.TestCase):
    def test_fixed_seed_is_deterministic(self):
        values = [1, 2, 3, 4, 5, 6, 7, 8]
        first = bootstrap.bootstrap_ci(values, iterations=500, clustered_by_event=False, seed=42)
        second = bootstrap.bootstrap_ci(values, iterations=500, clustered_by_event=False, seed=42)
        self.assertEqual(first, second)
        self.assertEqual(first['n'], 8)
        self.assertEqual(first['iterations'], 500)
        self.assertEqual(len(first['ci']), 2)
        self.assertLessEqual(first['ci'][0], first['estimate'])

    def test_clustered_bootstrap_uses_event_groups(self):
        values = [0.1, 0.2, 0.7, 0.8, 1.1, 1.4]
        clusters = ['e1', 'e1', 'e2', 'e2', 'e3', 'e3']
        result = bootstrap.bootstrap_ci(values, clusters=clusters, clustered_by_event=True,
                                        iterations=300, seed=7)
        self.assertEqual(result['method'], 'cluster')
        self.assertEqual(result['n_clusters'], 3)
        self.assertEqual(result, bootstrap.bootstrap_ci(
            values, clusters=clusters, clustered_by_event=True, iterations=300, seed=7))

    def test_wilson_interval_known_value_and_config_defaults(self):
        ci = bootstrap.wilson_interval(5, 10)
        self.assertAlmostEqual(ci['estimate'], 0.5)
        self.assertAlmostEqual(ci['ci'][0], 0.2366, places=3)
        self.assertAlmostEqual(ci['ci'][1], 0.7634, places=3)
        cfg = bootstrap.load_statistics_config()
        self.assertEqual(cfg['iterations'], 10000)
        self.assertAlmostEqual(cfg['confidence_level'], 0.95)
        self.assertTrue(cfg['clustered_by_event'])


class CalibrationTests(unittest.TestCase):
    def test_ece_uses_verifiable_gold_only(self):
        rows = [
            {'probability': 0.9, 'label': 1, 'grade': 'G1', 'verifiable': True},
            {'probability': 0.2, 'label': 0, 'grade': 'G2', 'verifiable': True},
            {'probability': 0.99, 'label': 1, 'grade': 'G4', 'verifiable': False},
            {'probability': 0.99, 'label': 1, 'grade': 'G5'},
            {'probability': 0.8, 'label': None, 'grade': 'G1'},
        ]
        result = calibration.expected_calibration_error(rows, iterations=0)
        gold_only = calibration.expected_calibration_error(rows[:2], iterations=0)
        self.assertEqual(result['n_labeled'], 2)
        self.assertEqual(result['n_excluded'], 3)
        self.assertAlmostEqual(result['ece'], gold_only['ece'])
        self.assertIsNotNone(result['ece'])
        self.assertLess(result['ece'], 0.4)

    def test_brier_known_value(self):
        rows = [{'probability': p, 'label': y, 'grade': 'G1', 'verifiable': True}
                for p, y in ((0.8, 1), (0.2, 0), (0.5, 0))]
        result = calibration.brier_score(rows, iterations=0)
        self.assertAlmostEqual(result['brier'], (0.04 + 0.04 + 0.25) / 3)
        self.assertEqual(result['n_labeled'], 3)


class ReliabilitySignificanceSensitivityTests(unittest.TestCase):
    def test_reliability_denominators_and_validity_boundary(self):
        records = [
            {'truth': 'ACCEPT', 'decision': 'ACCEPT', 'grade': 'G1'},
            {'truth': 'REJECT', 'decision': 'REJECT', 'grade': 'G2'},
            {'truth': 'ACCEPT', 'decision': 'REJECT', 'grade': 'G3'},
            {'truth': 'REJECT', 'decision': 'ACCEPT', 'grade': 'G1'},
            {'truth': 'ACCEPT', 'decision': 'ACCEPT', 'grade': 'G4'},
            {'truth': None, 'decision': 'ACCEPT', 'grade': 'G1'},
        ]
        result = reliability.certification_metrics(records, iterations=300, seed=3)
        self.assertEqual(result['n_gold'], 4)
        self.assertEqual(result['n_silver_excluded'], 1)
        self.assertEqual(result['n_unlabeled_excluded'], 1)
        self.assertEqual(result['confusion'], {'tp': 1, 'fp': 1, 'tn': 1, 'fn': 1})
        self.assertEqual(result['accuracy']['numerator'], 2)
        self.assertEqual(result['accuracy']['denominator'], 4)
        self.assertEqual(len(result['accuracy']['ci']), 2)
        self.assertTrue(result['reliability_not_validity'])
        self.assertTrue(result['agreement_is_not_correctness'])

    def test_multiple_testing_holm_and_bh(self):
        holm = significance.adjust_pvalues([0.01, 0.04, 0.03], method='holm')
        self.assertEqual([round(r['adjusted'], 6) for r in holm['results']],
                         [0.03, 0.06, 0.06])
        bh = significance.adjust_pvalues([0.01, 0.04, 0.03], method='bh')
        self.assertEqual([round(r['adjusted'], 6) for r in bh['results']],
                         [0.03, 0.04, 0.04])

    def test_sign_and_mcnemar_exact(self):
        sign = significance.sign_test([1, 1, 1, -1])
        self.assertEqual(sign['n'], 4)
        self.assertAlmostEqual(sign['p_value'], 0.625)
        mcn = significance.mcnemar_test(8, 2)
        self.assertEqual(mcn['n_discordant'], 10)
        self.assertAlmostEqual(mcn['p_value'], 0.109375)

    def test_weight_sensitivity_rank_stability(self):
        scores = {
            'c1': {'fact_support': 5, 'data_honesty': 2},
            'c2': {'fact_support': 2, 'data_honesty': 5},
        }
        weight_sets = [{'fact_support': 0.8, 'data_honesty': 0.2},
                       {'fact_support': 0.7, 'data_honesty': 0.3},
                       {'fact_support': 0.2, 'data_honesty': 0.8}]
        result = sensitivity.weight_sensitivity(scores, weight_sets)
        self.assertEqual(result['n_alternatives'], 2)
        self.assertEqual(result['top_stability_rate'], 0.5)
        self.assertLess(result['worst_tau'], 0)
        self.assertTrue(result['weights_are_assumptions'])

    def test_preference_model_recovers_control_coefficients(self):
        import random
        rng = random.Random(11)
        rows = []
        for _ in range(80):
            dl = rng.choice([-4, -2, 0, 2, 4])
            pos = rng.choice([-1, 1])
            df = rng.choice([-1, 0, 1])
            # Independent label noise makes the control set non-separable.
            z = 0.5 - 0.3 * dl + 0.2 * pos + 0.15 * df + rng.choice([-1.2, 1.2])
            rows.append({'delta_length': dl, 'position': pos,
                         'delta_facts': df, 'winner': 'a' if z > 0 else 'b'})
        fit = preference_model.fit_paired_model(rows)
        self.assertTrue(fit['identified'])
        self.assertAlmostEqual(fit['coefficients']['beta'], -0.3, delta=0.15)
        self.assertAlmostEqual(fit['coefficients']['gamma'], 0.2, delta=0.15)
        self.assertAlmostEqual(fit['coefficients']['delta'], 0.15, delta=0.15)
        p = preference_model.probability(fit, delta_length=-4, position=1, delta_facts=1)
        self.assertGreater(p, 0.5)


if __name__ == '__main__':
    unittest.main()
