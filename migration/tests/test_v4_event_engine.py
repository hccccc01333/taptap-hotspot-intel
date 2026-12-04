"""V4 事件引擎接线测试（临时目录）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from migration.v4_event_engine import collect_observations, run


def write_pack(root: Path, name: str, *, title: str, body: str, shadow: bool = False):
    folder = root / (('shadow' if shadow else 'live') + '/' + name + '/pack')
    event_dir = folder / name
    event_dir.mkdir(parents=True)
    (folder / 'summary.json').write_text('{"events": []}', encoding='utf-8')
    (event_dir / 'evidence.json').write_text(json.dumps({
        'event': {'event_id': name, 'title': title,
                  'url': f'https://example.com/{name}', 'published_at': '2026-12-01'},
        'article': {'body': body, 'url': f'https://example.com/{name}'},
    }), encoding='utf-8')
    return folder


class CollectTests(unittest.TestCase):
    def test_collects_real_pack_and_skips_shadow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_pack(root, 'a', title='《明日方舟》新活动上线',
                       body='《明日方舟》新活动将于12月5日上线。' * 5)
            write_pack(root, 'b', title='影子', body='x' * 100, shadow=True)
            rows = collect_observations(root)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['title'], '《明日方舟》新活动上线')

    def test_empty_root(self) -> None:
        self.assertEqual(collect_observations(Path('no/such')), [])


class RunTests(unittest.TestCase):
    def test_run_writes_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'packs'
            out = Path(tmp) / 'out'
            write_pack(root, 'a', title='《明日方舟》新活动上线',
                       body='《明日方舟》新活动将于12月5日上线。' * 5)
            summary = run(root, out)
            files = {item.name for item in out.iterdir()}
        self.assertEqual(summary['observations'], 1)
        self.assertTrue({'timeline.json', 'report.md'} & files)

    def test_empty_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            summary = run(Path(tmp), Path(tmp) / 'out')
        self.assertEqual(summary['observations'], 0)


if __name__ == '__main__':
    unittest.main()
