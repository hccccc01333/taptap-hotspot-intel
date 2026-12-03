"""research.strategy_lab 测试：稳定划分、指标对照与预注册判定。"""
from __future__ import annotations

import unittest

from research.benchmark import BenchmarkCase
from research.strategy_lab import (
    DEFAULT_RULES,
    StrategyConfig,
    compare,
    judge,
    split_cases,
)


def make_case(name: str) -> BenchmarkCase:
    return BenchmarkCase(case_id=name, event_id=name, event_type='event',
                         evidence_path=f'/tmp/{name}/evidence.json',
                         page_version='sha256:' + 'a' * 64,
                         body_sha256='b' * 64, title=name, url='https://a.com/x',
                         body_chars=300)


def make_report(name: str, *, ratio: float, facts: int, failures: int = 0) -> dict:
    return {'strategy': {'name': name},
            'summary': {'mean_coverage_ratio': ratio, 'full_coverage_runs': 0,
                        'facts_verified': facts, 'facts_total': facts,
                        'failures': failures, 'runs': 10}}


class SplitTests(unittest.TestCase):
    def test_split_is_stable_for_same_salt(self) -> None:
        cases = [make_case(f'case{i}') for i in range(10)]
        first = split_cases(cases, holdout_ratio=0.3, salt='v1')
        second = split_cases(cases, holdout_ratio=0.3, salt='v1')
        self.assertEqual(first.as_dict(), second.as_dict())

    def test_different_salt_different_split(self) -> None:
        cases = [make_case(f'case{i}') for i in range(10)]
        first = split_cases(cases, holdout_ratio=0.3, salt='v1')
        second = split_cases(cases, holdout_ratio=0.3, salt='v2')
        self.assertNotEqual(first.as_dict(), second.as_dict())

    def test_split_sizes(self) -> None:
        cases = [make_case(f'case{i}') for i in range(6)]
        split = split_cases(cases, holdout_ratio=0.34, salt='v1')
        self.assertEqual(len(split.dev) + len(split.holdout), 6)
        self.assertGreaterEqual(len(split.holdout), 1)
        self.assertGreaterEqual(len(split.dev), 1)

    def test_too_few_cases_rejected(self) -> None:
        with self.assertRaises(ValueError):
            split_cases([make_case('only')])


class CompareAndJudgeTests(unittest.TestCase):
    def test_compare_deltas(self) -> None:
        result = compare(make_report('base', ratio=0.4, facts=100),
                         make_report('cand', ratio=0.5, facts=110))
        self.assertAlmostEqual(result['deltas']['mean_coverage_ratio'], 0.1)
        self.assertEqual(result['deltas']['facts_verified'], 10.0)
        self.assertEqual(result['deltas']['failures'], 0.0)

    def test_promote_when_all_rules_pass(self) -> None:
        verdict = judge({'mean_coverage_ratio': 0.05, 'facts_verified': 5.0,
                         'failures': 0.0})
        self.assertEqual(verdict['status'], 'promote_candidate')
        self.assertTrue(all(verdict['checks'].values()))

    def test_reject_when_no_gain(self) -> None:
        verdict = judge({'mean_coverage_ratio': 0.0, 'facts_verified': 0.0,
                         'failures': 0.0})
        self.assertEqual(verdict['status'], 'reject')

    def test_inconclusive_on_small_gain(self) -> None:
        verdict = judge({'mean_coverage_ratio': 0.01, 'facts_verified': 0.0,
                         'failures': 0.0})
        self.assertEqual(verdict['status'], 'inconclusive')

    def test_facts_drop_blocks_promotion(self) -> None:
        verdict = judge({'mean_coverage_ratio': 0.1, 'facts_verified': -5.0,
                         'failures': 0.0})
        self.assertNotEqual(verdict['status'], 'promote_candidate')
        self.assertFalse(verdict['checks']['facts_not_dropped'])

    def test_failures_block_promotion(self) -> None:
        verdict = judge({'mean_coverage_ratio': 0.1, 'facts_verified': 5.0,
                         'failures': 1.0})
        self.assertNotEqual(verdict['status'], 'promote_candidate')

    def test_rules_are_frozen_defaults(self) -> None:
        self.assertEqual(DEFAULT_RULES['min_mean_gain'], 0.03)
        self.assertEqual(DEFAULT_RULES['min_facts_delta'], 0.0)

    def test_strategy_config_serialisation(self) -> None:
        config = StrategyConfig(name='cand', trim=True, expand=True, note='x')
        self.assertEqual(config.as_dict()['name'], 'cand')


if __name__ == '__main__':
    unittest.main()
