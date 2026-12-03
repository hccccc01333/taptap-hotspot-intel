# -*- coding: utf-8 -*-
"""Public player-discussion crawler (offline by default, provenance only).

Public discussions are biased samples of observable behaviour, never official
statements and never evidence that grants rights.  Evidence starts as
``unverified`` and must pass the deterministic verifier before it is promoted.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ops_eval.schemas import EvidenceRef

from .base_crawler import BaseCrawler, CrawlResult

COMMUNITY_SCOPE = (
    "适用性边界：来源为公开玩家讨论，仅作为舆情观察与公开事实溯源；"
    "样本有偏、观点非官方口径、不代表平台立场，也不授予任何权利。"
)


@dataclass(frozen=True)
class CommunityObservation:
    """A public discussion capture with an optional stable thread id."""
    thread_id: str
    crawl: CrawlResult

    def as_dict(self) -> dict[str, Any]:
        return {'thread_id': self.thread_id, 'crawl': self.crawl.as_dict()}


class CommunityCrawler(BaseCrawler):
    source_type = 'player_discussion'
    default_scope = COMMUNITY_SCOPE
    default_status = 'unverified'

    def collect_discussion(
        self, url: str, thread_id: str = '', **kwargs: Any
    ) -> CommunityObservation:
        return CommunityObservation(
            thread_id=thread_id,
            crawl=self.collect(url, scope=self.default_scope, **kwargs),
        )

    @staticmethod
    def to_case_kwargs(
        observation: CommunityObservation,
        case_id: str,
        *,
        title: str = '',
        summary: str = '',
        tags: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        crawl = observation.crawl
        evidence: EvidenceRef | None = crawl.evidence[0] if crawl.evidence else None
        return {
            'case_id': case_id,
            'event_id': observation.thread_id or 'community-observation',
            'title': title,
            'summary': summary or f'公开讨论溯源：{crawl.url}',
            'source_type': CommunityCrawler.source_type,
            'evidence': evidence,
            'tags': tags,
            'extra': {
                'provenance': dict(crawl.provenance),
                'read_range': dict(crawl.read_range),
                'content_sha256': crawl.content_sha256,
                'captured_at': crawl.captured_at,
            },
        }
