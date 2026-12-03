# -*- coding: utf-8 -*-
"""Append-only historical case library.

Cases are grouped by ``event_id`` and carry a ``version``.  Writes go through
``OpsEvalStore.append`` so old versions are frozen: a correction is always a
new row, never an overwrite.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ops_eval.schemas import EvidenceRef
from ops_eval.store import OpsEvalStore

from .utils import fingerprint, next_version

TABLE = 'historical_cases'


@dataclass(frozen=True)
class HistoricalCase:
    case_id: str
    event_id: str
    version: str = 'v1'
    title: str = ''
    summary: str = ''
    source_type: str = 'historical_case'
    evidence: EvidenceRef | None = None
    rule_ids: tuple[str, ...] = ()
    record_ids: tuple[str, ...] = ()
    benchmark_case_ids: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    extra: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            'case_id': self.case_id,
            'event_id': self.event_id,
            'version': self.version,
            'title': self.title,
            'summary': self.summary,
            'source_type': self.source_type,
            'rule_ids': list(self.rule_ids),
            'record_ids': list(self.record_ids),
            'benchmark_case_ids': list(self.benchmark_case_ids),
            'tags': list(self.tags),
            'extra': dict(self.extra),
        }
        if self.evidence is not None:
            data['evidence'] = self.evidence.as_dict()
        return {k: v for k, v in data.items() if v not in (None, '', [], {})}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'HistoricalCase':
        evidence_data = data.get('evidence')
        evidence = EvidenceRef(**evidence_data) if isinstance(evidence_data, dict) else None
        return cls(
            case_id=data['case_id'],
            event_id=data['event_id'],
            version=data.get('version', 'v1'),
            title=data.get('title', ''),
            summary=data.get('summary', ''),
            source_type=data.get('source_type', 'historical_case'),
            evidence=evidence,
            rule_ids=tuple(data.get('rule_ids') or ()),
            record_ids=tuple(data.get('record_ids') or ()),
            benchmark_case_ids=tuple(data.get('benchmark_case_ids') or ()),
            tags=tuple(data.get('tags') or ()),
            extra=dict(data.get('extra') or {}),
        )


class CaseLibrary:
    def __init__(self, store: OpsEvalStore | str) -> None:
        self.store = store if isinstance(store, OpsEvalStore) else OpsEvalStore(store)

    @staticmethod
    def _row_to_case(row: dict[str, Any]) -> HistoricalCase:
        body = row['body']
        data = json.loads(body) if isinstance(body, str) else dict(body)
        # Columns are authoritative for these three fields.
        data['case_id'] = row['case_id']
        data['event_id'] = row['event_id']
        data['version'] = row['version']
        return HistoricalCase.from_dict(data)

    def append(self, case: HistoricalCase) -> str:
        """Append a new immutable row and return its content hash."""
        if not case.case_id or not case.event_id:
            raise ValueError('case_id 与 event_id 不能为空')
        return self.store.append(
            TABLE,
            case_id=case.case_id,
            event_id=case.event_id,
            version=case.version,
            body=case.as_dict(),
        )

    def versions(self, case_id: str) -> list[HistoricalCase]:
        return [self._row_to_case(row) for row in
                self.store.rows(TABLE, where={'case_id': case_id})]

    def latest(self, case_id: str) -> HistoricalCase | None:
        rows = self.store.rows(TABLE, where={'case_id': case_id})
        return self._row_to_case(rows[-1]) if rows else None

    def get(self, case_id: str, version: str | None = None) -> HistoricalCase | None:
        if version is None:
            return self.latest(case_id)
        for case in self.versions(case_id):
            if case.version == version:
                return case
        return None

    def by_event(self, event_id: str) -> list[HistoricalCase]:
        cases = [self._row_to_case(row) for row in
                 self.store.rows(TABLE, where={'event_id': event_id})]
        latest: dict[str, HistoricalCase] = {}
        for case in cases:
            latest[case.case_id] = case
        return [latest[k] for k in sorted(latest)]

    def all_cases(self) -> list[HistoricalCase]:
        latest: dict[str, HistoricalCase] = {}
        for row in self.store.rows(TABLE):
            case = self._row_to_case(row)
            latest[case.case_id] = case
        return [latest[k] for k in sorted(latest)]

    def raw_rows(self) -> list[dict[str, Any]]:
        """Raw rows for the version manager (read-only)."""
        return self.store.rows(TABLE)

    def publish_if_changed(self, case: HistoricalCase) -> HistoricalCase | None:
        """Append a new version only when the content fingerprint changed."""
        current = self.latest(case.case_id)
        if current is not None and fingerprint(current) == fingerprint(case):
            return None
        new_version = next_version(current.version) if current else (case.version or 'v1')
        data = case.as_dict()
        data['version'] = new_version
        new_case = HistoricalCase.from_dict(data)
        self.append(new_case)
        return new_case

    def content_fingerprint(self, case: HistoricalCase) -> str:
        return fingerprint(case)
