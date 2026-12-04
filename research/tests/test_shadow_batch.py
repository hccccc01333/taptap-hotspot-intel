"""多对影子对照聚合测试（离线）。"""
from __future__ import annotations

import unittest

from research.shadow_batch import (
    ShadowBatchError,
    parse_compare,
    render_report,
    summarize,
)


def compare(facts_v3=2, facts_v4=1, checks=6, latency=27.0, mode='real', matched=True):
    return {
        'mode': mode,
        'same_event': {'matched': matched, 'v3_title': 'A', 'v4_title': 'A'},
        'metrics': {
            'fact_count': {'v3': facts_v3, 'v4': facts_v4, 'comparable': True},
            'quote_support_count': {'v3': facts_v3, 'v4': facts_v4, 'comparable': True},
            'source_count': {'v3': 1, 'v4': 1, 'comparable': True},
            'status': {'v3': 'unreviewed', 'v4': 'draft', 'comparable': False},
            'checks_passed': {'v3': None, 'v4': checks, 'comparable': False},
            'cost': {'v3': None, 'v4': None, 'comparable': False},
            'latency': {'v3': latency, 'v4': None, 'comparable': False},
        },
        'incomparable': [{'field': 'checks_passed'}, {'field': 'latency'},
                         {'field': 'status'}],
    }


class ParseTests(unittest.TestCase):
    def test_parses_real_compare(self) -> None:
        row = parse_compare(compare(), label='E1')
        self.assertEqual(row['label'], 'E1')
        self.assertEqual(row['fields']['fact_count'], {'v3': 2, 'v4': 1,
                                                       'comparable': True})
        self.assertEqual(row['incomparable'], ['checks_passed', 'latency', 'status'])

    def test_rejects_fixture_and_mismatch(self) -> None:
        with self.assertRaises(ShadowBatchError):
            parse_compare(compare(mode='fixture_demo'))
        with self.assertRaises(ShadowBatchError):
            parse_compare(compare(matched=False))

    def test_missing_metric_becomes_none(self) -> None:
        payload = compare()
        payload['metrics'].pop('cost')
        row = parse_compare(payload)
        self.assertIsNone(row['fields']['cost']['v3'])


class SummarizeTests(unittest.TestCase):
    def test_means_and_counts(self) -> None:
        rows = [parse_compare(compare(2, 1), label='A'),
                parse_compare(compare(3, 0), label='B')]
        summary = summarize(rows)
        self.assertEqual(summary['total'], 2)
        self.assertEqual(summary['avg_facts_v3'], 2.5)
        self.assertEqual(summary['avg_facts_v4'], 0.5)
        self.assertEqual(summary['v4_zero_fact_rows'], 1)
        self.assertEqual(summary['incomparable_fields']['checks_passed'], 2)
        self.assertEqual(summary['avg_latency_v3_s'], 27.0)

    def test_empty(self) -> None:
        self.assertEqual(summarize([])['total'], 0)

    def test_report_has_caveats(self) -> None:
        rows = [parse_compare(compare(), label='A')]
        text = render_report(rows, summarize(rows))
        self.assertIn('只做描述统计', text)
        self.assertIn('不是同一快照', text)
        self.assertIn('| A |', text)


if __name__ == '__main__':
    unittest.main()
