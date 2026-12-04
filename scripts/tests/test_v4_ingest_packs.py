"""研究包入库脚本测试（离线，不写真实库）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from scripts.v4_ingest_packs import discover_packs, ingest_all


def make_pack(root: Path, name: str) -> Path:
    pack = root / name
    pack.mkdir(parents=True)
    (pack / 'summary.json').write_text(json.dumps({'events': []}), encoding='utf-8')
    event = pack / 'event-a'
    event.mkdir()
    (event / 'evidence.json').write_text('{}', encoding='utf-8')
    return pack


class DiscoverTests(unittest.TestCase):
    def test_finds_packs_and_excludes_shadow_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            live = make_pack(root, 'live/event-a/pack')
            make_pack(root, 'shadow/event-b/pack')
            make_pack(root, 'bench/event-c/pack')
            packs = discover_packs(root)
            self.assertEqual(packs, [live])
            all_packs = discover_packs(root, include_shadow=True)
            self.assertEqual(len(all_packs), 3)

    def test_missing_root_is_empty(self) -> None:
        self.assertEqual(discover_packs(Path('no/such/dir')), [])


class IngestAllTests(unittest.TestCase):
    def test_aggregates_created_and_skips(self) -> None:
        calls = []

        def fake_ingest(pack, db):
            calls.append(str(pack))
            if 'bad' in str(pack):
                raise RuntimeError('bad pack')
            if 'same' in str(pack):
                return {'events': 0, 'versions': 0, 'facts': 0, 'cards': 0}
            return {'events': 1, 'versions': 1, 'facts': 3, 'cards': 1}

        packs = [Path('a'), Path('same'), Path('bad')]
        report = ingest_all(packs, 'unused.sqlite', ingest=fake_ingest)
        self.assertEqual(report['summary']['packs'], 3)
        self.assertEqual(report['summary']['events'], 1)
        self.assertEqual(report['summary']['facts'], 3)
        self.assertEqual(report['summary']['skipped'], 1)
        self.assertEqual(report['summary']['failed'], 1)
        self.assertEqual(len(calls), 3)

    def test_does_not_swallow_bad_pack_and_keeps_status(self) -> None:
        def fake_ingest(pack, db):
            raise ValueError('boom')

        report = ingest_all([Path('x')], 'db', ingest=fake_ingest)
        self.assertEqual(report['packs'][0]['status'], 'failed')
        self.assertIn('boom', report['packs'][0]['error'])


if __name__ == '__main__':
    unittest.main()
