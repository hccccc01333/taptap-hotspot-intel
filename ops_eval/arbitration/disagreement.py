"""Extract concrete disputed points from proxy judgments.

A dispute is a score/flag conflict between independent judges.  Extraction
never resolves it and never forces a decision: ``resolution`` stays None.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ..evaluation.common import PROXY_NOTE, finite_float, proxy_authorization
from ..schemas import RubricDimension

SCHEMA = 'opseval-disagreement-v0.1'
DEFAULT_SPREAD_THRESHOLD = 1.0  # one rubric point on the 0..4 scale


@dataclass(frozen=True)
class Dispute:
    dispute_id: str
    topic: str
    positions: tuple[dict[str, Any], ...]
    severity: str
    critical: bool
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            'dispute_id': self.dispute_id, 'topic': self.topic,
            'positions': [dict(item) for item in self.positions],
            'severity': self.severity, 'critical': self.critical,
            'reason': self.reason,
            'resolution': None, 'forced': False, 'proxy_only': True,
        }


def _dimensions(dimensions: Any) -> dict[str, Any]:
    if isinstance(dimensions, Mapping):
        return dict(dimensions)
    if isinstance(dimensions, Sequence) and not isinstance(dimensions, (str, bytes)):
        return {getattr(item, 'name', str(index)): item for index, item in enumerate(dimensions)}
    return {}


def extract(judgments: Sequence[Any], *, artifact_id: str = '',
            dimensions: Any = (), spread_threshold: float = DEFAULT_SPREAD_THRESHOLD,
            scale: float = 4.0) -> dict[str, Any]:
    dim_map = _dimensions(dimensions)
    by_topic: dict[str, list[tuple[Any, str, float, str]]] = {}
    failures: list[dict[str, str]] = []
    flag_counts: dict[str, list[str]] = {}
    families: set[str] = set()
    for judgment in judgments:
        judge_id = str(getattr(judgment, 'judge_model', '') or 'unknown')
        family = str(getattr(judgment, 'judge_family', '') or 'unknown')
        if family:
            families.add(family)
        if not bool(getattr(judgment, 'valid', True)) or str(
                getattr(judgment, 'verdict', '') or '').lower() in ('invalid', 'abstain'):
            failures.append({'judge': judge_id, 'reason': 'invalid_or_failed_call'})
            continue
        scores = getattr(judgment, 'scores', None)
        reasons = getattr(judgment, 'reasons', None) if isinstance(getattr(judgment, 'reasons', None), Mapping) else {}
        if isinstance(scores, Mapping):
            for topic, raw in scores.items():
                by_topic.setdefault(str(topic), []).append(
                    (judge_id, family, finite_float(raw) / (scale or 4.0) * 4.0,
                     str(reasons.get(str(topic), ''))[:300]))
        for flag in (getattr(judgment, 'flagged_issues', None) or ()):
            flag_counts.setdefault(str(flag), []).append(family or judge_id)

    disputes: list[Dispute] = []
    for topic, rows in sorted(by_topic.items()):
        values = [row[2] for row in rows]
        spread = max(values) - min(values) if len(values) >= 2 else 0.0
        flagged_conflict = len({row[1] for row in rows}) >= 2 and spread >= spread_threshold
        if not flagged_conflict:
            continue
        positions = tuple({'judge_id': row[0], 'family': row[1],
                           'value': round(row[2], 4), 'reason': row[3]}
                          for row in rows)
        spec = dim_map.get(topic)
        critical = bool(spec.get('veto', False)) if isinstance(spec, Mapping) else bool(getattr(spec, 'veto', False))
        severity = 'major' if spread >= 2.0 or min(values) <= 1.0 else 'minor'
        disputes.append(Dispute(
            dispute_id=f'{artifact_id or "artifact"}:{topic}',
            topic=topic, positions=positions, severity=severity, critical=critical,
            reason=f'跨家族评分分歧 {spread:.2f}（阈值 {spread_threshold:.2f}）'))

    for flag, families_for_flag in sorted(flag_counts.items()):
        if len(set(families_for_flag)) >= 2:
            disputes.append(Dispute(
                dispute_id=f'{artifact_id or "artifact"}:flag:{flag}',
                topic=f'flag:{flag}',
                positions=tuple({'judge_id': '', 'family': family, 'value': None,
                                 'reason': flag} for family in sorted(set(families_for_flag))),
                severity='minor', critical=False,
                reason='两个及以上独立家族标记了同一问题'))

    return {
        'schema': SCHEMA,
        'artifact_id': artifact_id,
        'disputes': [item.as_dict() for item in disputes],
        'model_call_failures': failures,
        'judge_count': len({str(getattr(j, 'judge_model', '')) for j in judgments}),
        'family_count': len(families),
        'resolution': None,
        'forced': False,
        'proxy_only': True,
        'authorization': proxy_authorization(),
        'note': ('仅抽取分歧，不裁决、不强迫一致。' + PROXY_NOTE),
    }
