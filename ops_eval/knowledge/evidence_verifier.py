# -*- coding: utf-8 -*-
"""Deterministic evidence verification.

A quote is verified only by re-checking it against a captured body whose
SHA-256 matches the recorded hash, plus URL and validity-window checks.
Model output is explicitly ignored: no model claim can promote unverified
evidence to verified.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Callable

from ops_eval.schemas import BusinessRule, EvidenceRef, KnowledgeRecord

from .utils import is_verbatim, replace_evidence_status, sha256_text, utc_now_iso

VERIFIED = 'verified'
UNVERIFIED = 'unverified'
STALE = 'stale'

# Failures that make evidence unusable regardless of anything else.
_HARD_REASONS = {
    'invalid_source_url', 'source_url_mismatch', 'captured_body_unavailable',
    'content_sha256_mismatch', 'quote_not_verbatim', 'not_yet_valid',
    'invalid_validity_window',
}
_STALE_REASONS = {'past_validity_window'}


@dataclass(frozen=True)
class VerificationResult:
    status: str
    reasons: tuple[str, ...]
    checked_at: str
    source_url: str

    def as_dict(self) -> dict[str, Any]:
        return {
            'status': self.status,
            'reasons': list(self.reasons),
            'checked_at': self.checked_at,
            'source_url': self.source_url,
        }


def _parse_date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).date()
    except (ValueError, AttributeError):
        try:
            return datetime.strptime(value[:10], '%Y-%m-%d').date()
        except (ValueError, TypeError):
            return None


class EvidenceVerifier:
    def __init__(
        self,
        body_resolver: Callable[[str, str], str | None] | None = None,
        *,
        clock: Callable[[], str] = utc_now_iso,
        hash_fn: Callable[[str], str] = sha256_text,
    ) -> None:
        # A resolver returns a *locally held* captured body; it is not a
        # network fetcher and is never called automatically.
        self.body_resolver = body_resolver
        self._clock = clock
        self._hash_fn = hash_fn

    def verify(
        self,
        evidence: EvidenceRef,
        *,
        body: str | None = None,
        expected_url: str | None = None,
        as_of: str | None = None,
        model_output: Any = None,
    ) -> VerificationResult:
        reasons: list[str] = []
        url = evidence.source_url or ''
        if not (url.startswith('http://') or url.startswith('https://')):
            reasons.append('invalid_source_url')
        if expected_url and url != expected_url:
            reasons.append('source_url_mismatch')

        if body is None and self.body_resolver is not None and url:
            body = self.body_resolver(url, evidence.content_sha256)
        if body is None:
            reasons.append('captured_body_unavailable')
        else:
            if self._hash_fn(body) != evidence.content_sha256:
                reasons.append('content_sha256_mismatch')
            if not is_verbatim(evidence.quote, body):
                reasons.append('quote_not_verbatim')

        as_of_date = _parse_date(as_of or self._clock())
        valid_from = _parse_date(evidence.valid_from)
        valid_until = _parse_date(evidence.valid_until)
        if evidence.valid_from and valid_from is None:
            reasons.append('invalid_validity_window')
        if evidence.valid_until and valid_until is None:
            reasons.append('invalid_validity_window')
        if valid_from and as_of_date and as_of_date < valid_from:
            reasons.append('not_yet_valid')
        if valid_until and as_of_date and as_of_date > valid_until:
            reasons.append('past_validity_window')

        # Model output can never count as verification; note that it was seen.
        if model_output is not None:
            reasons.append('model_output_ignored')

        reasons = tuple(dict.fromkeys(reasons))
        if any(r in _HARD_REASONS for r in reasons):
            status = UNVERIFIED
        elif any(r in _STALE_REASONS for r in reasons):
            status = STALE
        else:
            status = VERIFIED
        return VerificationResult(
            status=status, reasons=reasons,
            checked_at=as_of or self._clock(), source_url=url,
        )

    def verify_record(
        self, record: KnowledgeRecord, **kwargs: Any
    ) -> tuple[VerificationResult, KnowledgeRecord]:
        result = self.verify(record.evidence, **kwargs)
        updated = replace(
            record,
            evidence=replace_evidence_status(record.evidence, result.status),
        )
        return result, updated

    def verify_rule(
        self, rule: BusinessRule, **kwargs: Any
    ) -> tuple[VerificationResult, BusinessRule]:
        result = self.verify(rule.evidence, **kwargs)
        updated = replace(
            rule,
            evidence=replace_evidence_status(rule.evidence, result.status),
            evidence_status=result.status,
        )
        return result, updated
