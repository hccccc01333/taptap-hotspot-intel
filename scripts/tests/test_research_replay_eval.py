"""回放评测脚本测试：去重、跳过与报告结构（离线）。"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    'research_replay_eval', ROOT / 'scripts' / 'research_replay_eval.py')
MODULE = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(MODULE)

PAGE_VERSION = 'sha256:' + 'a' * 64


def make_evidence(event_id: str, body: str) -> dict:
    return {
        'event': {'event_id': event_id,
                  'url': f'https://www.taptap.cn/moment/{event_id}',
                  'title': f'事件 {event_id}', 'source': '测试样本',
                  'published_at': '2026-12-02T10:00:00+08:00'},
        'article': {'title': f'事件 {event_id}', 'body': body,
                    'url': f'https://www.taptap.cn/moment/{event_id}',
                    'fetched_at': '2026-12-02T10:00:05+08:00',
                    'page_version': PAGE_VERSION},
        'acquisition': {'page_version': PAGE_VERSION, 'body_sha256': 'b' * 64,
                        'captures': [{'capture_id': 'cap1', 'page_version': PAGE_VERSION,
                                      'region': 'article', 'extraction': 'dom',
                                      'source_url': f'https://www.taptap.cn/moment/{event_id}',
                                      'verified': False}]},
    }


LONG_BODY = (
    '本次活动由虚拟工作室「海风社」官方公布，将于2026年12月10日正式开启，持续至2026年12月31日。\n'
    '活动期间，玩家可以前往游戏内活动页参与「点亮灯塔」任务，每日完成一次任务即可获得一枚虚拟徽章，'
    '集齐五枚徽章可兑换限定头像框。\n'
    '官方提示：活动奖励领取需要绑定账号，未绑定账号的玩家无法领取；'
    '活动页面在每日23:00至次日01:00进行维护，维护期间无法参与。\n'
    '本次活动为虚构示例，仅用于验证研究流程，不代表任何真实游戏或平台的活动安排。')


class CollectTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, folder: str, payload: dict) -> Path:
        path = self.dir / folder / 'evidence.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return path

    def test_dedupe_keeps_longest_body(self) -> None:
        self.write('a1', make_evidence('evt_a', LONG_BODY[:220]))
        self.write('a2', make_evidence('evt_a', LONG_BODY))
        events, errors, skipped = MODULE.collect_events(
            MODULE.find_evidence([self.dir]))
        self.assertEqual(len(events), 1)
        self.assertEqual(len(events[0][0].body), len(LONG_BODY))
        self.assertEqual(errors, [])
        self.assertEqual(skipped, [])

    def test_short_body_is_skipped_not_error(self) -> None:
        self.write('short', make_evidence('evt_short', '太短了。'))
        events, errors, skipped = MODULE.collect_events(
            MODULE.find_evidence([self.dir]))
        self.assertEqual(events, [])
        self.assertEqual(errors, [])
        self.assertEqual(len(skipped), 1)

    def test_invalid_evidence_is_error(self) -> None:
        path = self.dir / 'bad' / 'evidence.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{not json', encoding='utf-8')
        events, errors, skipped = MODULE.collect_events(
            MODULE.find_evidence([self.dir]))
        self.assertEqual(events, [])
        self.assertEqual(len(errors), 1)


class ReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        folder = self.root / 'replay' / 'evt_a'
        folder.mkdir(parents=True, exist_ok=True)
        (folder / 'evidence.json').write_text(
            json.dumps(make_evidence('evt_a', LONG_BODY), ensure_ascii=False),
            encoding='utf-8')

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_main_writes_report(self) -> None:
        out = self.root / 'out'
        code = MODULE.main(['--replay-dir', str(self.root / 'replay'),
                           '--out', str(out), '--event-types', 'event,patch'])
        self.assertEqual(code, 0)
        report = json.loads((out / 'report.json').read_text(encoding='utf-8'))
        self.assertEqual(report['unique_events'], 1)
        self.assertEqual(report['summary']['runs'], 2)
        self.assertEqual(len(report['runs']), 2)
        self.assertEqual(set(report['event_types']), {'event', 'patch'})
        self.assertTrue((out / 'README.md').is_file())
        markdown = (out / 'README.md').read_text(encoding='utf-8')
        self.assertIn('未重新访问站点', markdown)
        self.assertIn('召回级', markdown)

    def test_run_one_records_quote_support(self) -> None:
        event = MODULE.load_replay_event(
            self.root / 'replay' / 'evt_a' / 'evidence.json')
        row = MODULE.run_one(event, Path('fixture'), 'event')
        self.assertEqual(row['event_id'], 'evt_a')
        self.assertEqual(row['quotes_in_body'], row['facts_verified'])
        self.assertLessEqual(row['coverage']['covered'], row['coverage']['required'])


if __name__ == '__main__':
    unittest.main()
