"""扩展策略对照脚本测试（离线）。"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    'research_expand_policy_eval', ROOT / 'scripts' / 'research_expand_policy_eval.py')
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
    pv = 'sha256:' + 'h' * 64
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


class PolicyEvalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.evidence = self.root / 'evidence'
        for index in range(2):
            path = self.evidence / f'e{index}' / 'evidence.json'
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(make_evidence(f'evt_{index}'),
                                       ensure_ascii=False), encoding='utf-8')

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_report_structure_and_policy_consistency(self) -> None:
        from research.benchmark import build_manifest, write_manifest
        manifest = write_manifest(build_manifest(self.evidence),
                                  self.root / 'manifest.json')
        out = self.root / 'out'
        code = MODULE.main(['--manifest', str(manifest), '--out', str(out),
                            '--event-types', 'event,controversy'])
        self.assertEqual(code, 0)
        report = json.loads((out / 'report.json').read_text(encoding='utf-8'))
        self.assertEqual(report['summary']['runs'], 4)
        self.assertEqual(len(report['by_event_type']), 2)
        # event 类型下 tuned 与 all 必须一致。
        event_row = next(row for row in report['by_event_type']
                         if row['event_type'] == 'event')
        self.assertEqual(event_row['tuned'], event_row['all'])
        # controversy 类型下 tuned 与 none 必须一致。
        controversy_row = next(row for row in report['by_event_type']
                               if row['event_type'] == 'controversy')
        self.assertEqual(controversy_row['tuned'], controversy_row['none'])
        markdown = (out / 'README.md').read_text(encoding='utf-8')
        self.assertIn('不是提升', markdown)


if __name__ == '__main__':
    unittest.main()
