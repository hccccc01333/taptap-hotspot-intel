# -*- coding: utf-8 -*-
"""Append-only checkpoint for crash-safe resume.

State is never overwritten in place: every save appends a new event, and the
latest event wins on load.  Optimistic concurrency uses a state hash so a stale
worker cannot silently clobber newer progress.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ops_eval.store import content_hash

SCHEMA = 'opseval-checkpoint-v0.1'
STATE_DIR = Path(__file__).resolve().parent / 'state'


@dataclass(frozen=True)
class Checkpoint:
    key: str
    state: dict[str, Any]
    sha256: str
    updated_at: str
    sequence: int

    def as_dict(self) -> dict[str, Any]:
        return {'schema': SCHEMA, 'key': self.key, 'state': self.state,
                'sha256': self.sha256, 'updated_at': self.updated_at,
                'sequence': self.sequence}


class CheckpointStore:
    def __init__(self, state_dir: str | Path | None = None) -> None:
        self.state_dir = Path(state_dir) if state_dir else STATE_DIR
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.state_dir / 'checkpoints.jsonl'

    def save(self, key: str, state: Mapping[str, Any], *,
             expected_sha256: str | None = None) -> Checkpoint:
        current = self.load(key)
        if expected_sha256 is not None and (current is None or current.sha256 != expected_sha256):
            raise ValueError(f'检查点 {key} 已被其他进程更新（hash 不匹配）')
        digest = content_hash(dict(state))
        now = datetime.now(timezone.utc).isoformat()
        event = {'op': 'save', 'key': key, 'state': dict(state), 'sha256': digest,
                 'updated_at': now, 'sequence': (current.sequence + 1) if current else 1}
        with self.path.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + '\n')
        return Checkpoint(key=key, state=dict(state), sha256=digest,
                          updated_at=now, sequence=event['sequence'])

    def load(self, key: str) -> Checkpoint | None:
        latest: dict[str, Any] | None = None
        if self.path.exists():
            with self.path.open('r', encoding='utf-8') as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if event.get('key') == key and (latest is None or
                                                    event.get('sequence', 0) >= latest.get('sequence', 0)):
                        latest = event
        if latest is None:
            return None
        return Checkpoint(key=key, state=dict(latest['state']), sha256=latest['sha256'],
                          updated_at=latest['updated_at'], sequence=int(latest['sequence']))

    def resume(self, key: str, default: Mapping[str, Any] | None = None) -> Checkpoint:
        """Load existing progress or seed a new checkpoint with ``default``."""
        found = self.load(key)
        return found if found is not None else self.save(key, dict(default or {}))
