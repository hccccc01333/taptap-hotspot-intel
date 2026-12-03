# -*- coding: utf-8 -*-
"""Single-process durable queue with leases and bounded failures.

An append-only event journal is folded into current job state; leased jobs are
reclaimable after expiry.  Nothing is deleted, so a crash can be recovered from
the journal.  ``now_fn`` is injectable for deterministic lease tests.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from ops_eval.store import content_hash

from .retry_policy import RetryPolicy

SCHEMA = 'opseval-queue-v0.1'
STATE_DIR = Path(__file__).resolve().parent / 'state'


@dataclass
class Job:
    job_id: str
    payload: dict[str, Any]
    status: str                       # queued | leased | done | failed
    attempts: int = 0
    lease_owner: str | None = None
    lease_until: float | None = None
    updated_at: float = 0.0
    result: Any = None
    error: str = ''
    history: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {'job_id': self.job_id, 'payload': self.payload, 'status': self.status,
                'attempts': self.attempts, 'lease_owner': self.lease_owner,
                'lease_until': self.lease_until, 'updated_at': self.updated_at,
                'result': self.result, 'error': self.error, 'history': self.history}


class DurableQueue:
    def __init__(self, state_dir: str | Path | None = None, *,
                 now_fn: Callable[[], float] | None = None) -> None:
        self.state_dir = Path(state_dir) if state_dir else STATE_DIR
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.state_dir / 'queue.jsonl'
        self.now_fn = now_fn or time.time

    def _append(self, op: str, job_id: str, **fields: Any) -> None:
        event = {'op': op, 'job_id': job_id, 'at': self.now_fn(), **fields}
        with self.path.open('a', encoding='utf-8') as handle:
            handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True,
                                    default=str) + '\n')

    def _jobs(self) -> dict[str, Job]:
        jobs: dict[str, Job] = {}
        if not self.path.exists():
            return jobs
        with self.path.open('r', encoding='utf-8') as handle:
            for line in handle:
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                jid = str(event.get('job_id', ''))
                if not jid:
                    continue
                job = jobs.get(jid) or Job(job_id=jid, payload={}, status='queued',
                                           updated_at=float(event.get('at', 0)))
                job.updated_at = float(event.get('at', job.updated_at))
                op = event.get('op')
                if op == 'enqueue':
                    job.payload = dict(event.get('payload') or {})
                    job.status = 'queued'
                    job.history.append({'op': op, 'at': job.updated_at,
                                        'payload_sha256': content_hash(job.payload)})
                elif op == 'lease':
                    job.status = 'leased'
                    job.attempts = int(event.get('attempts', job.attempts + 1))
                    job.lease_owner = str(event.get('worker', ''))
                    job.lease_until = float(event.get('until', 0))
                    job.history.append({'op': op, 'at': job.updated_at,
                                        'worker': job.lease_owner})
                elif op == 'complete':
                    job.status = 'done'
                    job.result = event.get('result')
                    job.lease_owner = None
                    job.lease_until = None
                    job.history.append({'op': op, 'at': job.updated_at})
                elif op == 'fail':
                    job.status = str(event.get('next_status') or 'failed')
                    job.error = str(event.get('error', ''))
                    job.lease_owner = None
                    job.lease_until = None
                    job.history.append({'op': op, 'at': job.updated_at, 'error': job.error})
                elif op == 'release':
                    job.status = 'queued'
                    job.lease_owner = None
                    job.lease_until = None
                    job.history.append({'op': op, 'at': job.updated_at})
                jobs[jid] = job
        return jobs

    def enqueue(self, job_id: str, payload: Mapping[str, Any]) -> Job:
        """Idempotent enqueue: an existing job id is never duplicated."""
        if not job_id:
            raise ValueError('job_id 不能为空')
        existing = self._jobs().get(job_id)
        if existing is not None:
            return existing
        self._append('enqueue', job_id, payload=dict(payload))
        return self._jobs()[job_id]

    def claim(self, worker: str, *, lease_seconds: float = 60.0) -> Job | None:
        now = self.now_fn()
        for job in self._jobs().values():
            available = (job.status == 'queued' or
                         (job.status == 'leased' and
                          (job.lease_until is None or job.lease_until <= now)))
            if available:
                attempts = job.attempts + 1
                self._append('lease', job.job_id, worker=worker,
                             attempts=attempts, until=now + max(0.0, lease_seconds))
                return self._jobs()[job.job_id]
        return None

    def complete(self, job_id: str, result: Any = None) -> Job:
        self._append('complete', job_id, result=result)
        return self._jobs()[job_id]

    def fail(self, job_id: str, error: str, *, policy: RetryPolicy | None = None) -> Job:
        """Bounded failure handling: retry while attempts remain, else fail."""
        policy = policy or RetryPolicy()
        job = self._jobs().get(job_id)
        if job is None:
            raise ValueError(f'找不到任务: {job_id}')
        next_status = 'queued' if job.attempts < policy.max_attempts else 'failed'
        self._append('fail', job_id, error=str(error), next_status=next_status)
        return self._jobs()[job_id]

    def release(self, job_id: str) -> Job:
        self._append('release', job_id)
        return self._jobs()[job_id]

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {jid: job.as_dict() for jid, job in self._jobs().items()}

    def get(self, job_id: str) -> Job | None:
        return self._jobs().get(job_id)
