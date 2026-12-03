"""基准脚本测试：冻结、运行与可复现性（离线）。"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    'research_benchmark_script', ROOT / 'scripts' / 'research_benchmark.py')
MODULE = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(MODULE)

BODY = (
    '海风灯塔主题活动公告（合成）。\n'
    '本次活动由虚拟工作室「海风社」官方公布，将于2026年12月10日正式开启，持续至2026年12月31日。\n'
    '活动期间，玩家可以前往游戏内活动页参与「点亮灯塔」任务，每日完成一次任务即可获得一枚虚拟徽章，'
    '集齐五枚徽章可兑换限定头像框。\n'
    '官方提示：活动奖励领取需要绑定账号，未绑定账号的玩家无法领取。\n'
    '本次活动为虚构示例，仅用于验证研究流程，不代表任何真实游戏或平台的活动安排。')


def make_evidence(event_id: str, body: str) -> dict:
    pv = 'sha256:' + 'e' * 64
    return {
        'event': {'event_id': event_id,
                  'url': f'https://www.taptap.cn/moment/{event_id}',
                  'title': f'活动公告 {event_id}', 'source': '测试样本'},
        'article': {'title': f'活动公告 {event_id}', 'body': body,
                    'url': f'https://www.taptap.cn/moment/{event_id}',
                    'fetched_at': '2026-12-02T10:00:00+08:00',
                    'page_version': pv},
        'acquisition': {'page_version': pv,
                        'captures': [{'capture_id': 'cap1', 'page_version': pv}]},
    }


class BenchmarkScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.evidence = self.root / 'evidence'
        path = self.evidence / 'a1' / 'evidence.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(make_evidence('evt_a', BODY), ensure_ascii=False),
                        encoding='utf-8')

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_freeze_then_run_is_reproducible(self) -> None:
        manifest = self.root / 'manifest.json'
        code = MODULE.main(['--freeze', '--evidence-dir', str(self.evidence),
                            '--out', str(manifest)])
        self.assertEqual(code, 0)
        payload = json.loads(manifest.read_text(encoding='utf-8'))
        self.assertEqual(len(payload['cases']), 1)
        self.assertEqual(len(payload['manifest_digest']), 64)

        out1 = self.root / 'run1'
        out2 = self.root / 'run2'
        for out in (out1, out2):
            code = MODULE.main(['--run', '--manifest', str(manifest),
                                '--out', str(out), '--event-types', 'event'])
            self.assertEqual(code, 0)
        first = json.loads((out1 / 'report.json').read_text(encoding='utf-8'))
        second = json.loads((out2 / 'report.json').read_text(encoding='utf-8'))
        self.assertEqual(first['manifest_digest'], second['manifest_digest'])
        self.assertEqual(first['summary'], second['summary'])
        self.assertTrue((out1 / 'README.md').is_file())
        markdown = (out1 / 'README.md').read_text(encoding='utf-8')
        self.assertIn('manifest_digest', markdown.replace('清单摘要', 'manifest_digest'))

    def test_run_rejects_changed_sample(self) -> None:
        manifest = self.root / 'manifest.json'
        MODULE.main(['--freeze', '--evidence-dir', str(self.evidence),
                     '--out', str(manifest)])
        path = self.evidence / 'a1' / 'evidence.json'
        path.write_text(json.dumps(make_evidence('evt_a', BODY + '修改。'),
                                   ensure_ascii=False), encoding='utf-8')
        code = MODULE.main(['--run', '--manifest', str(manifest),
                            '--out', str(self.root / 'run'), '--event-types', 'event'])
        self.assertEqual(code, 1)
        report = json.loads((self.root / 'run' / 'report.json').read_text(encoding='utf-8'))
        self.assertEqual(report['summary']['failures'], 1)
        self.assertIn('正文哈希', report['failures'][0]['error'])


if __name__ == '__main__':
    unittest.main()
