"""来源发现召回评测脚本测试（离线）。"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    'research_discovery_eval', ROOT / 'scripts' / 'research_discovery_eval.py')
MODULE = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(MODULE)


def make_evidence(event_id: str, title: str, url: str) -> dict:
    return {'event': {'event_id': event_id, 'title': title, 'url': url,
                      'source': '测试', 'published_at': '2026-10-01'},
            'article': {'title': title, 'body': '正文' * 120, 'url': url,
                        'page_version': 'sha256:' + 'ab' * 32},
            'acquisition': {'page_version': 'sha256:' + 'ab' * 32,
                            'captures': [{'capture_id': 'c', 'page_version': 'sha256:' + 'ab' * 32}]}}


class DiscoveryEvalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data = self.root / 'data'

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, name: str, payload: dict) -> None:
        path = self.data / name / 'evidence.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')

    def test_host_hit_for_sibling_event(self) -> None:
        self.write('a', make_evidence('evt_a', '《THE FINALS》第12赛季上线',
                                      'https://www.3dmgame.com/news/1.html'))
        self.write('b', make_evidence('evt_b', '《THE FINALS》反作弊更新',
                                      'https://www.3dmgame.com/news/2.html'))
        out = self.root / 'out'
        code = MODULE.main(['--root', str(self.data), '--out', str(out)])
        self.assertEqual(code, 0)
        report = json.loads((out / 'report.json').read_text(encoding='utf-8'))
        self.assertEqual(report['events'], 2)
        results = {row['event_id']: row['result'] for row in report['runs']}
        # 排除自身后，两个事件都能从兄弟事件发现同域名来源。
        self.assertEqual(results['evt_a'], 'host_hit')
        self.assertEqual(results['evt_b'], 'host_hit')
        self.assertEqual(report['summary']['host_hit'], 2)

    def test_no_game_name_is_counted(self) -> None:
        self.write('a', make_evidence('evt_a', '没有书名号的热点新闻',
                                      'https://example.com/a'))
        out = self.root / 'out'
        MODULE.main(['--root', str(self.data), '--out', str(out)])
        report = json.loads((out / 'report.json').read_text(encoding='utf-8'))
        self.assertEqual(report['summary']['no_game'], 1)

    def test_single_event_has_no_sources_after_leave_one_out(self) -> None:
        self.write('a', make_evidence('evt_a', '《THE FINALS》上线',
                                      'https://www.3dmgame.com/news/1.html'))
        out = self.root / 'out'
        MODULE.main(['--root', str(self.data), '--out', str(out)])
        report = json.loads((out / 'report.json').read_text(encoding='utf-8'))
        self.assertEqual(report['summary']['no_sources'], 1)
        markdown = (out / 'README.md').read_text(encoding='utf-8')
        self.assertIn('不是互联网搜索能力', markdown)


if __name__ == '__main__':
    unittest.main()
