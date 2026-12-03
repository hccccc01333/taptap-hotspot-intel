"""游戏知识索引脚本测试：输出结构与空输入（离线）。"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    'research_knowledge_eval', ROOT / 'scripts' / 'research_knowledge_eval.py')
MODULE = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(MODULE)


class KnowledgeScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data = self.root / 'data'

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, rel: str, payload: dict) -> Path:
        path = self.data / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return path

    def test_writes_index_and_readme(self) -> None:
        self.write('a/evidence.json', {'event': {
            'event_id': 'evt_a', 'title': '《THE FINALS》第12赛季',
            'url': 'https://a.com/1', 'published_at': '2026-10-20'}})
        self.write('b/evidence.json', {'event': {
            'event_id': 'evt_b', 'title': '《THE FINALS》反作弊争议',
            'url': 'https://a.com/2', 'published_at': '2026-10-22'}})
        out = self.root / 'out'
        code = MODULE.main(['--root', str(self.data), '--out', str(out)])
        self.assertEqual(code, 0)
        payload = json.loads((out / 'index.json').read_text(encoding='utf-8'))
        self.assertEqual(payload['events_total'], 2)
        self.assertEqual(payload['events_with_games'], 2)
        record = next(item for item in payload['games']
                      if item['name'] == 'THE FINALS')
        self.assertEqual(record['event_count'], 2)
        markdown = (out / 'README.md').read_text(encoding='utf-8')
        self.assertIn('只从标题抽取', markdown)

    def test_empty_root_returns_2(self) -> None:
        self.data.mkdir(parents=True)
        code = MODULE.main(['--root', str(self.data), '--out', str(self.root / 'out')])
        self.assertEqual(code, 2)


if __name__ == '__main__':
    unittest.main()
