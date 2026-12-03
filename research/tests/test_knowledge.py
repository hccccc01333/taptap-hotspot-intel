"""research.knowledge 测试：游戏名抽取、去重与索引边界。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from research.knowledge import (
    build_game_index,
    collect_default_paths,
    collect_events,
    extract_games,
)


class ExtractTests(unittest.TestCase):
    def test_extracts_book_titles_in_order(self) -> None:
        names = extract_games('《鹅鸭杀》×《葫芦兄弟》联动官宣')
        self.assertEqual(names, ('鹅鸭杀', '葫芦兄弟'))

    def test_dedupes(self) -> None:
        self.assertEqual(extract_games('《A》《A》'), ('A',))

    def test_excludes_non_game_suffixes(self) -> None:
        names = extract_games('《2026年度活动公告》《奖励规则》')
        self.assertEqual(names, ())

    def test_empty(self) -> None:
        self.assertEqual(extract_games('没有书名号的标题'), ())
        self.assertEqual(extract_games(''), ())


class IndexTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, rel: str, payload: dict) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return path

    def test_builds_index_across_events(self) -> None:
        self.write('a/evidence.json', {'event': {
            'event_id': 'evt_a', 'title': '《THE FINALS》第12赛季上线',
            'url': 'https://a.com/1', 'published_at': '2026-10-20'}})
        self.write('b/evidence.json', {'event': {
            'event_id': 'evt_b', 'title': '《THE FINALS》反作弊争议',
            'url': 'https://a.com/2', 'published_at': '2026-10-22'}})
        index = build_game_index(collect_default_paths(self.root))
        record = index.find('THE FINALS')
        self.assertIsNotNone(record)
        self.assertEqual(record.events, ('evt_a', 'evt_b'))
        self.assertEqual(record.event_count, 2)
        self.assertEqual(record.first_seen, '2026-10-20')
        self.assertEqual(record.last_seen, '2026-10-22')

    def test_dedupes_same_event(self) -> None:
        self.write('a/evidence.json', {'event': {
            'event_id': 'evt_a', 'title': '《X》事件', 'url': 'https://a.com/1'}})
        self.write('b/evidence.json', {'event': {
            'event_id': 'evt_a', 'title': '《X》事件（更长标题）', 'url': 'https://a.com/1'}})
        index = build_game_index(collect_default_paths(self.root))
        record = index.find('X')
        self.assertEqual(record.events, ('evt_a',))

    def test_invalid_files_are_skipped(self) -> None:
        bad = self.root / 'bad' / 'evidence.json'
        bad.parent.mkdir(parents=True)
        bad.write_text('{not json', encoding='utf-8')
        self.write('a/evidence.json', {'event': {
            'event_id': 'evt_a', 'title': '《X》事件'}})
        index = build_game_index(collect_default_paths(self.root))
        self.assertEqual(len(index.games), 1)
        self.assertEqual(len(index.skipped), 1)

    def test_serialisation_and_note(self) -> None:
        self.write('a/evidence.json', {'event': {
            'event_id': 'evt_a', 'title': '《X》事件'}})
        index = build_game_index(collect_default_paths(self.root))
        payload = index.as_dict()
        self.assertEqual(payload['schema'], 'research-game-index-v0.1')
        self.assertEqual(payload['games'][0]['name'], 'X')
        self.assertIn('不代表关系', payload['note'])

    def test_collect_events_from_delivery_json(self) -> None:
        self.write('d/event/delivery.json', {'event': {
            'event_id': 'evt_d', 'title': '《Y》交付', 'url': 'https://a.com/3'}})
        events, skipped = collect_events(collect_default_paths(self.root))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['event_id'], 'evt_d')
        self.assertEqual(skipped, [])


if __name__ == '__main__':
    unittest.main()
