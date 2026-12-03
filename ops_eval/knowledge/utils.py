# -*- coding: utf-8 -*-
"""Shared helpers for the OpsEval knowledge layer.

Everything here is deterministic and offline.  The helpers encode two hard
rules of the whole design:

1.  Self-collected public pages are **provenance only** — they never grant
    rights, never become an internal operations manual, and are never copied
    into a deliverable as a raw article body.
2.  Every knowledge artefact carries source, verbatim evidence, scope,
    validity, evidence grade and a version.  This module supplies the factory
    that enforces that shape.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Iterable

from ops_eval.schemas import G2, KNOWLEDGE_BASES, BusinessRule, EvidenceRef, KnowledgeRecord
from ops_eval.store import content_hash


# ``OpsEvalStore.append`` validates that ``body`` is a dict/list but binds the
# raw object to SQLite.  We cannot modify that shared file, so we register
# SQLite adapters here: JSON serialization happens at binding time while the
# store's own validation and content_hash stay untouched.  This is local to
# the knowledge layer's process and needs no changes outside this package.
def _json_body_adapter(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


sqlite3.register_adapter(dict, _json_body_adapter)
sqlite3.register_adapter(list, _json_body_adapter)

# Applicability boundary recorded on EVERY knowledge record.  These guides are
# developer-facing public documentation, not internal ops manuals and not an
# authorisation from TapTap.
SCOPE_DISCLAIMER = (
    "适用性边界：来源为 TapTap 面向开发者/创作者的公开指南与公开页面，"
    "仅作为可核验的公开事实与平台约束出处；不是 TapTap 内部运营手册，"
    "不代表官方授权，也不构成任何权利授予。"
)
PROVENANCE_ONLY = (
    "自行采集的公开页面仅用于来源溯源（provenance），不构成权利授予、"
    "官方背书或内部运营口径。"
)
RIGHTS_NOTE = (
    "Deliverables contain only short verbatim excerpts plus provenance metadata; "
    "no raw article body is copied and no rights are claimed."
)


@dataclass(frozen=True)
class Excerpt:
    """A verbatim slice of a captured body, with real character offsets."""
    quote: str
    start: int
    end: int

    def as_dict(self) -> dict[str, Any]:
        return {'quote': self.quote, 'start_char': self.start, 'end_char': self.end}


def sha256_text(text: str) -> str:
    """SHA-256 of the UTF-8 encoded text (used for captured body identity)."""
    return hashlib.sha256((text or '').encode('utf-8')).hexdigest()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def date_only(value: str | None) -> str | None:
    """Return the YYYY-MM-DD part of an ISO timestamp, or None."""
    if not value:
        return None
    return value[:10]


def _segments(body: str) -> Iterable[str]:
    # Keep sentence punctuation attached to the preceding segment so slices
    # remain verbatim and human-readable.
    return re.split(r'[\n\r]+|(?<=[。！？!?；;])', body)


def extract_verbatim_quotes(
    body: str,
    keywords: Iterable[str] = (),
    *,
    max_quotes: int = 5,
    max_chars: int = 240,
    min_chars: int = 8,
) -> list[Excerpt]:
    """Extract verbatim excerpts that contain any of ``keywords``.

    Each returned quote is an exact substring of ``body`` (verified by the
    offset lookup), and the recorded offsets are the *actual* read range.  No
    rewriting or paraphrasing happens here — that is deliberate: the verifier
    must be able to re-check the quote against the captured body hash.
    """
    if not body or max_quotes <= 0:
        return []
    keys = tuple(k for k in keywords if k)
    excerpts: list[Excerpt] = []
    cursor = 0
    for raw in _segments(body):
        seg = raw.strip()
        if len(seg) < min_chars:
            continue
        if keys and not any(k in seg for k in keys):
            continue
        start = body.find(seg, cursor)
        if start < 0:
            start = body.find(seg)
        if start < 0:  # defensive: never emit a non-verbatim quote
            continue
        quote = seg[:max_chars]
        end = start + len(quote)
        if body[start:end] != quote:  # defensive re-check
            continue
        excerpts.append(Excerpt(quote=quote, start=start, end=end))
        cursor = end
        if len(excerpts) >= max_quotes:
            break
    return excerpts


def is_verbatim(quote: str, body: str) -> bool:
    return bool(quote) and bool(body) and quote in body


def read_range(excerpts: Iterable[Excerpt], body_length: int) -> dict[str, Any]:
    """Describe how much of the captured document was actually read."""
    items = list(excerpts)
    if not items:
        return {'start_char': 0, 'end_char': 0, 'body_length': body_length,
                'covered_ratio': 0.0}
    start = min(e.start for e in items)
    end = max(e.end for e in items)
    ratio = round((end - start) / body_length, 6) if body_length else 0.0
    return {'start_char': start, 'end_char': end, 'body_length': body_length,
            'covered_ratio': ratio}


def build_knowledge_record(
    record_id: str,
    kb: str,
    content: str,
    evidence: EvidenceRef,
    *,
    rules: Iterable[str] = (),
    version: str = 'v1',
    evidence_grade: str = G2,
) -> KnowledgeRecord:
    """Factory that forces the mandatory knowledge-record shape.

    Guarantees: known KB, non-blank content, a scope boundary, a validity
    start, an evidence grade and a version.
    """
    if kb not in KNOWLEDGE_BASES:
        raise ValueError(f'未知知识库: {kb}')
    if not record_id or not content:
        raise ValueError('record_id 与 content 不能为空')
    if not evidence.quote or not evidence.source_url:
        raise ValueError('证据必须含 verbatim quote 与 source_url')
    if not evidence.scope:
        evidence = replace(evidence, scope=SCOPE_DISCLAIMER)
    if not evidence.valid_from:
        evidence = replace(
            evidence,
            valid_from=date_only(evidence.captured_at) or utc_now_iso()[:10],
        )
    return KnowledgeRecord(
        record_id=record_id,
        kb=kb,
        content=content,
        evidence=evidence,
        rules=tuple(rules),
        version=version,
        evidence_grade=evidence_grade,
    )


def replace_evidence_status(evidence: EvidenceRef, status: str) -> EvidenceRef:
    """Return a new EvidenceRef with an updated evidence_status (frozen object)."""
    if status not in {'verified', 'unverified', 'stale'}:
        raise ValueError(f'非法证据状态: {status}')
    return replace(evidence, evidence_status=status)


def next_version(version: str) -> str:
    """Bump ``vN`` to ``vN+1``; unknown schemes fall back to ``v2``."""
    match = re.fullmatch(r'v(\d+)', version or '')
    return f'v{int(match.group(1)) + 1}' if match else 'v2'


def fingerprint(obj: Any) -> str:
    """Content hash of an artefact, excluding its version label.

    Excluding ``version`` is essential: a version bump must not itself look
    like a content change, otherwise every registration would seem modified.
    """
    data = obj.as_dict() if hasattr(obj, 'as_dict') else dict(obj)
    data.pop('version', None)
    return content_hash(data)


def entity_tokens(obj: Any) -> frozenset[str]:
    """Derive stable entity ids from any knowledge artefact.

    Nodes that share a token are linked by the in-memory knowledge graph.  The
    extraction is deterministic and uses only explicit identifiers, never
    fuzzy text similarity or a model.
    """
    data = obj.as_dict() if hasattr(obj, 'as_dict') else dict(obj)
    tokens: set[str] = set()
    prefixes = {'record_id': 'record', 'rule_id': 'rule', 'case_id': 'case'}
    for key, prefix in prefixes.items():
        value = data.get(key)
        if value:
            tokens.add(f'{prefix}:{value}')
    for key, prefix in (('kb', 'kb'), ('rule_type', 'ruletype'), ('event_id', 'event')):
        value = data.get(key)
        if value:
            tokens.add(f'{prefix}:{value}')
    for key in ('rules', 'rule_ids', 'benchmark_case_ids', 'record_ids'):
        for value in data.get(key) or ():
            kind = {
                'rules': 'rule', 'rule_ids': 'rule',
                'benchmark_case_ids': 'benchmark_case', 'record_ids': 'record',
            }[key]
            tokens.add(f'{kind}:{value}')
    evidence = data.get('evidence') or {}
    if evidence.get('source_url'):
        tokens.add(f'url:{evidence["source_url"]}')
    return frozenset(tokens)
