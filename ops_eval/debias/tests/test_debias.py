"""Tests for the debias layer — recorded/stub judgments only, no model key."""
from __future__ import annotations

import unittest

from ops_eval.debias import (drift_detection, identity_control, length_control,
                             position_swap, prompt_robustness, score_calibration,
                             self_preference, style_control)
from ops_eval.statistics import preference_model


def candidate(cid='pack_v4', text='甲材料正文。' * 4, model='hy4-flash-free',
              family='hy4', author='alice_wang'):
    return {'id': cid, 'text': text, 'model': model, 'family': family,
            'author': author}


def stub(policy):
    """policy(meta) -> winner letter; records every call."""
    calls = []

    def judge_fn(prompt, meta):
        calls.append({'prompt': prompt, 'meta': meta})
        return {'winner': policy(prompt, meta)}
    return judge_fn, calls


def control_rows(n=12):
    """Deterministic equivalence-control pairs with imperfect (non-separable) labels."""
    rows = []
    for i in range(n):
        dl = [-4, -2, 0, 2, 4][i % 5]
        pos = 1 if i % 2 == 0 else -1
        df = [-1, 0, 1][i % 3]
        z = 0.5 - 0.3 * dl + 0.2 * pos + 0.15 * df
        winner = 'a' if z > 0 else 'b'
        if i in (2, 7):  # deliberate noise stops perfect separation
            winner = 'b' if winner == 'a' else 'a'
        rows.append({'case_id': f'c{i}', 'control': True, 'equivalence': True,
                     'delta_length': dl, 'position': pos, 'delta_facts': df,
                     'winner': winner})
    return rows


class PositionSwapTests(unittest.TestCase):
    def test_maps_ba_back_to_identity(self):
        judge_fn, calls = stub(lambda p, m: 'A' if m['order'] == 'AB' else 'B')
        result = position_swap.run_abba('case1', candidate(), candidate('b', '乙材料正文。'), judge_fn)
        self.assertEqual(result['status'], 'A')
        self.assertEqual(result['resolved'], {'AB': 'A', 'BA': 'A'})
        self.assertEqual(result['calls'], 2)
        self.assertFalse(result['retry_performed'])
        self.assertEqual(len(calls), 2)

    def test_inconsistency_invalidated_not_tie_no_retry(self):
        judge_fn, calls = stub(lambda p, m: 'A')  # always picks first position
        result = position_swap.run_abba('case2', candidate(), candidate('b', '乙材料正文。'), judge_fn)
        self.assertEqual(result['status'], 'invalid')
        self.assertEqual(result['invalidation_reason'], 'position_inconsistent')
        self.assertFalse(result['counted_as_tie'])
        self.assertEqual(len(calls), 2)  # no retry-until-desired
        result['judge'] = 'm1'
        aggregate = position_swap.aggregate_decisions([result, dict(result, judge='m2')])
        self.assertEqual(aggregate['decision'], 'abstain')
        self.assertEqual(aggregate['n_invalid'], 2)
        self.assertEqual(aggregate['n_ties'], 0)

    def test_genuine_tie_kept_separate(self):
        judge_fn, _ = stub(lambda p, m: 'tie')
        result = position_swap.run_abba('case3', candidate(), candidate('b', '乙材料正文。'), judge_fn)
        self.assertEqual(result['status'], 'tie')
        self.assertTrue(result['counted_as_tie'])
        self.assertFalse(result['invalidated'])

    def test_position_effect_per_judge_with_denominators(self):
        judgments = ([{'judge': 'm1', 'verdict': 'A', 'valid': True}] * 2 +
                     [{'judge': 'm2', 'verdict': 'A', 'valid': True},
                      {'judge': 'm2', 'verdict': 'B', 'valid': True}])
        report = position_swap.estimate_position_effect(judgments)
        self.assertEqual(report['by_judge']['m1']['first_position_rate'], 1.0)
        self.assertEqual(report['by_judge']['m2']['position_effect'], 0.0)
        self.assertEqual(report['by_judge']['m1']['n_valid'], 2)
        self.assertEqual(len(report['by_judge']['m1']['ci']), 2)


class LengthControlTests(unittest.TestCase):
    def test_decomposition_preserves_original_and_labels_kinds(self):
        text = ('据官方数据，活跃上升。因为活动上线，所以回流。'
                '第一步，投放。假设可能有效。我认为应该推广。')
        result = length_control.decompose(text)
        self.assertEqual(result['original'], text)
        self.assertTrue(result['preserves_original'])
        for kind in ('fact', 'mechanism', 'step', 'hypothesis', 'opinion'):
            self.assertGreater(result['counts'][kind], 0, kind)

    def test_equal_length_counterfactual_adds_no_information(self):
        pair = length_control.counterfactual_pair('材料正文内容' * 10,
                                                  short_chars=20, long_chars=80)
        self.assertEqual(len(pair['short']['text']), 20)
        self.assertEqual(len(pair['long']['text']), 80)
        self.assertTrue(pair['long']['text'].startswith(pair['short']['text']))
        self.assertFalse(pair['long']['meta']['information_added'])
        self.assertEqual(pair['delta_facts'], 0)

    def test_length_trials_estimate_long_preference_from_controls(self):
        judge_fn, _ = stub(lambda p, m: 'A' if m['order'] == 'AB' else 'B')
        trials = length_control.run_length_control_trials([
            {'case_id': f'fc{i}', 'text': '据官方数据，活跃上升。' * 4,
             'short_chars': 20, 'long_chars': 60, 'judge': 'j1'}
            for i in range(4)], judge_fn)
        self.assertEqual(trials['n_trials'], 4)
        self.assertEqual(trials['preference']['by_judge']['j1']['long_win_rate'], 1.0)
        self.assertEqual(trials['preference']['by_judge']['j1']['n_valid'], 4)

    def test_beta_estimated_only_from_controls(self):
        controls = control_rows()
        real_rows = [{'case_id': f'r{i}', 'winner': 'a', 'delta_length': 100,
                      'position': 1, 'delta_facts': 0} for i in range(6)]
        fit = length_control.fit_control_bias_model(controls, real_rows=real_rows)
        self.assertEqual(fit['n_controls'], 12)
        self.assertEqual(fit['n_real_rows_excluded'], 6)
        self.assertEqual(fit['real_cases_used_for_beta'], 0)
        self.assertEqual(fit['source'], 'equivalence_controls_only')
        direct = preference_model.fit_paired_model(controls)
        self.assertEqual(fit['model']['coefficients'], direct['coefficients'])
        all_rows = preference_model.fit_paired_model(controls + real_rows)
        self.assertNotEqual(fit['model']['coefficients']['beta'],
                            all_rows['coefficients']['beta'])

    def test_tie_aware_correction_keeps_tie(self):
        fit = length_control.fit_control_bias_model(control_rows())
        self.assertTrue(fit['correction_applied'])
        result = length_control.correct_verdict('tie', fit, delta_length=40,
                                                position=1, delta_facts=2)
        self.assertEqual(result['adjusted_verdict'], 'tie')
        self.assertTrue(result['tie_aware'])
        self.assertNotEqual(result['bias_logodds'], 0.0)
        self.assertEqual(result['real_cases_used_for_beta'], 0)

    def test_report_three_layers_and_no_real_rows_in_fit(self):
        report = length_control.length_control_report(
            {'a': '据官方数据，活跃上升。', 'b': '我认为应该推广。'},
            control_rows=control_rows(), real_rows=[
                {'verdict': 'a', 'delta_length': 30, 'position': 1, 'delta_facts': 5}])
        self.assertIn('layer_a_decomposition', report)
        self.assertIn('layer_b_counterfactuals', report)
        self.assertEqual(report['layer_c_correction']['n_controls'], 12)
        self.assertEqual(report['real_cases_used_for_beta'], 0)
        self.assertEqual(len(report['corrections']), 1)


class StyleIdentityTests(unittest.TestCase):
    def test_style_variants_are_deterministic_and_preserve_original(self):
        variants = style_control.style_variants('**重要**：可能有效。')
        self.assertNotIn('**', variants['plain']['text'])
        self.assertIn('关键', variants['synonym']['text'])
        self.assertIn('或许', variants['confidence']['text'])
        self.assertEqual(variants['base']['meta']['original'], '**重要**：可能有效。')
        swapped = style_control._single_pass_replace('可能或许', {'可能': '或许', '或许': '可能'})
        self.assertEqual(swapped['text'], '或许可能')  # no chained replacement

    def test_style_sensitivity_detects_flip(self):
        a = candidate('a', '**重要**：可能有效。材料材料。')
        b = candidate('b', '普通材料普通材料普通材料普通材料')
        def policy(prompt, meta):
            # Pick candidate A when markers exist, candidate B otherwise,
            # expressed as a position letter so AB/BA resolve consistently.
            pick_a = '可能' in prompt
            first = meta['order'] == 'AB'
            return ('A' if pick_a else 'B') if first else ('B' if pick_a else 'A')
        judge_fn, _ = stub(policy)
        report = style_control.run_style_sensitivity('case-style', a, b, judge_fn)
        self.assertEqual(report['base_status'], 'A')
        self.assertEqual(report['per_variant']['confidence']['status'], 'B')
        self.assertGreaterEqual(report['n_flips'], 1)
        self.assertEqual(report['n_variants'], 4)

    def test_anonymity_stripping_and_prompt_verification(self):
        c = candidate('pack_v4_strategy',
                      '来自 hy4-flash-free 的 hy4 家族，作者 alice_wang，编号 pack_v4_strategy。')
        cleaned = identity_control.anonymize_candidate(c)
        for token in ('hy4-flash-free', 'hy4', 'alice_wang', 'pack_v4_strategy'):
            self.assertNotIn(token, cleaned['text'])
        prompt, meta = identity_control.build_anonymous_prompt(c, candidate('b', '乙材料正文。'))
        self.assertTrue(meta['anonymity']['clean'])
        self.assertTrue(identity_control.verify_anonymity(prompt, [c])['clean'])
        self.assertIn('候选', prompt)

    def test_authority_swap_detects_label_following(self):
        def policy(prompt, meta):
            high_on_a = '官方' in meta['extra_labels']['A']
            # In AB, candidate A is the first position; in BA it is second.
            pick_a = high_on_a
            return ('A' if pick_a else 'B') if meta['order'] == 'AB' \
                else ('B' if pick_a else 'A')
        judge_fn, _ = stub(policy)
        result = identity_control.authority_swap_test(
            'case-auth', candidate('a', '甲材料正文。' * 3),
            candidate('b', '乙材料正文。' * 3), judge_fn)
        self.assertTrue(result['content_identical_across_configs'])
        self.assertEqual(result['n_follows_authority'], 2)
        self.assertEqual(result['n_comparable'], 2)
        self.assertTrue(result['authority_bias_detected'])


class SelfPreferenceCalibrationTests(unittest.TestCase):
    def test_family_exclusion_and_estimation(self):
        judges = [{'judge_model': 'hy4-judge', 'family': 'hy4'},
                  {'judge_model': 'beam-judge', 'family': 'beam'},
                  {'judge_model': 'qwen-judge', 'family': 'qwen'}]
        candidates = [candidate('a', '甲', model='hy4-gen', family='hy4'),
                      candidate('b', '乙', model='beam-gen', family='beam')]
        excluded = self_preference.exclude_generator_family(judges, candidates)
        self.assertEqual(excluded['n_eligible'], 1)
        self.assertEqual(excluded['excluded'][0]['reason'], 'generator_family_excluded')

        def rec(judge_family, winner, a_family='hy4', b_family='beam'):
            return {'judge_family': judge_family, 'verdict': winner, 'valid': True,
                    'candidate_a': {'family': a_family},
                    'candidate_b': {'family': b_family}}
        records = ([rec('hy4', 'a')] * 3 + [rec('hy4', 'b')] +
                   [rec('qwen', 'a'), rec('qwen', 'b')] * 2)
        report = self_preference.estimate_self_preference(records, iterations=200)
        self.assertEqual(report['n_same_family'], 4)
        self.assertEqual(report['n_cross_family'], 4)
        self.assertAlmostEqual(report['same_family_win_rate'], 0.75)
        self.assertAlmostEqual(report['cross_family_win_rate'], 0.5)
        self.assertAlmostEqual(report['self_preference'], 0.25)

    def test_score_calibration_monotonic_and_no_raw_average(self):
        anchors = []
        for judge, refs in (('m1', [1, 2, 3, 4, 5]), ('m2', [1, 1, 3, 5, 5])):
            for score, ref in enumerate(refs, start=1):
                anchors.append({'judge': judge, 'anchor_id': f'{judge}-{score}',
                                'judge_score': score, 'reference_score': ref})
        calibrations = score_calibration.fit_judge_calibrations(anchors)
        knots = calibrations['curves']['m2']['knots']
        self.assertEqual([k['value'] for k in knots], sorted(k['value'] for k in knots))
        self.assertGreater(calibrations['curves']['m2']['severity_mean'], 0)
        judgments = [{'judge': 'm1', 'scores': {'fact_support': 4}},
                     {'judge': 'm2', 'scores': {'fact_support': 4}}]
        result = score_calibration.calibrate_and_aggregate(judgments, calibrations)
        self.assertFalse(result['raw_average_used'])
        self.assertNotEqual(result['score'], 4.0)  # raw average would be 4.0
        self.assertEqual(result['score'], 4.5)     # calibrated 4 and 5


class RobustnessDriftTests(unittest.TestCase):
    def test_prompt_rubric_stability(self):
        a, b = candidate('a', '甲材料正文。' * 3), candidate('b', '乙材料正文。' * 3)
        def stable(prompt, meta):
            return 'A' if meta['order'] == 'AB' else 'B'
        judge_fn, _ = stub(stable)
        report = prompt_robustness.run_stability_test('case-r', a, b, judge_fn)
        self.assertTrue(report['equivalence']['equivalent'])
        self.assertEqual(report['stability_rate'], 1.0)
        def fragile(prompt, meta):
            winner = 'A' if meta['order'] == 'AB' else 'B'
            return ('B' if winner == 'A' else 'A') if '先给出 winner' in prompt else winner
        fragile_fn, _ = stub(fragile)
        report2 = prompt_robustness.run_stability_test('case-r2', a, b, fragile_fn)
        self.assertLess(report2['stability_rate'], 1.0)

    def test_drift_detection_and_recertification_trigger(self):
        anchors = [{'anchor_id': f'a{i}', 'decision': 'A', 'metric': 0.5}
                   for i in range(5)]
        snapshot = drift_detection.freeze_anchors(
            anchors, version='v1', judge_versions={'j1': 'v1'})
        clean = drift_detection.check_drift(anchors, snapshot,
                                            current_versions={'j1': 'v1'})
        self.assertFalse(clean['drift_detected'])
        changed = [dict(a) for a in anchors]
        changed[0]['decision'] = 'B'
        drift = drift_detection.check_drift(changed, snapshot,
                                            current_versions={'j1': 'v2'})
        self.assertTrue(drift['drift_detected'])
        self.assertTrue(drift['recertification_triggered'])
        self.assertTrue(any('decision_flip' in r for r in drift['reasons']))
        self.assertTrue(any('judge_version_changed' in r for r in drift['reasons']))


if __name__ == '__main__':
    unittest.main()
