"""人工审批门禁测试（临时记忆库）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from memory.store import MemoryStore
from migration.approval import ApprovalError, apply_approvals, load_approval


def approval(**overrides):
    payload = {
        'schema': 'v4-human-approval-v0.1',
        'reviewer': '张三',
        'signed_at': '2026-12-04T21:30:00+08:00',
        'signature': 'signed-by-zhangsan',
        'items': [
            {'item_id': 'TAP-V4-STRAT-001', 'decision': 'approve',
             'reason': '证据充分，可以进入对照实验。'},
            {'item_id': 'TAP-V4-STRAT-002', 'decision': 'reject',
             'reason': '理由不足，先补样本。'},
        ],
    }
    payload.update(overrides)
    return payload


class LoadTests(unittest.TestCase):
    def _load(self, payload):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'a.json'
            path.write_text(json.dumps(payload), encoding='utf-8')
            return load_approval(path)

    def test_valid(self) -> None:
        self.assertEqual(self._load(approval())['reviewer'], '张三')

    def test_missing_signature(self) -> None:
        with self.assertRaises(ApprovalError):
            self._load(approval(signature=''))

    def test_bad_time(self) -> None:
        with self.assertRaises(ApprovalError):
            self._load(approval(signed_at='昨天'))


class ApplyTests(unittest.TestCase):
    def test_writes_decision_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            memory = MemoryStore(Path(tmp) / 'm.sqlite3')
            summary = apply_approvals(memory, approval())
            count = memory.db.query_one(
                'SELECT COUNT(*) AS n FROM decision_memory')['n']
            memory.db.close()
        self.assertEqual(summary['approved'], 1)
        self.assertEqual(summary['rejected'], 1)
        self.assertEqual(count, 2)

    def test_skips_invalid_items(self) -> None:
        payload = approval(items=[
            {'item_id': '', 'decision': 'approve', 'reason': '有效理由够长'},
            {'item_id': 'x', 'decision': 'maybe', 'reason': '有效理由够长'},
            {'item_id': 'y', 'decision': 'approve', 'reason': '短'},
        ])
        with tempfile.TemporaryDirectory() as tmp:
            memory = MemoryStore(Path(tmp) / 'm.sqlite3')
            summary = apply_approvals(memory, payload)
            memory.db.close()
        self.assertEqual(summary['skipped'], 3)


if __name__ == '__main__':
    unittest.main()
