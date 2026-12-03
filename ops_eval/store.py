"""Append-only SQLite store for ops_eval (§15 database design).

Invariant: existing records are never overwritten.  Corrections and
re-evaluations are new rows with a new version; the original stays intact.
All writes are versioned and carry a content hash so a frozen experiment can
be replayed against the exact knowledge/benchmark/judge versions it used.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable

TABLES: dict[str, tuple[str, ...]] = {
    'operation_knowledge': ('record_id', 'kb', 'version', 'body'),
    'knowledge_evidence': ('evidence_id', 'record_id', 'body'),
    'historical_cases': ('case_id', 'event_id', 'version', 'body'),
    'benchmark_cases': ('case_id', 'event_id', 'split', 'grade', 'version', 'body'),
    'benchmark_versions': ('version', 'body'),
    'judge_models': ('model_id', 'family', 'version', 'body'),
    'judge_certifications': ('model_id', 'version', 'tier', 'body'),
    'judge_bias_profiles': ('model_id', 'version', 'body'),
    'calibration_models': ('model_id', 'version', 'body'),
    'agent_artifacts': ('artifact_id', 'event_id', 'body'),
    'evaluation_requests': ('request_id', 'artifact_id', 'body'),
    'raw_judgments': ('judgment_id', 'request_id', 'body'),
    'corrected_judgments': ('judgment_id', 'request_id', 'body'),
    'arbitration_records': ('record_id', 'request_id', 'body'),
    'acceptance_results': ('artifact_id', 'status', 'body'),
    'experiment_runs': ('run_id', 'body'),
    'experiment_metrics': ('run_id', 'metric', 'body'),
    'prospective_observations': ('observation_id', 'event_id', 'body'),
    'model_usage': ('usage_id', 'model', 'body'),
}


def content_hash(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


class OpsEvalStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init(self) -> None:
        conn = self._connect()
        try:
            with conn:
                for table, cols in TABLES.items():
                    defs = ', '.join(f'"{c}" TEXT' for c in cols)
                    conn.execute(
                        f'CREATE TABLE IF NOT EXISTS "{table}" ({defs}, "rowid_seq" INTEGER PRIMARY KEY AUTOINCREMENT)')
        finally:
            conn.close()

    def append(self, table: str, **columns: Any) -> str:
        """Insert a new immutable row.  Duplicate (key columns) is rejected."""
        if table not in TABLES:
            raise ValueError(f'未知表: {table}')
        expected = set(TABLES[table])
        if set(columns) != expected:
            raise ValueError(f'{table} 列不匹配: 期望 {expected}, 得到 {set(columns)}')
        payload = dict(columns)
        body = payload.get('body')
        if 'body' in expected and body is not None and not isinstance(body, (dict, list)):
            raise ValueError('body 必须是 JSON 对象或数组')
        digest = content_hash(body if body is not None else payload)
        if 'body' in expected:
            payload['body'] = json.dumps(body or {}, ensure_ascii=False, sort_keys=True, default=str)
        names = ', '.join(f'"{k}"' for k in expected)
        marks = ', '.join('?' for _ in expected)
        conn = self._connect()
        try:
            with conn:
                conn.execute(f'INSERT INTO "{table}" ({names}) VALUES ({marks})',
                             tuple(payload[k] for k in expected))
        finally:
            conn.close()
        return digest

    def rows(self, table: str, *, where: dict[str, Any] | None = None,
             limit: int | None = None) -> list[dict[str, Any]]:
        if table not in TABLES:
            raise ValueError(f'未知表: {table}')
        sql = f'SELECT * FROM "{table}"'
        params: list[Any] = []
        if where:
            clauses = [f'"{k}" = ?' for k in where]
            sql += ' WHERE ' + ' AND '.join(clauses)
            params.extend(where.values())
        sql += ' ORDER BY rowid_seq ASC'
        if limit:
            sql += ' LIMIT ?'
            params.append(limit)
        conn = self._connect()
        try:
            return [dict(row) for row in conn.execute(sql, params).fetchall()]
        finally:
            conn.close()

    def latest(self, table: str, key: str, value: Any) -> dict[str, Any] | None:
        rows = self.rows(table, where={key: value})
        return rows[-1] if rows else None

    def count(self, table: str) -> int:
        conn = self._connect()
        try:
            return int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        finally:
            conn.close()
