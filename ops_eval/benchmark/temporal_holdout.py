"""Temporal holdout: events published *after* the knowledge version cutoff.

Cases built from those events are frozen into the ``temporal_holdout`` split and
must never appear in development/calibration/validation.  All decisions are
deterministic and offline.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from ._common import make_case, stable_hash

_SPLIT = 'temporal_holdout'


@dataclass(frozen=True)
class KnowledgeVersion:
    """Frozen knowledge snapshot used to decide what counts as 'new'."""
    version: str
    knowledge_cutoff: str          # ISO datetime/date; events strictly newer
    source: str = ''
    content_sha256: str = ''

    def as_dict(self) -> dict[str, Any]:
        return {
            'version': self.version, 'knowledge_cutoff': self.knowledge_cutoff,
            'source': self.source, 'content_sha256': self.content_sha256,
        }


def parse_time(value: str) -> datetime:
    """Parse an ISO timestamp/date; naive values are treated as UTC."""
    if not value:
        raise ValueError('空时间值')
    text = str(value).strip().replace('Z', '+00:00')
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f'无法解析时间: {value!r}') from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def event_capture_time(event: Mapping[str, Any]) -> str:
    """Read a frozen capture time from an event or benchmark-case inputs."""
    inputs = event.get('inputs', event)
    for key in ('captured_at', 'frozen_capture_time', 'published_at',
                'timestamp', 'created_at'):
        value = inputs.get(key)
        if value:
            return str(value)
    nested = inputs.get('event') or {}
    if isinstance(nested, Mapping):
        for key in ('captured_at', 'published_at', 'timestamp'):
            if nested.get(key):
                return str(nested[key])
    return ''


def is_temporal_event(event: Mapping[str, Any],
                      version: KnowledgeVersion) -> bool:
    captured = event_capture_time(event)
    if not captured:
        return False  # no frozen time -> cannot claim temporal novelty
    try:
        return parse_time(captured) > parse_time(version.knowledge_cutoff)
    except ValueError:
        return False


def select_temporal_events(events: Iterable[Mapping[str, Any]],
                           version: KnowledgeVersion,
                           target_count: int) -> list[dict[str, Any]]:
    """Newest events first; deterministic tie-break by event id."""
    if target_count <= 0:
        return []
    candidates = [dict(e) for e in events if is_temporal_event(e, version)]
    # Stable sort: first tie-break by id, then primary key by time descending.
    candidates.sort(key=lambda e: str(e.get('event_id', '')))
    candidates.sort(key=lambda e: parse_time(event_capture_time(e)),
                    reverse=True)
    return candidates[:target_count]


class TemporalHoldout:
    """Build and validate the temporal holdout split."""

    def __init__(self, version: KnowledgeVersion) -> None:
        self.version = version

    def build(self, events: Iterable[Mapping[str, Any]], *,
              target_count: int, task_type: str = 'temporal_holdout',
              version: str = 'v1') -> list:
        selected = select_temporal_events(events, self.version, target_count)
        cases = []
        for event in selected:
            event_id = str(event.get('event_id') or stable_hash(event)[:12])
            cases.append(make_case(
                case_id=f'TEMP-{event_id}', event_id=event_id,
                task_type=task_type, grade='G1',
                inputs={
                    'synthetic': bool(event.get('synthetic', True)),
                    'source_type': event.get('source_type', 'public_event'),
                    'event': event,
                    'captured_at': event_capture_time(event),
                    'knowledge_version': self.version.as_dict(),
                },
                expected={'is_newer_than_knowledge': True},
                split=_SPLIT, version=version, frozen=True,
            ))
        return cases

    def validate_no_leakage(self, cases: Iterable[Any]) -> bool:
        """Reject any temporal event that is not actually newer than cutoff."""
        for case in cases:
            if getattr(case, 'split', None) != _SPLIT:
                continue
            if not is_temporal_event(case.inputs, self.version):
                raise ValueError(
                    f'时间留出泄漏: {case.case_id} 不晚于知识版本 '
                    f'{self.version.knowledge_cutoff}')
        return True


__all__ = ['KnowledgeVersion', 'TemporalHoldout', 'is_temporal_event',
           'select_temporal_events', 'event_capture_time', 'parse_time']
