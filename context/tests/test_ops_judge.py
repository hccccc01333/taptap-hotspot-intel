import json
import unittest

from context.ops_judge import (
    CRITERIA, TIE, Candidate, aggregate, build_prompt, judge_pair,
    length_neutral, parse_verdict, resolve_order, text_sha256,
)


def verdict_json(winner, scores=None):
    return json.dumps({
        'scores': scores or {k: 4 for k in CRITERIA},
        'reasons': {winner.lower(): '依据材料逐项判断'},
        'winner': winner,
    }, ensure_ascii=False)


class StubClient:
    """Deterministic judge: ``policy(order)`` -> winner letter."""

    def __init__(self, policy):
        self.policy = policy
        self.calls = []

    def complete(self, prompt, *, model, max_tokens, event_id, session):
        self.calls.append({'model': model, 'prompt': prompt})
        return {'content': verdict_json(self.policy(model))}


class OpsJudgeTests(unittest.TestCase):
    def setUp(self):
        self.a = Candidate('pack_v4', 'hy4-flash-free', '甲材料正文。' * 30,
                           {'facts': 8, 'quotes_supported': 8})
        self.b = Candidate('pack_v3', 'beam-free', '乙材料正文。' * 15,
                           {'facts': 5, 'quotes_supported': 5})

    def test_length_neutral_equalizes_and_flags(self):
        left, right, meta = length_neutral(self.a.text, self.b.text, budget=120)
        self.assertEqual(len(left), len(right))
        self.assertTrue(meta['equalized'])
        self.assertEqual(meta['a_chars'], len(self.a.text.replace(' ', '')))

    def test_build_prompt_blind_and_order_controlled(self):
        pa, _ = build_prompt(self.a, self.b, order='AB', budget=200)
        pb, _ = build_prompt(self.a, self.b, order='BA', budget=200)
        self.assertIn('你是 TapTap 社区运营的验收助理', pa)
        self.assertNotIn(self.a.candidate_id, pa)
        self.assertNotIn(self.b.generator_model, pa)
        self.assertNotEqual(pa, pb)
        # A is first in AB, second in BA.
        self.assertLess(pa.index('甲材料'), pa.index('乙材料'))
        self.assertGreater(pb.index('甲材料'), pb.index('乙材料'))

    def test_parse_verdict_valid_and_invalid(self):
        good = parse_verdict(verdict_json('A'), order='AB', model='m1')
        self.assertTrue(good.valid)
        self.assertEqual(good.winner, 'A')
        self.assertEqual(len(good.scores), 5)
        bad = parse_verdict('not json', order='AB', model='m1')
        self.assertFalse(bad.valid)
        self.assertEqual(bad.winner, 'invalid')
        oob = parse_verdict(verdict_json('A', {k: 9 for k in CRITERIA}),
                            order='AB', model='m1')
        self.assertFalse(oob.valid)

    def test_resolve_order_maps_position_to_identity(self):
        self.assertEqual(resolve_order(parse_verdict(verdict_json('A'), 'AB', 'm'),
                                       order='AB'), 'A')
        self.assertEqual(resolve_order(parse_verdict(verdict_json('B'), 'BA', 'm'),
                                       order='BA'), 'A')
        self.assertEqual(resolve_order(parse_verdict(verdict_json('tie'), 'AB', 'm'),
                                       order='AB'), TIE)

    def test_aggregate_accepts_two_consistent_judges(self):
        pairs = [('m1', [parse_verdict(verdict_json('A'), 'AB', 'm1'),
                          parse_verdict(verdict_json('B'), 'BA', 'm1')]),
                 ('m2', [parse_verdict(verdict_json('A'), 'AB', 'm2'),
                          parse_verdict(verdict_json('B'), 'BA', 'm2')])]
        result = aggregate(pairs, {'A': 'hy4-flash-free', 'B': 'beam-free'})
        self.assertEqual(result['decision'], 'A')
        self.assertFalse(result['authorization']['approved'])
        self.assertEqual(result['authorization']['production_default'], 'V3')

    def test_aggregate_rejects_position_bias(self):
        # Always picks first position -> AB says A, BA says B -> inconsistent.
        pairs = [('m1', [parse_verdict(verdict_json('A'), 'AB', 'm1'),
                          parse_verdict(verdict_json('A'), 'BA', 'm1')]),
                 ('m2', [parse_verdict(verdict_json('A'), 'AB', 'm2'),
                          parse_verdict(verdict_json('A'), 'BA', 'm2')])]
        result = aggregate(pairs, {'A': 'hy4-flash-free', 'B': 'beam-free'})
        self.assertEqual(result['decision'], 'abstain')
        self.assertTrue(all(item['reason'] == 'position_inconsistent'
                            for item in result['rejected_judges']))

    def test_aggregate_self_enhancement_guard(self):
        pairs = [('hy4-flash-free', [
            parse_verdict(verdict_json('A'), 'AB', 'hy4-flash-free'),
            parse_verdict(verdict_json('B'), 'BA', 'hy4-flash-free')])]
        result = aggregate(pairs, {'A': 'hy4-flash-free', 'B': 'beam-free'})
        self.assertEqual(result['rejected_judges'][0]['reason'],
                         'self_enhancement_guard')
        self.assertEqual(result['decision'], 'abstain')

    def test_aggregate_abstains_with_single_judge(self):
        pairs = [('m1', [parse_verdict(verdict_json('A'), 'AB', 'm1'),
                          parse_verdict(verdict_json('B'), 'BA', 'm1')])]
        self.assertEqual(aggregate(pairs, {'A': 'x', 'B': 'y'})['decision'], 'abstain')

    def test_judge_pair_end_to_end_and_hashes(self):
        # Two judges that genuinely prefer A: they pick first position in AB
        # and second position in BA, which both resolve to identity A.
        def policy(model):
            count = len([c for c in client.calls if c['model'] == model])
            order = 'AB' if count % 2 == 1 else 'BA'  # current call already appended
            return 'A' if order == 'AB' else 'B'
        client = StubClient(policy=policy)
        result = judge_pair(client, self.a, self.b, models=['m1', 'm2'])
        self.assertEqual(result['decision'], 'A')
        self.assertEqual(len(result['audited_verdicts']), 4)
        self.assertTrue(all(v['length_neutral']['equalized'] is True
                            for v in result['audited_verdicts']))
        self.assertEqual(len(result['candidates']['A']['text_sha256']), 64)
        self.assertTrue(result['proxy_only'])

    def test_judge_pair_requires_two_distinct_models(self):
        with self.assertRaises(ValueError):
            judge_pair(StubClient(lambda m: 'A'), self.a, self.b, models=['m1'])
        with self.assertRaises(ValueError):
            judge_pair(StubClient(lambda m: 'A'), self.a, self.b, models=['m1', 'm1'])

    def test_text_sha256_stable(self):
        self.assertEqual(text_sha256('  hello   world '), text_sha256('hello world'))


if __name__ == '__main__':
    unittest.main()
