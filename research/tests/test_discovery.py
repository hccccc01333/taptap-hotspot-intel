"""research.discovery 测试：离线来源发现与索引往返。"""
from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

from research.discovery import discover_sources
from research.knowledge import GameIndex, GameRecord, build_game_index, load_game_index
from research.model import ResearchLead
from research.planner import PlannerError, plan_with_template


def make_index() -> GameIndex:
    finals = GameRecord(
        name='THE FINALS', events=('evt_1', 'evt_2'),
        sources=('https://www.3dmgame.com/news/1.html',
                 'https://www.3dmgame.com/news/2.html'),
        first_seen='2026-10-01', last_seen='2026-10-20')
    other = GameRecord(name='无关游戏', events=('evt_9',),
                       sources=('https://example.com/9',), first_seen='', last_seen='')
    return GameIndex(created_at='2026-12-02', games=(finals, other), source_files=2)


class DiscoveryTests(unittest.TestCase):
    def test_finds_sources_for_known_game(self) -> None:
        lead = ResearchLead(lead_id='l1', title='《THE FINALS》第12赛季上线',
                            source_urls=())
        result = discover_sources(lead, make_index())
        self.assertEqual(result.method, 'knowledge_index')
        self.assertEqual(len(result.sources), 2)
        self.assertEqual(result.matched_games, ('THE FINALS',))
        self.assertTrue(result.sources[0].url.startswith('https://'))
        self.assertIn('不是联网检索', result.sources[0].note)

    def test_limit_is_respected(self) -> None:
        lead = ResearchLead(lead_id='l1', title='《THE FINALS》第12赛季')
        result = discover_sources(lead, make_index(), limit=1)
        self.assertEqual(len(result.sources), 1)
        self.assertTrue(any('limit=1' in note for note in result.notes))

    def test_unknown_game_returns_empty(self) -> None:
        lead = ResearchLead(lead_id='l1', title='《不存在的游戏》新闻')
        result = discover_sources(lead, make_index())
        self.assertEqual(result.sources, ())
        self.assertEqual(result.method, 'none')
        self.assertTrue(result.notes)

    def test_no_game_name_returns_empty(self) -> None:
        lead = ResearchLead(lead_id='l1', title='没有书名号的标题')
        result = discover_sources(lead, make_index())
        self.assertEqual(result.sources, ())
        self.assertIn('游戏名', result.notes[0])

    def test_case_insensitive_match(self) -> None:
        lead = ResearchLead(lead_id='l1', title='《The Finals》更新')
        result = discover_sources(lead, make_index())
        self.assertTrue(result.sources)

    def test_placeholder_domains_are_excluded(self) -> None:
        record = GameRecord(
            name='合成游戏', events=('e1',),
            sources=('https://fixture.local/x', 'https://example.com/y',
                     'https://real.example.net/z'),
            first_seen='', last_seen='')
        index = GameIndex(created_at='', games=(record,), source_files=1)
        lead = ResearchLead(lead_id='l1', title='《合成游戏》新闻')
        result = discover_sources(lead, index)
        self.assertEqual([item.url for item in result.sources],
                         ['https://real.example.net/z'])


class PlannerDiscoveryTests(unittest.TestCase):
    def test_planner_uses_index_when_no_urls(self) -> None:
        lead = ResearchLead(lead_id='l1', title='《THE FINALS》第12赛季')
        plan = plan_with_template(lead, index=make_index())
        self.assertTrue(plan.sources)
        self.assertTrue(all(item.url.startswith('https://') for item in plan.sources))

    def test_planner_without_index_still_raises(self) -> None:
        lead = ResearchLead(lead_id='l1', title='《THE FINALS》第12赛季')
        with self.assertRaises(PlannerError):
            plan_with_template(lead)

    def test_planner_reports_when_index_has_no_match(self) -> None:
        lead = ResearchLead(lead_id='l1', title='《不存在的游戏》新闻')
        with self.assertRaises(PlannerError):
            plan_with_template(lead, index=make_index())


class IndexLoadTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'index.json'
            path.write_text(json.dumps({
                'created_at': '2026-12-02', 'source_files': 3,
                'games': [{'name': 'THE FINALS', 'events': ['e1'],
                           'sources': ['https://a.com/1'],
                           'first_seen': '2026-10-01', 'last_seen': '2026-10-02'}],
            }, ensure_ascii=False), encoding='utf-8')
            index = load_game_index(path)
            self.assertEqual(len(index.games), 1)
            self.assertEqual(index.games[0].name, 'THE FINALS')
            self.assertEqual(index.source_files, 3)

    def test_invalid_file_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'bad.json'
            path.write_text('{not json', encoding='utf-8')
            with self.assertRaises(ValueError):
                load_game_index(path)


class SearchDiscoveryTests(unittest.TestCase):
    def _router(self, *, results=None, enabled=True):
        from acquisition.providers import ProviderRegistry, ToolRouter
        from acquisition.providers.fake import FakeProvider
        registry = ProviderRegistry()
        registry.register(FakeProvider(name='fake-search', enabled=enabled,
                                       reason='未配置',
                                       search_results=tuple(results or ())))
        return ToolRouter(registry)

    def test_search_results_become_sources(self) -> None:
        from research.discovery import discover_from_router
        lead = ResearchLead(lead_id='l1', title='海风灯塔活动')
        router = self._router(results=(
            {'title': '公告', 'url': 'https://a.com/1', 'snippet': 's'},
            {'title': '报道', 'url': 'https://b.com/2', 'snippet': 's'},
            {'title': '非法', 'url': 'http://insecure', 'snippet': 's'},
        ))
        result = discover_from_router(lead, router)
        self.assertEqual(result.method, 'provider_search')
        self.assertEqual([item.url for item in result.sources],
                         ['https://a.com/1', 'https://b.com/2'])
        self.assertTrue(all('候选' in item.note for item in result.sources))

    def test_search_failure_returns_no_sources(self) -> None:
        from research.discovery import discover_from_router
        lead = ResearchLead(lead_id='l1', title='海风灯塔活动')
        router = self._router(enabled=False)
        result = discover_from_router(lead, router)
        self.assertEqual(result.sources, ())
        self.assertIn('搜索失败', result.notes[0])

    def test_discover_any_prefers_index(self) -> None:
        from research.discovery import discover_any
        lead = ResearchLead(lead_id='l1', title='《THE FINALS》第12赛季')
        index = make_index()
        result = discover_any(lead, index=index, router=self._router(results=(
            {'title': 'x', 'url': 'https://c.com/3'},)))
        self.assertEqual(result.method, 'knowledge_index')

    def test_discover_any_falls_back_to_search(self) -> None:
        from research.discovery import discover_any
        lead = ResearchLead(lead_id='l1', title='没有书名号的热点')
        result = discover_any(lead, index=make_index(), router=self._router(results=(
            {'title': 'x', 'url': 'https://c.com/3'},)))
        self.assertEqual(result.method, 'provider_search')
        self.assertEqual([item.url for item in result.sources], ['https://c.com/3'])

    def test_planner_uses_router(self) -> None:
        lead = ResearchLead(lead_id='l1', title='海风灯塔活动')
        plan = plan_with_template(lead, router=self._router(results=(
            {'title': 'x', 'url': 'https://c.com/3'},)))
        self.assertEqual(len(plan.sources), 1)
        self.assertEqual(plan.sources[0].url, 'https://c.com/3')


if __name__ == '__main__':
    unittest.main()
