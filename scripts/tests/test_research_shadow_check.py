"""影子隔离检查测试：快照差异与端到端隔离（离线）。"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    'research_shadow_check', ROOT / 'scripts' / 'research_shadow_check.py')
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
    # page_version 必须是合法十六进制哈希：build_event_pack 会走
    # context.engine.browser_page_version 校验。
    pv = 'sha256:' + 'a' * 64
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


class SnapshotTests(unittest.TestCase):
    def test_snapshot_and_diff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'a.txt').write_text('a', encoding='utf-8')
            before = MODULE.snapshot(root)
            (root / 'a.txt').write_text('ab', encoding='utf-8')
            (root / 'b.txt').write_text('b', encoding='utf-8')
            after = MODULE.snapshot(root)
            diff = MODULE.diff_snapshots(before, after)
            self.assertEqual(diff['added'], ['b.txt'])
            self.assertEqual(diff['changed'], ['a.txt'])
            self.assertEqual(diff['removed'], [])

    def test_snapshot_missing_dir_is_empty(self) -> None:
        self.assertEqual(MODULE.snapshot(Path('/definitely/not/here')), {})


class ShadowCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.evidence = self.root / 'evidence'
        path = self.evidence / 'e1' / 'evidence.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(make_evidence('evt_a'), ensure_ascii=False),
                        encoding='utf-8')
        self.guard = self.root / 'guard'
        self.guard.mkdir()
        (self.guard / 'keep.txt').write_text('keep', encoding='utf-8')

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_isolation_passes_and_leaves_guard_untouched(self) -> None:
        out = self.root / 'out'
        code = MODULE.main(['--evidence-dir', str(self.evidence),
                            '--out', str(out), '--guards', str(self.guard),
                            '--limit', '1'])
        self.assertEqual(code, 0)
        report = json.loads((out / 'shadow-check.json').read_text(encoding='utf-8'))
        self.assertTrue(report['isolation_ok'])
        self.assertEqual(report['changed_total'], 0)
        self.assertGreater(report['produced']['pipeline_files'], 0)
        self.assertEqual((self.guard / 'keep.txt').read_text(encoding='utf-8'), 'keep')

    def test_markdown_contains_scope(self) -> None:
        out = self.root / 'out2'
        MODULE.main(['--evidence-dir', str(self.evidence), '--out', str(out),
                     '--guards', str(self.guard), '--limit', '1'])
        markdown = (out / 'README.md').read_text(encoding='utf-8')
        self.assertIn('不启动 V3 生产链路', markdown)
        self.assertIn('隔离结论', markdown)


if __name__ == '__main__':
    unittest.main()
