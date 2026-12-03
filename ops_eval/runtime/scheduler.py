# -*- coding: utf-8 -*-
"""Deterministic periodic scheduler built on the durable queue + checkpoints.

No threads or daemons are started implicitly: ``tick(now=...)`` decides which
tasks are due, enqueues them once, and persists the next run time via a
checkpoint.  A restart resumes from the checkpoint rather than re-running.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping

from .audit import AuditLog
from .checkpoint import CheckpointStore
from .queue import DurableQueue
from .retry_policy import RetryPolicy, run_with_retry

SCHEMA = 'opseval-scheduler-v0.1'


@dataclass(frozen=True)
class TaskSpec:
    task_id: str
    interval_seconds: float
    payload: Mapping[str, Any] = field(default_factory=dict)
    enabled: bool = True

    def __post_init__(self) -> None:
        if not self.task_id or self.interval_seconds <= 0:
            raise ValueError('task_id 不能为空且 interval_seconds 必须 > 0')


class Scheduler:
    def __init__(self, queue: DurableQueue, checkpoints: CheckpointStore, *,
                 audit: AuditLog | None = None,
                 now_fn: Callable[[], float] | None = None) -> None:
        self.queue = queue
        self.checkpoints = checkpoints
        self.audit = audit
        self.now_fn = now_fn or time.time
        self.tasks: dict[str, TaskSpec] = {}

    def register(self, task: TaskSpec, *, now: float | None = None) -> None:
        if task.task_id in self.tasks:
            raise ValueError(f'任务已注册: {task.task_id}')
        self.tasks[task.task_id] = task
        key = self._key(task.task_id)
        if self.checkpoints.load(key) is None:
            self.checkpoints.save(key, {'next_run_at': self.now_fn() if now is None else now})

    def _key(self, task_id: str) -> str:
        return f'scheduler:{task_id}'

    def due(self, now: float | None = None) -> list[dict[str, Any]]:
        """Enqueue each due task once; advance its checkpoint atomically-ish."""
        instant = self.now_fn() if now is None else float(now)
        scheduled: list[dict[str, Any]] = []
        for task_id, task in self.tasks.items():
            if not task.enabled:
                continue
            key = self._key(task_id)
            checkpoint = self.checkpoints.resume(key, {'next_run_at': instant})
            next_run = float(checkpoint.state.get('next_run_at', instant))
            if next_run > instant:
                continue
            job_id = f'sched:{task_id}:{int(next_run)}'
            self.queue.enqueue(job_id, {'task_id': task_id, 'payload': dict(task.payload),
                                        'scheduled_at': next_run})
            self.checkpoints.save(key, {'next_run_at': next_run + task.interval_seconds},
                                  expected_sha256=checkpoint.sha256)
            scheduled.append({'job_id': job_id, 'task_id': task_id,
                              'scheduled_at': next_run})
            if self.audit:
                self.audit.record_decision('scheduled_task', task_id=task_id, job_id=job_id)
        return scheduled

    def tick(self, handler: Callable[[dict[str, Any]], Any] | None = None, *,
             now: float | None = None,
             policy: RetryPolicy | None = None) -> list[dict[str, Any]]:
        """Schedule due work and optionally execute one leased job per task."""
        scheduled = self.due(now=now)
        if handler is None:
            return scheduled
        results: list[dict[str, Any]] = []
        for item in scheduled:
            job = self.queue.claim(worker='scheduler', lease_seconds=60)
            if job is None:
                break
            try:
                value = run_with_retry(lambda: handler(job.payload), policy=policy,
                                       audit=self.audit, label=item['task_id'])
                self.queue.complete(job.job_id, value)
                results.append({'job_id': job.job_id, 'status': 'done', 'result': value})
                if self.audit:
                    self.audit.record_decision('task_completed', job_id=job.job_id)
            except Exception as exc:
                state = self.queue.fail(job.job_id, f'{type(exc).__name__}: {exc}',
                                        policy=policy)
                results.append({'job_id': job.job_id, 'status': state.status,
                                'error': str(exc)})
                if self.audit:
                    self.audit.record_decision('task_failed', job_id=job.job_id,
                                               error=f'{type(exc).__name__}: {exc}')
        return results

    def next_run(self, task_id: str) -> float | None:
        checkpoint = self.checkpoints.load(self._key(task_id))
        if checkpoint is None:
            return None
        return float(checkpoint.state.get('next_run_at'))
