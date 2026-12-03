"""Five-level behavioral anchors and veto definitions (loaded from JSON).

The JSON file ``rubric_anchors.json`` is the single source of truth so the
anchors shown to a judge and the anchors checked by tests cannot drift.

IMPORTANT (design discipline):
    Weights below are INITIAL BUSINESS POLICY PARAMETERS.  They were NOT
    learned from internal TapTap data; no internal TapTap data was used.
    A sensitivity analysis on an independent test set is REQUIRED before any
    weight is treated as stable.  All scores are proxy signals, never
    approvals, publication, or production promotion.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ops_eval.schemas import RubricDimension

SCHEMA = 'opseval-rubrics-v0.1'
ANCHORS_PATH = Path(__file__).with_name('rubric_anchors.json')
SCALE_MIN, SCALE_MAX = 0, 4


def _load() -> dict[str, Any]:
    with ANCHORS_PATH.open('r', encoding='utf-8') as fh:
        return json.load(fh)


DATA: dict[str, Any] = _load()
POLICY_NOTICE: dict[str, Any] = DATA['policy_notice']
WEIGHTS_ARE_INITIAL_BUSINESS_POLICY_PARAMETERS: bool = bool(
    POLICY_NOTICE['weights_are_initial_business_policy_parameters'])
LEARNED_FROM_INTERNAL_TAPTAP_DATA: bool = bool(
    POLICY_NOTICE['learned_from_internal_taptap_data'])
SENSITIVITY_ANALYSIS_REQUIRED: bool = bool(
    POLICY_NOTICE['sensitivity_analysis_required'])

# One role owns each dimension; role = strategy, not deployment.
ROLE_DIMENSIONS: dict[str, tuple[str, ...]] = {}
for _rubric in DATA['rubrics']:
    for _dim in _rubric['dimensions']:
        ROLE_DIMENSIONS[_dim['role']] = ROLE_DIMENSIONS.get(_dim['role'], ()) + (_dim['name'],)

DIMENSION_LABELS: dict[str, str] = {
    d['name']: d['label'] for r in DATA['rubrics'] for d in r['dimensions']
}

RUBRICS: dict[str, tuple[RubricDimension, ...]] = {
    rubric['rubric_id']: tuple(
        RubricDimension(
            name=d['name'],
            weight=float(d['weight']),
            role=d['role'],
            anchors={str(k): str(v) for k, v in d['anchors'].items()},
            veto=bool(d.get('veto', False)),
        )
        for d in rubric['dimensions']
    )
    for rubric in DATA['rubrics']
}

VETO_DIMENSIONS: tuple[dict[str, Any], ...] = tuple(DATA['veto_dimensions'])
VETO_CODES: tuple[str, ...] = tuple(v['code'] for v in VETO_DIMENSIONS)
VETO_POLICY: dict[str, Any] = DATA['veto_policy']


def anchors_path() -> str:
    return str(ANCHORS_PATH)


def anchors_sha256() -> str:
    """Content hash for panel/experiment versioning."""
    return hashlib.sha256(ANCHORS_PATH.read_bytes()).hexdigest()


def get_rubric(rubric_id: str) -> tuple[RubricDimension, ...]:
    try:
        return RUBRICS[rubric_id]
    except KeyError as exc:
        raise KeyError(f'未知 rubric: {rubric_id}') from exc


def weights(rubric_id: str) -> dict[str, float]:
    return {d.name: d.weight for d in get_rubric(rubric_id)}


def weight_sum(rubric_id: str) -> float:
    return sum(d.weight for d in get_rubric(rubric_id))


def all_weights_sum_to_one(tolerance: float = 1e-9) -> bool:
    return all(abs(weight_sum(rid) - 1.0) <= tolerance for rid in RUBRICS)


def dimension_index() -> dict[str, RubricDimension]:
    return {d.name: d for dims in RUBRICS.values() for d in dims}


def anchor_block(rubric_id: str) -> str:
    """Human/model-readable anchor text for a judging prompt."""
    lines: list[str] = []
    for dim in get_rubric(rubric_id):
        lines.append(f"- {dim.name} ({DIMENSION_LABELS[dim.name]}, "
                     f"weight={dim.weight:.0%}, owner_role={dim.role}):")
        for level in ('0', '1', '2', '3', '4'):
            lines.append(f"    {level}: {dim.anchors[level]}")
    return '\n'.join(lines)


def sensitivity_analysis_note() -> str:
    return str(POLICY_NOTICE['text'])


__all__ = [
    'SCHEMA', 'DATA', 'POLICY_NOTICE', 'RUBRICS', 'VETO_DIMENSIONS',
    'VETO_CODES', 'VETO_POLICY', 'ROLE_DIMENSIONS', 'DIMENSION_LABELS',
    'SCALE_MIN', 'SCALE_MAX',
    'WEIGHTS_ARE_INITIAL_BUSINESS_POLICY_PARAMETERS',
    'LEARNED_FROM_INTERNAL_TAPTAP_DATA', 'SENSITIVITY_ANALYSIS_REQUIRED',
    'anchors_path', 'anchors_sha256', 'get_rubric', 'weights', 'weight_sum',
    'all_weights_sum_to_one', 'dimension_index', 'anchor_block',
    'sensitivity_analysis_note',
]
