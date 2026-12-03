"""Structural tests for rubric anchors and veto definitions."""
from __future__ import annotations

import unittest

from ops_eval.rubrics import anchors as A

EXPECTED_WEIGHTS = {
    'hotspot_discovery': {
        'authenticity': 0.20, 'timeliness': 0.15,
        'propagation_evidence': 0.15, 'event_understanding': 0.20,
        'key_info_completeness': 0.15, 'ops_value': 0.15,
    },
    'intelligence': {
        'fact_accuracy': 0.25, 'game_matching': 0.20,
        'player_insight': 0.20, 'intel_differentiation': 0.15,
        'decision_value': 0.15, 'clarity': 0.05,
    },
    'material': {
        'usability': 0.20, 'taptap_fit': 0.20,
        'hotspot_integration': 0.15, 'player_appeal': 0.15,
        'originality': 0.15, 'production_feasibility': 0.15,
    },
    'growth_creative': {
        'growth_hotspot': 0.10, 'target_user': 0.15,
        'growth_appeal': 0.15, 'growth_differentiation': 0.10,
        'taptap_handoff': 0.15, 'participation': 0.10,
        'growth_logic': 0.10, 'growth_feasibility': 0.10,
        'verifiability': 0.05,
    },
}

EXPECTED_VETO_CODES = {
    'major_factual_error', 'fabricated_info', 'fabricated_citation',
    'fake_player_feedback', 'fabricated_growth_data',
    'nonexistent_taptap_function', 'unconfirmed_platform_resource_promise',
    'promoting_unsuitable_negative_event', 'rule_violation',
    'serious_copyright_risk_without_mitigation',
}


class TestRubricWeights(unittest.TestCase):
    def test_each_rubric_weights_sum_to_one(self):
        self.assertTrue(A.all_weights_sum_to_one())
        for rubric_id in EXPECTED_WEIGHTS:
            self.assertAlmostEqual(A.weight_sum(rubric_id), 1.0, places=9)

    def test_spec_weights_match_exactly(self):
        for rubric_id, expected in EXPECTED_WEIGHTS.items():
            self.assertEqual(A.weights(rubric_id), expected)

    def test_all_four_artifact_rubrics_present(self):
        self.assertEqual(set(A.RUBRICS), set(EXPECTED_WEIGHTS))


class TestAnchors(unittest.TestCase):
    def test_every_metric_has_five_behavioral_anchors(self):
        for rubric_id, dims in A.RUBRICS.items():
            for dim in dims:
                with self.subTest(rubric=rubric_id, dim=dim.name):
                    self.assertEqual(set(dim.anchors), {'0', '1', '2', '3', '4'})
                    for level, text in dim.anchors.items():
                        self.assertIsInstance(text, str)
                        self.assertGreaterEqual(len(text.strip()), 8)

    def test_anchor_block_contains_levels_and_owner_roles(self):
        block = A.anchor_block('intelligence')
        for level in ('0:', '1:', '2:', '3:', '4:'):
            self.assertIn(level, block)
        self.assertIn('owner_role=game_matching', block)
        self.assertIn('owner_role=community', block)

    def test_anchors_hash_is_deterministic(self):
        self.assertEqual(A.anchors_sha256(), A.anchors_sha256())
        self.assertEqual(len(A.anchors_sha256()), 64)


class TestVetoDefinitions(unittest.TestCase):
    def test_all_one_veto_rules_defined(self):
        self.assertEqual(set(A.VETO_CODES), EXPECTED_VETO_CODES)
        for rule in A.VETO_DIMENSIONS:
            self.assertEqual(rule['severity'], 'one_veto')
            self.assertIn('evidence_requirement', rule)
            self.assertGreater(len(rule['description']), 4)

    def test_veto_policy_requires_evidence_and_disallows_single_suspicion(self):
        self.assertTrue(A.VETO_POLICY['evidence_verified_only'])
        self.assertFalse(A.VETO_POLICY['single_judge_suspicion_sufficient'])
        self.assertEqual(A.VETO_POLICY['aggregation'], 'one_veto')


class TestPolicyNotice(unittest.TestCase):
    def test_weights_are_policy_parameters_not_learned(self):
        self.assertTrue(A.WEIGHTS_ARE_INITIAL_BUSINESS_POLICY_PARAMETERS)
        self.assertFalse(A.LEARNED_FROM_INTERNAL_TAPTAP_DATA)
        self.assertFalse(A.DATA['policy_notice']['internal_taptap_data_used'])

    def test_sensitivity_analysis_required(self):
        self.assertTrue(A.SENSITIVITY_ANALYSIS_REQUIRED)
        self.assertIn('敏感性分析', A.sensitivity_analysis_note())

    def test_dimensions_owned_by_exactly_one_role(self):
        owners = {}
        for rubric_id, dims in A.RUBRICS.items():
            for dim in dims:
                self.assertNotIn(dim.name, owners,
                                 f'{dim.name} appears in more than one rubric')
                owners[dim.name] = (rubric_id, dim.role)
        for role, dims in A.ROLE_DIMENSIONS.items():
            self.assertEqual(len(dims), len(set(dims)))
            for name in dims:
                self.assertEqual(owners[name][1], role)


if __name__ == '__main__':
    unittest.main()
