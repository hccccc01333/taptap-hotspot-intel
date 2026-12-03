import unittest

from scripts.opseval_pilot_judge import (
    DB, MAX_PAIRS, MODELS, RELATION_TO_GOLD, _load_pairs, _semantic,
)


class PilotJudgeLogicTests(unittest.TestCase):
    def test_relation_gold_map_complete(self):
        self.assertEqual(RELATION_TO_GOLD['worse'], 'PREFER_BASELINE')
        self.assertEqual(RELATION_TO_GOLD['better'], 'PREFER_VARIANT')
        self.assertEqual(RELATION_TO_GOLD['baseline'], 'TIE')
        self.assertEqual(RELATION_TO_GOLD['evidence_dependent'], 'ABSTAIN')

    def test_pairs_are_from_independent_splits_and_stratified(self):
        if not DB.is_file():
            self.skipTest('本地评测库（data/ops_eval）不随仓库分发')
        pairs = _load_pairs()
        if not pairs:
            self.skipTest('本地评测库无可用配对样本')
        self.assertLessEqual(len(pairs), MAX_PAIRS)
        self.assertTrue(pairs)
        self.assertTrue(all(p['split'] in ('validation', 'frozen_holdout',
                                           'temporal_holdout') for p in pairs))
        self.assertTrue(all(p['inputs'].get('baseline_text') and
                            p['inputs'].get('variant_text') for p in pairs))

    def test_position_semantic_mapping(self):
        # Under AB: A=baseline, B=variant. Under BA: A=variant, B=baseline.
        self.assertEqual(_semantic('A', 'AB', 'PREFER_BASELINE'), 'PREFER_BASELINE')
        self.assertEqual(_semantic('B', 'AB', 'PREFER_VARIANT'), 'PREFER_VARIANT')
        self.assertEqual(_semantic('A', 'BA', 'PREFER_VARIANT'), 'PREFER_VARIANT')
        self.assertEqual(_semantic('B', 'BA', 'PREFER_BASELINE'), 'PREFER_BASELINE')
        self.assertEqual(_semantic('TIE', 'AB', 'TIE'), 'TIE')
        self.assertEqual(_semantic('INVALID', 'BA', 'ABSTAIN'), 'INVALID')

    def test_models_are_the_observed_available_pair(self):
        self.assertEqual(list(MODELS), ['beam-free', 'hy4-flash-free'])


if __name__ == '__main__':
    unittest.main()
