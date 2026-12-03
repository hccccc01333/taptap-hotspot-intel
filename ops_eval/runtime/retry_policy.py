# -*- coding: utf-8 -*-
"""Bounded retry with a full attempt audit trail.

Retries are capped by ``max_attempts`` (including the first call).  Delays are
capped too; by default no real sleeping happens, so tests and experiments stay
deterministic.  Exhaustion is explicit — never a silent success or a swallowed
failure.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from .audit import AuditLog

SCHEMA = 'opseval-retry-policy-v0.1'


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 0.0
    multiplier: float = 2.0
    max_delay: float = 5.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError('max_attempts 必须 >= 1')
        if self.base_delay < 0 or self.max_delay < 0:
            raise ValueError('延迟不能为负')

    def delay_for(self, attempt: int) -> float:
        """Delay before retry #attempt (1-based count of completed attempts)."""
        value = self.base_delay * (self.multiplier ** max(0, attempt - 1))
        return float(min(self.max_delay, value))

    def as_dict(self) -> dict[str, Any]:
        return {'schema': SCHEMA, 'max_attempts': self.max_attempts,
                'base_delay': self.base_delay, 'multiplier': self.multiplier,
                'max_delay': self.max_delay}


class RetryExhausted(RuntimeError):
    def __init__(self, label: str, attempts: int, history: Sequence[dict[str, Any]]) -> None:
        super().__init__(f'{label}: {attempts} 次尝试后仍失败（有界重试已耗尽）')
        self.label = label
        self.attempts = attempts
        self.history = list(history)


def run_with_retry(
    fn: Callable[[], Any],
    *,
    policy: RetryPolicy | None = None,
    audit: AuditLog | None = None,
    label: str = 'operation',
    sleep: Callable[[float], None] | None = None,
) -> Any:
    """Call ``fn`` at most ``policy.max_attempts`` times, auditing each attempt."""
    policy = policy or RetryPolicy()
    sleeper = sleep if sleep is not None else (lambda _: None)
    history: list[dict[str, Any]] = []
    for attempt in range(1, policy.max_attempts + 1):
        try:
            result = fn()
            history.append({'attempt': attempt, 'status': 'ok'})
            if audit:
                audit.append('retry', label, {'attempt': attempt, 'status': 'ok',
                                              'policy': policy.as_dict()})
            return result
        except Exception as exc:
            history.append({'attempt': attempt, 'status': 'failed',
                             'error': f'{type(exc).__name__}: {exc}'})
            if audit:
                audit.append('retry', label, {'attempt': attempt, 'status': 'failed',
                                              'error': f'{type(exc).__name__}: {exc}',
                                              'will_retry': attempt < policy.max_attempts})
            if attempt >= policy.max_attempts:
                break
            sleeper(policy.delay_for(attempt))
    raise RetryExhausted(label, policy.max_attempts, history)
