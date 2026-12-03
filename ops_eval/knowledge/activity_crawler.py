# -*- coding: utf-8 -*-
"""Historical activity-page crawler (offline by default, provenance only).

Historical public activity pages are useful facts about *what was publicly
announced*, not a current ops manual, not a live entitlement, and not a rights
grant.  Evidence starts as ``unverified``; verification happens elsewhere.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ops_eval.schemas import EvidenceRef

from .base_crawler import BaseCrawler, CrawlResult

ACTIVITY_SCOPE = (
    "适用性边界：来源为历史活动公开页面，仅说明当时对外公开的活动形态与事实；"
    "不代表活动仍在运行、不构成内部排期或运营手册，也不授予任何权利。"
)


@dataclass(frozen=True)
class ActivityObservation:
    """A historical activity capture grouped under a stable event id."""
    event_id: str
    crawl: CrawlResult

    def as_dict(self) -> dict[str, Any]:
        return {'event_id': self.event_id, 'crawl': self.crawl.as_dict()}


class ActivityCrawler(BaseCrawler):
    source_type = 'historical_case'
    default_scope = ACTIVITY_SCOPE
    default_status = 'unverified'

    def collect_activity(
        self, url: str, event_id: str, **kwargs: Any
    ) -> ActivityObservation:
        if not event_id:
            raise ValueError('event_id 不能为空')
        return ActivityObservation(
            event_id=event_id,
            crawl=self.collect(url, scope=self.default_scope, **kwargs),
        )

    @staticmethod
    def to_case_kwargs(
        observation: ActivityObservation,
        case_id: str,
        *,
        title: str = '',
        summary: str = '',
        tags: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """Shape a capture for ``CaseLibrary.add`` (no raw body included)."""
        crawl = observation.crawl
        evidence: EvidenceRef | None = crawl.evidence[0] if crawl.evidence else None
        return {
            'case_id': case_id,
            'event_id': observation.event_id,
            'title': title,
            'summary': summary or f'历史活动公开页面溯源：{crawl.url}',
            'source_type': ActivityCrawler.source_type,
            'evidence': evidence,
            'tags': tags,
            'extra': {
                'provenance': dict(crawl.provenance),
                'read_range': dict(crawl.read_range),
                'content_sha256': crawl.content_sha256,
                'captured_at': crawl.captured_at,
            },
        }
