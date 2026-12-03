"""上下文选择对照脚本测试：结构、压缩率与只读边界（离线）。"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    'research_context_eval', ROOT / 'scripts' / 'research_context_eval.py')
MODULE = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(MODULE)

PAGE_VERSION = 'sha256:' + 'd' * 64
BODY = (
    '海风灯塔主题活动公告（合成）。\n'
    '本次活动由虚拟工作室「海风社」官方公布，将于2026年12月10日正式开启，持续至2026年12月31日。\n'
    '活动期间，玩家可以前往游戏内活动页参与「点亮灯塔」任务，每日完成一次任务即可获得一枚虚拟徽章，'
    '集齐五枚徽章可兑换限定头像框。\n'
    '官方提示：活动奖励领取需要绑定账号，未绑定账号的玩家无法领取。\n'
    '本次活动为虚构示例，仅用于验证研究流程，不代表任何真实游戏或平台的活动安排。')


def make_evidence(event_id: str, body: str = BODY) -> dict:
    return {
        'event': {'event_id': event_id,
                  'url': f'https://www.taptap.cn/moment/{event_id}',
                  'title': f'活动公告 {event_id}', 'source': '测试样本',
                  'published_at': '2026-12-02T10:00:00+08:00'},
        'article': {'title': f'活动公告 {event_id}', 'body': body,
                    'url': f'https://www.taptap.cn/moment/{event_id}',
                    'fetched_at': '2026-12-02T10:00:05+08:00',
                    'page_version': PAGE_VERSION},
        'acquisition': {'page_version': PAGE_VERSION,
                        'captures': [{'capture_id': 'cap1', 'page_version': PAGE_VERSION}]},
    }


class ContextEvalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.evidence = self.root / 'evidence'

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, folder: str, payload: dict) -> Path:
        path = self.evidence / folder / 'evidence.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return path

    def test_collect_dedupes(self) -> None:
        self.write('a1', make_evidence('evt_a'))
        self.write('a2', make_evidence('evt_a', BODY + '追加说明。'))
        events, skipped = MODULE.collect_events(MODULE.find_evidence(self.evidence))
        self.assertEqual([item[0].event_id for item in events], ['evt_a'])
        self.assertEqual(skipped, [])

    def test_run_one_reports_compression(self) -> None:
        path = self.write('a1', make_evidence('evt_a'))
        event = MODULE.load_replay_event(path)
        row = MODULE.run_one(event, path, budget_chars=400)
        self.assertEqual(row['event_id'], 'evt_a')
        self.assertGreater(row['full_chars'], 0)
        self.assertLessEqual(row['selected_chars'], row['full_chars'])
        self.assertLess(row['compression_ratio'], 1.0)
        self.assertTrue(row['covered_questions'])

    def test_main_writes_report(self) -> None:
        self.write('a1', make_evidence('evt_a'))
        out = self.root / 'out'
        code = MODULE.main(['--replay-dir', str(self.evidence),
                            '--out', str(out), '--budget-chars', '400'])
        self.assertEqual(code, 0)
        report = json.loads((out / 'report.json').read_text(encoding='utf-8'))
        self.assertEqual(report['unique_events'], 1)
        self.assertEqual(report['summary']['runs'], 1)
        self.assertIn('mean_compression_ratio', report['summary'])
        markdown = (out / 'README.md').read_text(encoding='utf-8')
        self.assertIn('未调用模型', markdown)
        self.assertIn('不声明上下文工程带来业务提升', markdown)


if __name__ == '__main__':
    unittest.main()
