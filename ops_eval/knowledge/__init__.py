# -*- coding: utf-8 -*-
"""OpsEval knowledge layer.

Developer-facing public guides and public pages are collected as *provenance*
only: short verbatim excerpts with source URL, capture time, content SHA-256,
actual read range, scope, validity and evidence grade.  They grant no rights
and are not internal TapTap operations manuals.  Network access is opt-in;
verification is deterministic and never based on model output.
"""
from __future__ import annotations

SCHEMA = 'opseval-knowledge-v0.1'

from .utils import (  # noqa: E402
    PROVENANCE_ONLY,
    RIGHTS_NOTE,
    SCOPE_DISCLAIMER,
    Excerpt,
    build_knowledge_record,
    entity_tokens,
    extract_verbatim_quotes,
    fingerprint,
    is_verbatim,
    next_version,
    read_range,
    sha256_text,
)
from .base_crawler import (  # noqa: E402
    BaseCrawler,
    CapturedDocument,
    CrawlResult,
    NetworkDisabledError,
    requests_fetcher,
)
from .official_crawler import (  # noqa: E402
    OFFICIAL_DOC_BASE,
    OFFICIAL_HANDBOOK_PATHS,
    OFFICIAL_HANDBOOK_URLS,
    OfficialCrawler,
    resolve_official_url,
)
from .activity_crawler import ActivityCrawler, ActivityObservation  # noqa: E402
from .community_crawler import CommunityCrawler, CommunityObservation  # noqa: E402
from .rule_extractor import (  # noqa: E402
    RULE_TYPES,
    RULE_TEMPLATES,
    RuleExtractionClient,
    RuleExtractor,
    RuleTemplate,
)
from .evidence_verifier import (  # noqa: E402
    STALE,
    UNVERIFIED,
    VERIFIED,
    EvidenceVerifier,
    VerificationResult,
)
from .case_library import CaseLibrary, HistoricalCase  # noqa: E402
from .knowledge_graph import GraphNode, KnowledgeGraph  # noqa: E402
from .version_manager import VersionChange, VersionManager  # noqa: E402

__all__ = [
    'SCHEMA',
    'SCOPE_DISCLAIMER', 'PROVENANCE_ONLY', 'RIGHTS_NOTE',
    'Excerpt', 'build_knowledge_record', 'entity_tokens',
    'extract_verbatim_quotes', 'fingerprint', 'is_verbatim',
    'next_version', 'read_range', 'sha256_text',
    'BaseCrawler', 'CapturedDocument', 'CrawlResult',
    'NetworkDisabledError', 'requests_fetcher',
    'OFFICIAL_DOC_BASE', 'OFFICIAL_HANDBOOK_PATHS',
    'OFFICIAL_HANDBOOK_URLS', 'OfficialCrawler', 'resolve_official_url',
    'ActivityCrawler', 'ActivityObservation',
    'CommunityCrawler', 'CommunityObservation',
    'RULE_TYPES', 'RULE_TEMPLATES', 'RuleExtractionClient',
    'RuleExtractor', 'RuleTemplate',
    'VERIFIED', 'UNVERIFIED', 'STALE', 'EvidenceVerifier', 'VerificationResult',
    'CaseLibrary', 'HistoricalCase', 'GraphNode', 'KnowledgeGraph',
    'VersionChange', 'VersionManager',
]
