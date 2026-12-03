# -*- coding: utf-8 -*-
"""Content-hash version manager for knowledge records and cases.

Rules: new content => new version; the previous version stays frozen because
the store is append-only.  Benchmark cases that reference changed knowledge
are only *reported* for re-validation — never edited here.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Iterable

from ops_eval.schemas import KnowledgeRecord
from ops_eval.store import OpsEvalStore

from .case_library import CaseLibrary, HistoricalCase
from .utils import fingerprint, next_version

RECORD_TABLE = 'operation_knowledge'
CASE_TABLE = 'historical_cases'
BENCHMARK_TABLE = 'benchmark_cases'


@dataclass(frozen=True)
class VersionChange:
    object_id: str
    object_kind: str
    old_version: str | None
    new_version: str
    old_hash: str | None
    new_hash: str
    changed: bool
    affected_benchmark_case_ids: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            'object_id': self.object_id,
            'object_kind': self.object_kind,
            'old_version': self.old_version,
            'new_version': self.new_version,
            'old_hash': self.old_hash,
            'new_hash': self.new_hash,
            'changed': self.changed,
            'affected_benchmark_case_ids': list(self.affected_benchmark_case_ids),
        }


class VersionManager:
    def __init__(self, store: OpsEvalStore | str) -> None:
        self.store = store if isinstance(store, OpsEvalStore) else OpsEvalStore(store)
        self.cases = CaseLibrary(self.store)

    # ------------------------------------------------------------- inspection
    def _latest(
        self, table: str, key_column: str, object_id: str
    ) -> tuple[str, str] | None:
        rows = self.store.rows(table, where={key_column: object_id})
        if not rows:
            return None
        row = rows[-1]
        body = json.loads(row['body']) if isinstance(row['body'], str) else dict(row['body'])
        return row['version'], fingerprint(body)

    def current_version(self, object_kind: str, object_id: str) -> str | None:
        table, column = self._table_key(object_kind)
        latest = self._latest(table, column, object_id)
        return latest[0] if latest else None

    @staticmethod
    def _table_key(object_kind: str) -> tuple[str, str]:
        if object_kind == 'record':
            return RECORD_TABLE, 'record_id'
        if object_kind == 'case':
            return CASE_TABLE, 'case_id'
        raise ValueError(f'未知对象类型: {object_kind}')

    # --------------------------------------------------------------- mutation
    def register_record(self, record: KnowledgeRecord) -> VersionChange:
        """Append a new record version if its content fingerprint changed."""
        new_hash = fingerprint(record)
        latest = self._latest(RECORD_TABLE, 'record_id', record.record_id)
        old_version, old_hash = latest if latest else (None, None)
        object_ids = [record.record_id, *record.rules]
        if latest and old_hash == new_hash:
            return VersionChange(
                record.record_id, 'record', old_version, old_version or record.version,
                old_hash, new_hash, False,
                tuple(self.affected_benchmark_cases(object_ids)),
            )
        new_version = next_version(old_version) if old_version else (record.version or 'v1')
        body = record.as_dict()
        body['version'] = new_version
        self.store.append(
            RECORD_TABLE,
            record_id=record.record_id,
            kb=record.kb,
            version=new_version,
            body=body,
        )
        return VersionChange(
            record.record_id, 'record', old_version, new_version,
            old_hash, new_hash, True,
            tuple(self.affected_benchmark_cases(object_ids)),
        )

    def register_case(self, case: HistoricalCase) -> VersionChange:
        """Append a new case version if its content fingerprint changed."""
        new_hash = fingerprint(case)
        current = self.cases.latest(case.case_id)
        old_version = current.version if current else None
        old_hash = fingerprint(current) if current else None
        object_ids = [case.case_id, *case.rule_ids, *case.record_ids]
        if current and old_hash == new_hash:
            return VersionChange(
                case.case_id, 'case', old_version, old_version or case.version,
                old_hash, new_hash, False,
                tuple(self.affected_benchmark_cases(object_ids)),
            )
        published = self.cases.publish_if_changed(case)
        assert published is not None
        return VersionChange(
            case.case_id, 'case', old_version, published.version,
            old_hash, new_hash, True,
            tuple(self.affected_benchmark_cases(object_ids)),
        )

    def register_records(
        self, records: Iterable[KnowledgeRecord]
    ) -> tuple[VersionChange, ...]:
        return tuple(self.register_record(record) for record in records)

    # ------------------------------------------------------------ revalidate
    def affected_benchmark_cases(self, changed_object_ids: Iterable[str]) -> list[str]:
        """Return a list of benchmark case ids to re-validate; DO NOT edit them."""
        changed = set(changed_object_ids)
        if not changed:
            return []
        affected: set[str] = set()
        for row in self.store.rows(BENCHMARK_TABLE):
            body = json.loads(row['body']) if isinstance(row['body'], str) else dict(row['body'])
            refs: set[str] = set()
            for key in ('knowledge_refs', 'rule_ids', 'case_ids', 'record_ids'):
                refs.update(body.get(key) or ())
            if refs & changed:
                affected.add(row['case_id'])
        return sorted(affected)

    # Friendly alias matching the spec's wording.
    flag_for_revalidation = affected_benchmark_cases

    def versions(self, object_kind: str, object_id: str) -> tuple[str, ...]:
        table, column = self._table_key(object_kind)
        return tuple(row['version'] for row in
                     self.store.rows(table, where={column: object_id}))
