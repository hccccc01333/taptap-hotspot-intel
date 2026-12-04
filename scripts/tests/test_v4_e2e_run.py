"""V4.0 端到端清单测试（离线）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import scripts.v4_e2e_run as e2e


class SummarizeTests(unittest.TestCase):
    def _dirs(self, tmp, delivery_status='needs_review', calls=True):
        out = Path(tmp) / 'out'
        event = out / 'evt1'
        (event / 'pack').mkdir(parents=True)
        (event / 'provider-calls.json').write_text(json.dumps({
            'calls': [{'capability': 'search', 'cost': {'requests': 1}},
                      {'capability': 'fetch', 'cost': {'requests': 1}}]
        } if calls else {'calls': []}), encoding='utf-8')
        deliveries = Path(tmp) / 'deliveries' / 'evt1'
        deliveries.mkdir(parents=True)
        (deliveries / 'delivery.json').write_text(json.dumps({
            'status': delivery_status,
            'checks': {'passed': 9, 'checks': {'a': True, 'b': True}},
        }), encoding='utf-8')
        return out, deliveries

    def test_ok_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out, deliveries = self._dirs(tmp)
            manifest = e2e.summarize(out, 'evt1', Path(tmp) / 'deliveries',
                                     {'ok': True, 'facts_total': 3,
                                      'facts_verified': 3, 'stop_reason': 'done',
                                      'coverage': [2, 2]}, 12.5)
        self.assertEqual(manifest['status'], 'ok')
        self.assertEqual(manifest['delivery']['status'], 'needs_review')
        self.assertEqual(manifest['provider']['calls'], 2)
        self.assertAlmostEqual(manifest['provider']['estimated_cost_cny'], 0.01)
        self.assertEqual(manifest['research']['facts_verified'], 3)

    def test_failed_without_delivery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'out'
            (out / 'evt1' / 'pack').mkdir(parents=True)
            manifest = e2e.summarize(out, 'evt1', Path(tmp) / 'deliveries',
                                     {'ok': False}, 1.0)
        self.assertEqual(manifest['status'], 'failed')
        self.assertIsNone(manifest['delivery']['path'])

    def test_missing_provider_file_is_null_cost(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'out'
            (out / 'evt1' / 'pack').mkdir(parents=True)
            manifest = e2e.summarize(out, 'evt1', Path(tmp) / 'deliveries', {}, 1.0)
        self.assertIsNone(manifest['provider']['estimated_cost_cny'])
        self.assertEqual(manifest['provider']['calls'], 0)


if __name__ == '__main__':
    unittest.main()
