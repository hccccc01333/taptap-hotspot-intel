# -*- coding: utf-8 -*-
"""Offline-first base crawler for public TapTap-related pages.

Network access is **opt-in**: a fetch function must be injected explicitly.
With no injected fetcher the crawler raises ``NetworkDisabledError`` and never
contacts the network, so importing or constructing a crawler is always safe.

A capture keeps the raw body only in memory (``CapturedDocument``); the
deliverable (``CrawlResult``) deliberately contains just short verbatim
excerpts plus provenance metadata — never the raw article body.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from ops_eval.schemas import EvidenceRef

from .utils import (
    PROVENANCE_ONLY,
    RIGHTS_NOTE,
    SCOPE_DISCLAIMER,
    Excerpt,
    extract_verbatim_quotes,
    read_range,
    sha256_text,
    utc_now_iso,
)

FetchFn = Callable[[str], str]


class NetworkDisabledError(RuntimeError):
    """Raised when a crawl is attempted without an injected fetch function."""


def requests_fetcher(timeout: float = 15.0) -> FetchFn:
    """Opt-in network fetcher; ``requests`` is imported lazily.

    The caller must explicitly build this and pass it to a crawler.  Nothing
    in the knowledge layer calls it automatically.
    """
    def _fetch(url: str) -> str:
        import requests  # lazy: offline use never needs this dependency
        response = requests.get(
            url, timeout=timeout,
            headers={'User-Agent': 'OpsEval-knowledge/0.1 (public-doc provenance)'},
        )
        response.raise_for_status()
        return response.text
    return _fetch


@dataclass(frozen=True)
class CapturedDocument:
    """Transient in-memory capture.  Never serialised into a deliverable."""
    url: str
    body: str
    captured_at: str
    content_sha256: str
    read_range: dict[str, Any] = field(default_factory=dict)
    excerpts: tuple[Excerpt, ...] = ()


@dataclass(frozen=True)
class CrawlResult:
    """Deliverable: verbatim excerpts + provenance, NO raw article body."""
    source_type: str
    url: str
    scope: str
    captured_at: str
    content_sha256: str
    read_range: dict[str, Any]
    evidence: tuple[EvidenceRef, ...]
    provenance: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            'source_type': self.source_type,
            'url': self.url,
            'scope': self.scope,
            'captured_at': self.captured_at,
            'content_sha256': self.content_sha256,
            'read_range': dict(self.read_range),
            'evidence': [e.as_dict() for e in self.evidence],
            'provenance': dict(self.provenance),
        }

    def assert_no_raw_body(self, body: str) -> bool:
        """Check that no full captured body leaked into this deliverable."""
        return bool(body) and body not in repr(self.as_dict())


class BaseCrawler:
    """Shared capture/discipline logic.  Subclasses set source_type/scope."""

    source_type: str = 'public_web_page'
    default_scope: str = SCOPE_DISCLAIMER
    default_status: str = 'unverified'

    def __init__(
        self,
        fetch_fn: FetchFn | None = None,
        *,
        clock: Callable[[], str] = utc_now_iso,
        hash_fn: Callable[[str], str] = sha256_text,
    ) -> None:
        # Passing a fetch_fn is the explicit opt-in; default stays offline.
        self.fetch_fn = fetch_fn
        self._clock = clock
        self._hash_fn = hash_fn

    @property
    def online(self) -> bool:
        return self.fetch_fn is not None

    def _fetch(self, url: str) -> str:
        if self.fetch_fn is None:
            raise NetworkDisabledError(
                '网络默认关闭：请显式注入 fetch_fn（例如 requests_fetcher()）后再采集。'
            )
        body = self.fetch_fn(url)
        if not isinstance(body, str):
            raise TypeError('fetch_fn 必须返回文本正文')
        return body

    def capture(
        self,
        url: str,
        *,
        keywords: Iterable[str] = (),
        max_quotes: int = 5,
        max_chars: int = 240,
    ) -> CapturedDocument:
        body = self._fetch(url)
        excerpts = extract_verbatim_quotes(
            body, keywords, max_quotes=max_quotes, max_chars=max_chars)
        return CapturedDocument(
            url=url,
            body=body,
            captured_at=self._clock(),
            content_sha256=self._hash_fn(body),
            read_range=read_range(excerpts, len(body)),
            excerpts=tuple(excerpts),
        )

    def to_evidence(
        self,
        captured: CapturedDocument,
        excerpt: Excerpt,
        *,
        scope: str | None = None,
        valid_from: str | None = None,
        valid_until: str | None = None,
    ) -> EvidenceRef:
        """Build an EvidenceRef; verification is a separate, later step."""
        return EvidenceRef(
            source_type=self.source_type,
            source_url=captured.url,
            quote=excerpt.quote,
            scope=scope or self.default_scope,
            valid_from=valid_from,
            valid_until=valid_until,
            evidence_status=self.default_status,
            content_sha256=captured.content_sha256,
            captured_at=captured.captured_at,
        )

    def collect(
        self,
        url: str,
        *,
        keywords: Iterable[str] = (),
        scope: str | None = None,
        max_quotes: int = 5,
        max_chars: int = 240,
        valid_from: str | None = None,
        valid_until: str | None = None,
    ) -> CrawlResult:
        captured = self.capture(
            url, keywords=keywords, max_quotes=max_quotes, max_chars=max_chars)
        evidence = tuple(
            self.to_evidence(
                captured, ex, scope=scope,
                valid_from=valid_from, valid_until=valid_until)
            for ex in captured.excerpts
        )
        return CrawlResult(
            source_type=self.source_type,
            url=captured.url,
            scope=scope or self.default_scope,
            captured_at=captured.captured_at,
            content_sha256=captured.content_sha256,
            read_range=captured.read_range,
            evidence=evidence,
            provenance={
                'source_type': self.source_type,
                'scope': scope or self.default_scope,
                'provenance_note': PROVENANCE_ONLY,
                'rights_note': RIGHTS_NOTE,
                'read_range': dict(captured.read_range),
                'excerpt_count': len(evidence),
                'captured_at': captured.captured_at,
                'content_sha256': captured.content_sha256,
            },
        )
