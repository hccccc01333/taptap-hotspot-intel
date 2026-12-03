"""Per-model call quotas for the autonomous evaluation pool.

A reservation is counted *before* the request (crash-safe) and remains counted
after a failure, so repeated retries cannot bypass a cap. When a limit is
reached, the task is held and that judge is stopped. There is no paid
conversion and no lowering of evaluation standards.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Mapping

from .errors import FreeOnlyViolation, QuotaExhausted
from .model_registry import get_model

STATES = frozenset({'ok', 'failed', 'cancelled'})


@dataclass(frozen=True)
class Reservation:
    reservation_id: str
    model_id: str
    event_id: str
    session: str
    reserved_at: str
    status: str = 'reserved'

    def as_dict(self) -> dict[str, object]:
        return {'reservation_id': self.reservation_id, 'model_id': self.model_id,
                'event_id': self.event_id, 'session': self.session,
                'reserved_at': self.reserved_at, 'status': self.status}


@dataclass(frozen=True)
class HeldTask:
    model_id: str
    event_id: str
    session: str
    reason: str
    held_at: str
    action: str = 'hold_task'
    stop_judge: bool = True
    paid_fallback: bool = False
    standards_relaxed: bool = False

    def as_dict(self) -> dict[str, object]:
        return {'model_id': self.model_id, 'event_id': self.event_id,
                'session': self.session, 'reason': self.reason, 'held_at': self.held_at,
                'action': self.action, 'stop_judge': self.stop_judge,
                'paid_fallback': self.paid_fallback,
                'standards_relaxed': self.standards_relaxed}


@dataclass
class QuotaManager:
    """In-memory, auditable quota ledger (limits are explicit per model id)."""

    limits: dict[str, int | None] = field(default_factory=dict)
    default_limit: int | None = None
    audit: Any | None = None  # duck-typed AuditLog; avoid an import cycle

    def __post_init__(self) -> None:
        for model_id, limit in self.limits.items():
            if limit is not None and (not isinstance(limit, int) or limit < 0):
                raise ValueError(f'{model_id} 的限额必须是非负整数或 None')
        if self.default_limit is not None and (
                not isinstance(self.default_limit, int) or self.default_limit < 0):
            raise ValueError('default_limit 必须是非负整数或 None')
        self._used: dict[str, int] = {}
        self._reservations: dict[str, Reservation] = {}
        self._held: list[HeldTask] = []

    def set_limit(self, model_id: str, limit: int | None) -> None:
        if limit is not None and (not isinstance(limit, int) or limit < 0):
            raise ValueError('限额必须是非负整数或 None')
        self.limits[str(model_id)] = limit

    def limit_for(self, model_id: str) -> int | None:
        return self.limits.get(model_id, self.default_limit)

    def usage(self, model_id: str) -> dict[str, object]:
        limit = self.limit_for(model_id)
        used = self._used.get(model_id, 0)
        return {'model_id': model_id, 'used': used, 'limit': limit,
                'remaining': None if limit is None else max(0, limit - used),
                'exhausted': bool(limit is not None and used >= limit)}

    def held_tasks(self) -> tuple[HeldTask, ...]:
        return tuple(self._held)

    def reserve(self, model_id: str, event_id: str, *,
                session: str = '') -> Reservation:
        """Count one call before it happens; hold the task when quota is gone."""
        spec = get_model(model_id)  # unregistered / paid ids fail closed here
        if spec.training:
            raise FreeOnlyViolation(f'{model_id} 的训练条款不允许用于评测语料')
        limit = self.limit_for(model_id)
        used = self._used.get(model_id, 0)
        if limit is not None and used >= limit:
            held = HeldTask(model_id=model_id, event_id=event_id, session=session,
                            reason=f'quota_exhausted used={used} limit={limit}',
                            held_at=time.strftime('%Y-%m-%dT%H:%M:%S%z'))
            self._held.append(held)
            if self.audit is not None:
                self.audit.record(model_id=model_id, model_version=spec.version,
                                  family=spec.family, event_id=event_id, session=session,
                                  status='held', reason=held.reason, source='quota_manager')
            raise QuotaExhausted(model_id, event_id, limit, reason=held.reason)
        self._used[model_id] = used + 1
        reservation = Reservation(reservation_id='quota_' + uuid.uuid4().hex[:20],
                                  model_id=model_id, event_id=event_id, session=session,
                                  reserved_at=time.strftime('%Y-%m-%dT%H:%M:%S%z'))
        self._reservations[reservation.reservation_id] = reservation
        return reservation

    def finalize(self, reservation_id: str, *, status: str = 'ok',
                 usage: Mapping[str, Any] | None = None, error: str = '') -> Reservation:
        """Close a reservation. A failed call still consumes its reservation."""
        if status not in STATES:
            raise ValueError(f'未知的最终状态: {status}')
        prior = self._reservations.get(reservation_id)
        if prior is None:
            raise KeyError(f'未知 reservation_id: {reservation_id}')
        final = Reservation(reservation_id=prior.reservation_id, model_id=prior.model_id,
                            event_id=prior.event_id, session=prior.session,
                            reserved_at=prior.reserved_at, status=status)
        self._reservations[reservation_id] = final
        return final

    def snapshot(self) -> dict[str, object]:
        return {'usage': {mid: self.usage(mid) for mid in sorted(
                    set(self.limits) | set(self._used))},
                'held': [item.as_dict() for item in self._held],
                'reservations': {rid: item.as_dict()
                                 for rid, item in sorted(self._reservations.items())}}
