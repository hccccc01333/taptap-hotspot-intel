# -*- coding: utf-8 -*-
"""Acceptance denominators, report invariants and CI preservation."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ops_eval.reports import (ACCEPTANCE_METRICS, build_acceptance_report,
                              generate_all_reports, write_reports)

BASE = Path(__file__).resolve().parents[1] / 'state'
BASE.mkdir(parents=True, exist_ok=True)


class ReportLayerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=BASE)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_acceptance_denominator_and_invariants(self):
        results = [
            {'artifact_id': f'a{i}', 'status': 'ACCEPT' if i < 5 else 'REVISE',
             'score': 80 + i, 'artifact_type': 'intelligence'} for i in range(10)
        ]
        inputs = {
            'acceptance_results': results,
            'all_required_deliveries': 10,
            'qualified_deliveries': 5,
            'generated_deliveries': 3,
            'cost': 50,
            'total_cost': 50,
            'fact_checks': [{'correct': True, 'grade': 'G1'},
                            {'correct': False, 'grade': 'G4'}],
            'hotspots': [{'recalled': True}, {'recalled': False}],
            'major_errors': [{'passed': False}, {'passed': True}],
            'length_controlled_pairs': [{'raw_winner': 'chosen', 'corrected_winner': 'tie'},
                                        {'raw_winner': 'chosen', 'corrected_winner': 'chosen'}],
            'agreement': {'value': 0.8, 'ci': {'ci': [0.6, 0.9]},
                          'n_ratings': 20, 'n_units': 10},
            'judgments': [{'valid': True}, {'valid': False, 'verdict': 'abstain'}],
            'pairwise_w': 3, 'pairwise_t': 1, 'pairwise_l': 2,
            'version_quality_gain': {'version_quality_gain': 0.04,
                                     'ci': {'ci': [0.01, 0.07]}},
        }
        report = build_acceptance_report(inputs, version='v4')
        self.assertEqual(list(report['required_metrics']), list(ACCEPTANCE_METRICS))
        self.assertEqual(set(report['metrics']), set(ACCEPTANCE_METRICS))
        self.assertEqual(report['qualified_over_required'], 0.5)
        cost = report['metrics']['cost_per_qualified_delivery']
        self.assertEqual(cost['value'], 10.0)
        self.assertEqual(cost['denominator']['denominator'], 5)
        self.assertAlmostEqual(report['metrics']['fact_accuracy']['corrected_score'], 1.0)
        self.assertEqual(report['metrics']['fact_accuracy']['silver_separate']['n'], 1)
        self.assertEqual(report['metrics']['length_corrected_win_rate']['w'], 1)
        self.assertEqual(report['metrics']['length_corrected_win_rate']['t'], 1)
        self.assertEqual(report['W/T/L'], {'w': 3, 't': 1, 'l': 2})
        self.assertEqual(report['abstentions'], 1)
        for name, section in report['metrics'].items():
            self.assertIn('raw_score', section, name)
            self.assertIn('corrected_score', section, name)
            self.assertIn('ci', section, name)
            self.assertIn('denominator', section, name)
        self.assertIsNotNone(report['confidence_intervals']['comprehensive_score']['ci'][0])
        self.assertEqual(report['metrics']['agreement']['ci']['ci'], [0.6, 0.9])
        self.assertEqual(report['metrics']['version_quality_gain']['ci']['ci'], [0.01, 0.07])
        self.assertFalse(report['automatic_publication'])

    def test_all_specialized_reports_and_bundle_file(self):
        inputs = {
            'hotspots': [{'recalled': True, 'age_bucket': '1d'},
                         {'recalled': False, 'age_bucket': '7d'}],
            'fact_checks': [{'correct': True, 'grade': 'G1'},
                            {'correct': False, 'grade': 'G2', 'causes': ['unsupported_quote']}],
            'game_matching': [{'matched': True, 'genre': 'RPG'},
                              {'matched': False, 'genre': 'RPG'}],
            'materials': [{'adopted': True, 'required': True},
                          {'adopted': False, 'required': True}],
            'creatives': [{'adopted': False, 'required': True, 'unpublished': True}],
            'judge_results': [{'group_id': 'J2', 'metrics': {
                'position_consistency': 0.95, 'length_preference_delta': 0.02,
                'valid_verdict_coverage': 0.98, 'agreement_alpha': 0.8,
                'abstentions': 1, 'model_call_failures': 0}}],
            'ablation_results': [{'name': 'rag', 'changed_variables': ['rag'],
                                  'attributable': True, 'delta': 0.03,
                                  'ci': {'ci': [0.01, 0.05]}}],
            'usage': [{'cost': 2, 'qualified_deliveries': 2,
                       'generated_deliveries': 3, 'required_deliveries': 5}],
        }
        bundle = generate_all_reports(inputs, version='v5')
        self.assertEqual(len(bundle['specialized_reports']), 8)
        for name, section in bundle['specialized_reports'].items():
            self.assertIn('raw_score', section, name)
            self.assertIn('corrected_score', section, name)
            self.assertIn('ci', section, name)
            self.assertIn('w', section, name)
            self.assertIn('abstentions', section, name)
            self.assertIn('model_call_failures', section, name)
            self.assertIn('sample_coverage', section, name)
        self.assertEqual(bundle['specialized_reports']['cost_resource_efficiency']
                         ['cost_per_qualified_delivery'], 1.0)
        self.assertFalse(bundle['automatic_publication'])
        path = write_reports(bundle, self.root / 'out')
        self.assertTrue(path.is_file())
        loaded = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(loaded['content_hash'], bundle['content_hash'])

    def test_empty_inputs_keep_missing_data_as_none(self):
        report = build_acceptance_report({}, version='empty')
        self.assertEqual(set(report['metrics']), set(ACCEPTANCE_METRICS))
        self.assertIsNone(report['metrics']['cost_per_qualified_delivery']['value'])
        self.assertIsNone(report['metrics']['fact_accuracy']['corrected_score'])
        self.assertEqual(report['metrics']['fact_accuracy']['ci']['ci'], [None, None])
        self.assertEqual(report['qualified_over_required'], None)
        self.assertEqual(report['W/T/L'], {'w': 0, 't': 0, 'l': 0})


if __name__ == '__main__':
    unittest.main()
