# -*- coding: utf-8 -*-
"""TapTap official developer-documentation crawler (offline by default).

The four official handbook URLs from the OpsEval spec are registered here.
Only short verbatim excerpts and provenance metadata are emitted; raw article
bodies are kept in memory for hashing/verification but never copied into a
deliverable, and no rights or official endorsement are claimed.
"""
from __future__ import annotations

from typing import Callable, Iterable

from ops_eval.schemas import G2, EvidenceRef, KnowledgeRecord

from .base_crawler import BaseCrawler, CrawlResult, FetchFn
from .utils import (
    SCOPE_DISCLAIMER,
    build_knowledge_record,
    date_only,
    utc_now_iso,
)

# Configurable base; the four registered paths are the spec's handbooks.
OFFICIAL_DOC_BASE = 'https://developer.taptap.cn/docs/'

OFFICIAL_HANDBOOK_PATHS = {
    'teaser_reserve': 'teaser/reserve-handbook',
    'events': 'events/events-handbook',
    'long_term': 'long-term/long-term-handbook',
    'advanced_community': 'advanced-guide/community/advanced',
}
OFFICIAL_HANDBOOK_URLS = tuple(
    OFFICIAL_DOC_BASE + path for path in OFFICIAL_HANDBOOK_PATHS.values()
)


def resolve_official_url(key: str, *, base_url: str = OFFICIAL_DOC_BASE) -> str:
    """Resolve a handbook key (or accept a full http(s) URL verbatim)."""
    if key.startswith('http://') or key.startswith('https://'):
        return key
    if key not in OFFICIAL_HANDBOOK_PATHS:
        raise KeyError(f'未知官方手册: {key}；可选 {tuple(OFFICIAL_HANDBOOK_PATHS)}')
    return base_url + OFFICIAL_HANDBOOK_PATHS[key]


class OfficialCrawler(BaseCrawler):
    """Collects developer-facing guides, never internal ops documentation."""

    source_type = 'official_document'
    default_scope = SCOPE_DISCLAIMER

    def __init__(
        self,
        fetch_fn: FetchFn | None = None,
        *,
        base_url: str = OFFICIAL_DOC_BASE,
        clock: Callable[[], str] = utc_now_iso,
        hash_fn: Callable[[str], str] | None = None,
    ) -> None:
        if hash_fn is None:
            super().__init__(fetch_fn, clock=clock)
        else:
            super().__init__(fetch_fn, clock=clock, hash_fn=hash_fn)
        self.base_url = base_url

    def collect_official(
        self,
        handbook_key: str,
        *,
        keywords: Iterable[str] = (),
        max_quotes: int = 5,
        max_chars: int = 240,
    ) -> CrawlResult:
        url = resolve_official_url(handbook_key, base_url=self.base_url)
        return self.collect(
            url, keywords=keywords, scope=self.default_scope,
            max_quotes=max_quotes, max_chars=max_chars,
            valid_from=date_only(self._clock()),
        )

    def collect_all_official_handbooks(
        self, *, keywords: Iterable[str] = (), max_chars: int = 240
    ) -> tuple[CrawlResult, ...]:
        results = []
        for key in OFFICIAL_HANDBOOK_PATHS:
            results.append(self.collect_official(
                key, keywords=keywords, max_chars=max_chars))
        return tuple(results)

    def to_record(
        self,
        result: CrawlResult,
        index: int,
        record_id: str,
        kb: str,
        *,
        note: str = '官方开发者指南公开片段（仅供溯源）',
        rules: Iterable[str] = (),
        version: str = 'v1',
        evidence_grade: str = G2,
    ) -> KnowledgeRecord:
        """Turn one excerpt into a record WITHOUT embedding the raw body."""
        if index >= len(result.evidence):
            raise IndexError('excerpt index out of range')
        evidence: EvidenceRef = result.evidence[index]
        content = f'{note}｜逐字片段：{evidence.quote}'
        return build_knowledge_record(
            record_id, kb, content, evidence,
            rules=rules, version=version, evidence_grade=evidence_grade,
        )
