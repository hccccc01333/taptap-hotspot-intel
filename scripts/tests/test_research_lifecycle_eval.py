"""生命周期对比脚本测试：结构、stale 检出与只读边界（离线）。"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    'research_lifecycle_eval', ROOT / 'scripts' / 'research_lifecycle_eval.py')
MODULE = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(MODULE)

V1 = 'sha256:' + '1' * 64
V2 = 'sha256:' + '2' * 64

OLD_BODY = ('活动公告（旧版）。\n活动将于2026年12月10日正式开启，持续至2026年12月31日。\n'
            '玩家可以参与点亮灯塔任务，完成任务即可获得徽章。\n')
NEW_BODY = ('活动公告（新版）。\n活动将于2027年1月20日正式开启。\n'
            '玩家可以参与点亮灯塔任务，完成任务即可获得徽章。\n')


def make_evidence(body: str, page_version: str, event_id: str = 'evt_life') -> dict:
    return {
        'event': {'event_id': event_id,
                  'url': 'https://www.taptap.cn/moment/life',
                  'title': '生命周期对比样本', 'source': '测试样本'},
        'article': {'title': '生命周期对比样本', 'body': body,
                    'url': 'https://www.taptap.cn/moment/life',
                    'fetched_at': '2026-12-02T10:00:00+08:00',
                    'page_version': page_version},
        'acquisition': {'page_version': page_version,
                        'captures': [{'capture_id': 'cap1', 'page_version': page_version}]},
    }


class LifecycleScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, name: str, payload: dict) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return path

    def test_report_and_stale_detection(self) -> None:
        old = self.write('old/evidence.json', make_evidence(OLD_BODY, V1))
        new = self.write('new/evidence.json', make_evidence(NEW_BODY, V2))
        out = self.root / 'out'
        code = MODULE.main(['--old', str(old), '--new', str(new),
                            '--event-type', 'event', '--out', str(out)])
        self.assertEqual(code, 0)
        report = json.loads((out / 'report.json').read_text(encoding='utf-8'))
        self.assertEqual(report['event_id'], 'evt_life')
        self.assertTrue(report['lifecycle']['version_changed'])
        self.assertGreaterEqual(report['facts_total'], 1)
        self.assertGreaterEqual(report['stale_count'], 1)
        stale_quotes = ' '.join(item['quote'] for item in report['lifecycle']['stale'])
        self.assertIn('2026年12月10日', stale_quotes)
        self.assertTrue((out / 'README.md').is_file())
        markdown = (out / 'README.md').read_text(encoding='utf-8')
        self.assertIn('不表示旧版本说错', markdown)

    def test_same_version_has_no_stale(self) -> None:
        old = self.write('old/evidence.json', make_evidence(OLD_BODY, V1))
        new = self.write('new/evidence.json', make_evidence(OLD_BODY, V1))
        out = self.root / 'out2'
        MODULE.main(['--old', str(old), '--new', str(new),
                     '--event-type', 'event', '--out', str(out)])
        report = json.loads((out / 'report.json').read_text(encoding='utf-8'))
        self.assertFalse(report['lifecycle']['version_changed'])
        self.assertEqual(report['stale_count'], 0)


if __name__ == '__main__':
    unittest.main()
