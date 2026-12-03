"""LiveBench: append-only future test pool for newly observed public events.

Each append freezes the capture time and payload hash; observations are never
rewritten.  No network calls happen here — callers supply the public event
payload they captured.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping

from ..store import OpsEvalStore, content_hash
from ._common import make_case, stable_hash

_SPLIT = 'live'


@dataclass(frozen=True)
class FrozenCapture:
    observation_id: str
    event_id: str
    captured_at: str
    payload: dict[str, Any]
    content_sha256: str
    source: str = 'public_event'
    note: str = ''
    synthetic: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            'observation_id': self.observation_id, 'event_id': self.event_id,
            'captured_at': self.captured_at, 'payload': self.payload,
            'content_sha256': self.content_sha256, 'source': self.source,
            'note': self.note, 'synthetic': self.synthetic,
        }


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class LiveBench:
    """Append-only registry of newly observed events."""

    def __init__(self, store: OpsEvalStore | None = None, *,
                 clock: Callable[[], str] | None = None) -> None:
        self.store = store
        self._clock = clock or utc_now
        self._captures: list[FrozenCapture] = []
        if store is not None:
            self._load_from_store()

    def _load_from_store(self) -> None:
        assert self.store is not None
        for row in self.store.rows('prospective_observations'):
            body = row.get('body')
            if isinstance(body, str):
                import json
                body = json.loads(body)
            self._captures.append(FrozenCapture(**body))

    def _observation_id(self, event_id: str, digest: str) -> str:
        return f'{event_id}:{digest[:16]}'

    def append_event(self, event: Mapping[str, Any], *, captured_at: str | None = None,
                     source: str = 'public_event', note: str = '') -> FrozenCapture:
        """Append one frozen observation; identical captures are idempotent."""
        payload = dict(event)
        event_id = str(payload.get('event_id') or stable_hash(payload)[:12])
        frozen_at = str(captured_at or self._clock())
        digest = content_hash({'event': payload, 'captured_at': frozen_at,
                               'source': source})
        observation_id = self._observation_id(event_id, digest)
        existing = next((c for c in self._captures
                         if c.observation_id == observation_id), None)
        if existing is not None:
            return existing  # append-only: never overwrite a frozen capture
        capture = FrozenCapture(
            observation_id=observation_id, event_id=event_id,
            captured_at=frozen_at, payload=payload, content_sha256=digest,
            source=source, note=note,
            synthetic=bool(payload.get('synthetic', True)),
        )
        if self.store is not None:
            self.store.append('prospective_observations',
                              observation_id=observation_id, event_id=event_id,
                              body=capture.as_dict())
        self._captures.append(capture)
        return capture

    def observations(self, event_id: str | None = None) -> list[FrozenCapture]:
        if event_id is None:
            return list(self._captures)
        return [c for c in self._captures if c.event_id == event_id]

    def all(self) -> list[FrozenCapture]:
        return list(self._captures)

    def freeze_observation(self, capture: FrozenCapture) -> FrozenCapture:
        """Return an immutable copy; the frozen capture time is preserved."""
        return FrozenCapture(**capture.as_dict())

    def future_pool(self, *, task_type: str = 'live_bench',
                    version: str = 'v1') -> list:
        """Materialize frozen observations as future-test-pool cases."""
        out = []
        for capture in self._captures:
            out.append(make_case(
                case_id=f'LIVE-{capture.observation_id}',
                event_id=capture.event_id, task_type=task_type, grade='G1',
                inputs={
                    'synthetic': capture.synthetic,
                    'source_type': 'live_public_event',
                    'event': capture.payload,
                    'frozen_capture_time': capture.captured_at,
                    'observation_id': capture.observation_id,
                    'source': capture.source,
                },
                expected={'in_future_test_pool': True,
                          'frozen_capture_time': capture.captured_at},
                split=_SPLIT, version=version, frozen=True,
            ))
        return out

    def integrity_check(self) -> bool:
        """Every stored capture must keep its original hash and timestamp."""
        for capture in self._captures:
            expected = content_hash({
                'event': capture.payload,
                'captured_at': capture.captured_at,
                'source': capture.source,
            })
            if expected != capture.content_sha256:
                raise ValueError(f'冻结捕获哈希不匹配: {capture.observation_id}')
        return True


__all__ = ['LiveBench', 'FrozenCapture', 'utc_now']
