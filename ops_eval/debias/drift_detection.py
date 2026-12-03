"""Judge drift detection with version lock and recertification trigger.

A frozen anchor set is re-run periodically.  Any anchor decision flip, metric
move beyond tolerance, missing anchor, or judge/model version change locks the
judge out until recertification.  Snapshots and versions are content-hashed so
a certification can be replayed against exactly the same anchors.
"""
from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

from .common import sha256

DEFAULT_TOLERANCE = 0.05
DEFAULT_MIN_ANCHORS = 5


def _hash_payload(payload: Any) -> str:
    return sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str))


def freeze_anchors(
    anchors: Sequence[Mapping[str, Any]],
    *, version: str, judge_versions: Mapping[str, str],
    tolerance: float = DEFAULT_TOLERANCE,
    min_anchors: int = DEFAULT_MIN_ANCHORS,
) -> dict[str, Any]:
    """Create a version-locked anchor snapshot (no model calls)."""
    normalized = [dict(a) for a in anchors]
    return {
        'schema': 'opseval-drift-snapshot-v0.1',
        'version': version, 'anchors': normalized,
        'n_anchors': len(normalized),
        'anchor_sha256': _hash_payload(normalized),
        'judge_versions': dict(judge_versions),
        'version_lock_sha256': _hash_payload(dict(judge_versions)),
        'tolerance': tolerance, 'min_anchors': min_anchors,
        'note': '固定锚点与模型版本一并锁定；漂移或版本变化均触发重新认证。',
    }


def version_lock_check(snapshot: Mapping[str, Any],
                       current_versions: Mapping[str, str]) -> dict[str, Any]:
    """Report added/removed/changed judge versions against a snapshot."""
    old = dict(snapshot.get('judge_versions') or {})
    new = dict(current_versions or {})
    changed = [key for key in sorted(set(old) | set(new)) if old.get(key) != new.get(key)]
    return {'changed': changed, 'n_changed': len(changed),
            'locked_sha256': snapshot.get('version_lock_sha256'),
            'current_sha256': _hash_payload(new), 'version_changed': bool(changed)}


def check_drift(
    current: Sequence[Mapping[str, Any]],
    snapshot: Mapping[str, Any],
    *, current_versions: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Re-run fixed anchors and decide whether recertification is required."""
    anchors = list(snapshot.get('anchors') or [])
    by_id = {str(a.get('anchor_id')): a for a in anchors}
    current_by_id = {str(a.get('anchor_id')): a for a in current}
    tolerance = float(snapshot.get('tolerance', DEFAULT_TOLERANCE))
    min_anchors = int(snapshot.get('min_anchors', DEFAULT_MIN_ANCHORS))
    details: list[dict[str, Any]] = []
    reasons: list[str] = []
    for anchor_id, reference in by_id.items():
        now = current_by_id.get(anchor_id)
        if now is None:
            details.append({'anchor_id': anchor_id, 'missing': True})
            reasons.append(f'missing_anchor:{anchor_id}')
            continue
        ref_decision = reference.get('decision')
        now_decision = now.get('decision')
        flipped = (ref_decision is not None and now_decision is not None
                   and ref_decision != now_decision)
        ref_metric = reference.get('metric')
        now_metric = now.get('metric')
        delta = (abs(float(now_metric) - float(ref_metric))
                 if ref_metric is not None and now_metric is not None else None)
        moved = delta is not None and delta > tolerance
        details.append({'anchor_id': anchor_id, 'reference_decision': ref_decision,
                        'current_decision': now_decision, 'decision_flipped': flipped,
                        'reference_metric': ref_metric, 'current_metric': now_metric,
                        'delta': delta, 'out_of_tolerance': moved})
        if flipped:
            reasons.append(f'decision_flip:{anchor_id}')
        if moved:
            reasons.append(f'metric_drift:{anchor_id}')
    extra = sorted(set(current_by_id) - set(by_id))
    if extra:
        reasons.append('unexpected_anchor_ids')
    lock = version_lock_check(snapshot, current_versions) if current_versions is not None else None
    if lock and lock['version_changed']:
        reasons.append('judge_version_changed')
    insufficient = len(by_id) < min_anchors
    if insufficient:
        reasons.append('insufficient_anchors')
    drift_detected = bool(reasons)
    result = {
        'per_anchor': details, 'n_anchors': len(by_id), 'n_compared': len(details),
        'n_missing': sum(1 for d in details if d.get('missing')),
        'n_flipped': sum(1 for d in details if d.get('decision_flipped')),
        'n_out_of_tolerance': sum(1 for d in details if d.get('out_of_tolerance')),
        'tolerance': tolerance, 'min_anchors': min_anchors,
        'version_lock': lock, 'reasons': reasons,
        'drift_detected': drift_detected,
        'recertification_triggered': drift_detected,
        'certification_valid': not drift_detected,
        'content_sha256_current': _hash_payload([dict(a) for a in current]),
        'content_sha256_locked': snapshot.get('anchor_sha256'),
        'note': '漂移或版本变化立即吊销认证；不得跳过重新认证继续Auto OpsEval。',
    }
    return result
