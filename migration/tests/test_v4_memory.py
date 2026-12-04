"""V4 → memory 短期记忆测试（临时库，不写真实记忆）。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from memory.store import MemoryStore
from migration.v4_memory import write_evaluations, write_events


class MemoryWriteTests(unittest.TestCase):
    def test_events_go_to_short_term_and_are_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            memory = MemoryStore(Path(tmp) / 'm.sqlite3')
            rows = [{'event_id': 'e1', 'title': '事件一', 'source_url': 'https://x',
                     'facts': 3}]
            first = write_events(memory, rows)
            second = write_events(memory, rows)
            stored = memory.short_term('active_trend')
            memory.db.close()
        self.assertEqual(first['events'], 1)
        self.assertEqual(second['events'], 1)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]['payload']['event_id'], 'e1')

    def test_evaluations_go_to_agent_insight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            memory = MemoryStore(Path(tmp) / 'm.sqlite3')
            rows = [{'artifact_id': 'd1', 'status': 'review',
                     'body': '{"arbitration": {"decision": "review"}}'}]
            summary = write_evaluations(memory, rows)
            stored = memory.short_term('agent_insight')
            memory.db.close()
        self.assertEqual(summary['evaluations'], 1)
        self.assertEqual(stored[0]['payload']['delivery_id'], 'd1')
        self.assertFalse(stored[0]['payload']['human_verified'])

    def test_skips_empty_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            memory = MemoryStore(Path(tmp) / 'm.sqlite3')
            self.assertEqual(write_events(memory, [{'title': 'x'}])['skipped'], 1)
            self.assertEqual(write_evaluations(memory, [{'status': 'x'}])['skipped'], 1)
            memory.db.close()

    def test_does_not_write_human_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            memory = MemoryStore(Path(tmp) / 'm.sqlite3')
            write_evaluations(memory, [{'artifact_id': 'd1', 'status': 'accept',
                                        'body': '{}'}])
            count = memory.db.query_one(
                'SELECT COUNT(*) AS n FROM decision_memory')['n']
            memory.db.close()
        self.assertEqual(count, 0)


if __name__ == '__main__':
    unittest.main()
