"""来源发现（离线版）：从历史事件索引里为该线索找候选来源。

**它不是互联网搜索。** 本环境没有可直连的公网，也没有 search 通道；这里做的是
「历史库里同游戏的事件 URL 复用」：

- 从线索标题/游戏名提取《》名称；
- 在 :class:`research.knowledge.GameIndex` 里找同系列记录（大小写无关、允许共同前缀）；
- 把这些记录出现过的来源 URL 作为候选，去重后限量返回。

边界：
- 只覆盖历史库出现过的游戏；新游戏线索发现不到任何来源；
- 历史 URL 可能已经失效或内容变化，发现不等于可用，仍需真实取证与核验；
- 结果带 ``method='knowledge_index'``，与真正的 search 区分，不冒充联网检索。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence
from urllib.parse import urlsplit

from .knowledge import GameIndex, extract_games, same_series
from .model import CandidateSource, ResearchLead

DISCOVERY_SCHEMA = 'research-discovery-v0.1'

#: 合成/占位域名：历史索引里混有测试样本，发现来源时必须排除，不能当作真实来源。
_BLOCKED_HOSTS = ('fixture.local', 'example.com', 'example.org', 'localhost',
                  '127.0.0.1', '0.0.0.0')


def _usable_url(url: str) -> bool:
    host = (urlsplit(url).hostname or '').lower()
    if not host:
        return False
    if host in _BLOCKED_HOSTS or host.endswith('.local'):
        return False
    return True


@dataclass(frozen=True)
class DiscoveryResult:
    sources: tuple[CandidateSource, ...]
    method: str
    notes: tuple[str, ...] = ()
    matched_games: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {'schema': DISCOVERY_SCHEMA, 'method': self.method,
                'matched_games': list(self.matched_games),
                'sources': [item.as_dict() for item in self.sources],
                'notes': list(self.notes)}


def _lead_games(lead: ResearchLead) -> tuple[str, ...]:
    names: list[str] = []
    for candidate in (lead.game, lead.title, lead.description):
        for name in extract_games(candidate or '', use_seed=True):
            if name not in names:
                names.append(name)
    # lead.game 可能不带书名号，单独补一个。
    if lead.game and lead.game.strip() and lead.game.strip() not in names:
        names.append(lead.game.strip())
    return tuple(names)


def discover_sources(lead: ResearchLead, index: GameIndex, *,
                     limit: int = 3) -> DiscoveryResult:
    """从历史索引里找候选来源；找不到时返回空结果与说明。"""
    if not isinstance(lead, ResearchLead):
        raise TypeError('lead 必须是 ResearchLead')
    if not isinstance(index, GameIndex):
        raise TypeError('index 必须是 GameIndex')
    if limit <= 0:
        raise ValueError('limit 必须为正整数')

    names = _lead_games(lead)
    if not names:
        return DiscoveryResult((), 'none',
                               ('线索没有可识别的游戏名，无法从历史索引发现来源',))
    matched: list[str] = []
    urls: list[str] = []
    for record in index.games:
        if any(same_series(record.name, name) for name in names):
            matched.append(record.name)
            for url in record.sources:
                if url and url not in urls:
                    urls.append(url)
    if not matched:
        return DiscoveryResult((), 'none',
                               (f'历史索引里没有与 {", ".join(names)} 同系列的游戏',))
    sources: list[CandidateSource] = []
    for url in urls:
        if len(sources) >= limit:
            break
        if not _usable_url(url):
            continue
        host = (urlsplit(url).hostname or '').lower()
        sources.append(CandidateSource(
            source_id=f'src{len(sources) + 1}', url=url, role='unknown',
            label=host, allowed_hosts=(host,),
            note='来自历史事件索引的来源复用；不是联网检索结果'))
    notes = ['来源来自历史事件索引复用，可能已失效；仍需真实取证与核验']
    if len(urls) > limit:
        notes.append(f'另有 {len(urls) - limit} 个历史来源未纳入（limit={limit}）')
    if not sources:
        notes.append('历史来源均为合成/占位域名，已全部排除')
    return DiscoveryResult(tuple(sources), 'knowledge_index', tuple(notes),
                           tuple(matched))


def discover_from_router(lead: ResearchLead, router: Any, *,
                         limit: int = 3) -> DiscoveryResult:
    """用 provider 搜索为该线索找候选来源（L1/L2 的搜索入口）。

    只把搜索返回的 ``https://`` 候选转成来源；**搜索结果不是证据**，仍需逐条抓取、
    核验后才能进入研究产出。搜索失败时返回空结果与原因，不编造 URL。
    """
    if not isinstance(lead, ResearchLead):
        raise TypeError('lead 必须是 ResearchLead')
    if limit <= 0:
        raise ValueError('limit 必须为正整数')
    query = _search_query(lead)
    call = router.search(query, limit=max(limit * 2, limit))
    if not call.ok:
        return DiscoveryResult((), 'provider_search',
                               (f'搜索失败：{call.reason}',))
    sources: list[CandidateSource] = []
    for item in call.candidates:
        url = str(item.get('url') or '')
        if not _usable_url(url):
            continue
        host = (urlsplit(url).hostname or '').lower()
        sources.append(CandidateSource(
            source_id=f'src{len(sources) + 1}', url=url, role='unknown',
            label=str(item.get('title') or host)[:80], allowed_hosts=(host,),
            note='来自 provider 搜索的候选；需抓取与独立核验'))
        if len(sources) >= limit:
            break
    notes = [f'来自 provider 搜索（{call.provider}）；候选不是证据，需抓取与核验']
    if not sources:
        notes.append('搜索结果中没有可用的 https 候选')
    return DiscoveryResult(tuple(sources), 'provider_search', tuple(notes))


def _search_query(lead: ResearchLead) -> str:
    title = str(lead.title or '').strip()
    game = str(lead.game or '').strip()
    if game and game not in title:
        return f'{game} {title}'.strip()[:120]
    return title[:120]


def discover_any(lead: ResearchLead, *, index: Any = None, router: Any = None,
                 limit: int = 3) -> DiscoveryResult:
    """按「历史索引 → 搜索」顺序发现来源；两者都没有时返回空结果。"""
    if index is not None:
        result = discover_sources(lead, index, limit=limit)
        if result.sources:
            return result
    if router is not None:
        return discover_from_router(lead, router, limit=limit)
    return DiscoveryResult((), 'none', ('没有可用的来源发现方式（未提供索引或搜索）',))


__all__ = ['DISCOVERY_SCHEMA', 'DiscoveryResult', 'discover_any',
           'discover_from_router', 'discover_sources']
