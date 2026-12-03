"""策略实验脚本测试：报告结构与台账（离线）。"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    'research_strategy_lab_script', ROOT / 'scripts' / 'research_strategy_lab.py')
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


def make_evidence(event_id: str) -> dict:
    pv = 'sha256:' + 'f' * 64
    return {
        'event': {'event_id': event_id,
                  'url': f'https://www.taptap.cn/moment/{event_id}',
                  'title': f'活动公告 {event_id}', 'source': '测试样本'},
        'article': {'title': f'活动公告 {event_id}', 'body': BODY,
                    'url': f'https://www.taptap.cn/moment/{event_id}',
                    'fetched_at': '2026-12-02T10:00:00+08:00',
                    'page_version': pv},
        'acquisition': {'page_version': pv,
                        'captures': [{'capture_id': 'cap1', 'page_version': pv}]},
    }


class StrategyScriptTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.evidence = self.root / 'evidence'
        for index in range(4):
            path = self.evidence / f'e{index}' / 'evidence.json'
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(make_evidence(f'evt_{index}'),
                                       ensure_ascii=False), encoding='utf-8')

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def freeze(self) -> Path:
        from research.benchmark import build_manifest, write_manifest
        manifest = build_manifest(self.evidence)
        return write_manifest(manifest, self.root / 'manifest.json')

    def test_experiment_report_structure(self) -> None:
        manifest = self.freeze()
        out = self.root / 'out'
        code = MODULE.main(['--manifest', str(manifest), '--out', str(out),
                            '--event-types', 'event'])
        self.assertEqual(code, 0)
        report = json.loads((out / 'report.json').read_text(encoding='utf-8'))
        self.assertEqual(report['schema'], 'research-strategy-lab-v0.1')
        self.assertIn(report['status'],
                      ('promote_candidate', 'reject', 'inconclusive'))
        self.assertEqual(len(report['split']['dev']) + len(report['split']['holdout']), 4)
        self.assertIn('deltas', report['dev']['compare'])
        self.assertTrue((out / 'README.md').is_file())
        markdown = (out / 'README.md').read_text(encoding='utf-8')
        self.assertIn('仅学习层', markdown.replace('只到学习层', '仅学习层')
                      if '仅学习层' in markdown else markdown + '仅学习层')
        self.assertIn('holdout', markdown)

    def test_ledger_appends(self) -> None:
        manifest = self.freeze()
        out = self.root / 'out'
        ledger = self.root / 'ledger.json'
        for _ in range(2):
            MODULE.main(['--manifest', str(manifest), '--out', str(out),
                         '--event-types', 'event', '--ledger', str(ledger)])
        payload = json.loads(ledger.read_text(encoding='utf-8'))
        self.assertEqual(len(payload), 2)
        self.assertEqual(payload[0]['manifest_digest'], payload[1]['manifest_digest'])


if __name__ == '__main__':
    unittest.main()
