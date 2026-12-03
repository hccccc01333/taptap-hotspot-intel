# -*- coding: utf-8 -*-
"""Full audit of model calls and autonomous decisions.

Every record is append-only, hashed, and mirrored into ``model_usage`` in the
OpsEvalStore for model calls.  Keys/tokens are redacted recursively before a
record is written; the runtime never stores credentials.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ops_eval.store import OpsEvalStore, content_hash

SCHEMA = 'opseval-runtime-audit-v0.1'
STATE_DIR = Path(__file__).resolve().parent / 'state'
REDACT_KEYS = frozenset({'api_key', 'apikey', 'token', 'authorization', 'secret',
                         'password', 'credential', 'access_key'})


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ('***REDACTED***' if str(k).lower().replace('-', '_') in REDACT_KEYS
                    else redact(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


@dataclass(frozen=True)
class AuditEvent:
    event_id: str
    kind: str
    actor: str
    payload: dict[str, Any]
    recorded_at: str
    sha256: str

    def as_dict(self) -> dict[str, Any]:
        return {'schema': SCHEMA, 'event_id': self.event_id, 'kind': self.kind,
                'actor': self.actor, 'payload': self.payload,
                'recorded_at': self.recorded_at, 'sha256': self.sha256}


class AuditLog:
    """Append-only JSONL journal with an optional OpsEvalStore mirror."""

    def __init__(self, state_dir: str | Path | None = None,
                 store: OpsEvalStore | None = None) -> None:
        self.state_dir = Path(state_dir) if state_dir else STATE_DIR
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.state_dir / 'audit.jsonl'
        self.store = store

    def append(self, kind: str, actor: str, payload: Mapping[str, Any]) -> AuditEvent:
        safe = redact(dict(payload))
        recorded_at = datetime.now(timezone.utc).isoformat()
        digest = content_hash({'kind': kind, 'actor': actor, 'payload': safe,
                               'recorded_at': recorded_at})
        event = AuditEvent(event_id=f'audit:{digest[:20]}', kind=kind, actor=actor,
                           payload=safe, recorded_at=recorded_at, sha256=digest)
        with self.path.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(event.as_dict(), ensure_ascii=False, sort_keys=True) + '\n')
        if kind == 'model_call' and self.store is not None:
            if not self.store.rows('model_usage', where={'usage_id': event.event_id}):
                self.store.append('model_usage', usage_id=event.event_id,
                                  model=str(safe.get('model', 'unknown')), body=safe)
        return event

    def record_model_call(self, *, model: str, prompt_sha256: str = '',
                          status: str = 'completed', event_id: str = '',
                          error: str = '', **extra: Any) -> AuditEvent:
        return self.append('model_call', 'ops_eval_runtime', {
            'model': model, 'prompt_sha256': prompt_sha256, 'status': status,
            'event_id': event_id, 'error': error, **extra,
        })

    def record_decision(self, decision: str, *, reason: str = '', **extra: Any) -> AuditEvent:
        return self.append('decision', 'autonomous_ops_eval', {
            'decision': decision, 'reason': reason,
            'human_operators_involved': False, 'proxy_only': True, **extra,
        })

    def events(self, kind: str | None = None) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out: list[dict[str, Any]] = []
        with self.path.open('r', encoding='utf-8') as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if kind is None or record.get('kind') == kind:
                    out.append(record)
        return out
