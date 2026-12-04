"""交付级 metrics（耗时/成本）测试（离线）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import scripts.v4_delivery_pack as pack


class RunMetricsTests(unittest.TestCase):
    def test_missing_files_are_null_and_not_measured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pack_dir = Path(tmp) / 'event-a' / 'pack'
            pack_dir.mkdir(parents=True)
            metrics = pack._run_metrics(pack_dir, 'event-a')
        self.assertIsNone(metrics['run_seconds'])
        self.assertIsNone(metrics['estimated_cost_cny'])
        self.assertFalse(metrics['measured'])

    def test_reads_state_and_provider_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / 'event-a'
            (base / 'pack').mkdir(parents=True)
            (base / 'research-state.json').write_text(json.dumps({
                'started_at': '2026-12-04T13:00:00+08:00',
                'finished_at': '2026-12-04T13:00:30+08:00',
            }), encoding='utf-8')
            (base / 'provider-calls.json').write_text(json.dumps({
                'calls': [
                    {'capability': 'search', 'cost': {'requests': 1}},
                    {'capability': 'fetch', 'cost': {'requests': 1}},
                    {'capability': 'ocr', 'cost': {'pages': 2}},
                ]
            }), encoding='utf-8')
            metrics = pack._run_metrics(base / 'pack', 'event-a')
        self.assertEqual(metrics['run_seconds'], 30.0)
        self.assertEqual(metrics['provider_calls'], {'search': 1, 'fetch': 1, 'ocr': 1})
        self.assertAlmostEqual(metrics['estimated_cost_cny'], 0.013, places=3)
        self.assertTrue(metrics['measured'])

    def test_invalid_json_is_tolerated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / 'event-a'
            (base / 'pack').mkdir(parents=True)
            (base / 'research-state.json').write_text('{broken', encoding='utf-8')
            (base / 'provider-calls.json').write_text('[]', encoding='utf-8')
            metrics = pack._run_metrics(base / 'pack', 'event-a')
        self.assertFalse(metrics['measured'])


if __name__ == '__main__':
    unittest.main()
