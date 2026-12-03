"""业务知识上下文接线测试（不联网、不依赖运行时文件改动）。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from business_knowledge.agent_context import (
    ENV_FLAG,
    knowledge_enabled,
    prompt_context,
)


class AgentContextTests(unittest.TestCase):
    def test_default_context_is_bounded_and_cited(self) -> None:
        text = prompt_context()
        self.assertIn('TapTap 业务知识', text)
        self.assertIn('TAP-', text)
        self.assertIn('复核 2026-12-03', text)
        self.assertLessEqual(len(text), 700)
        # 不带阶段时应能覆盖多个知识包
        self.assertGreater(text.count('\n- '), 1)

    def test_stage_filter_keeps_only_matching_units(self) -> None:
        text = prompt_context(stage='testing', limit=8, max_chars=4000)
        self.assertIn('TAP-TEST-001', text)
        self.assertNotIn('TAP-RESV-001', text)
        self.assertNotIn('TAP-METRIC-001', text)

    def test_limit_and_max_chars_respected(self) -> None:
        one = prompt_context(limit=1, max_chars=2000)
        self.assertEqual(one.count('\n- '), 1)
        tiny = prompt_context(limit=4, max_chars=80)
        self.assertEqual(tiny, '')

    def test_disabled_switch(self) -> None:
        self.assertEqual(prompt_context(enabled=False), '')
        with mock.patch.dict(os.environ, {ENV_FLAG: '0'}):
            self.assertFalse(knowledge_enabled())
            self.assertEqual(prompt_context(), '')
        with mock.patch.dict(os.environ, {ENV_FLAG: '1'}):
            self.assertTrue(knowledge_enabled())

    def test_missing_or_invalid_seed_returns_empty(self) -> None:
        self.assertEqual(prompt_context(seed=Path('no/such/seed.jsonl')), '')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'bad.jsonl'
            path.write_text('{}\n', encoding='utf-8')
            self.assertEqual(prompt_context(seed=path), '')


if __name__ == '__main__':
    unittest.main()
