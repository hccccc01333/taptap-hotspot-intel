"""Listwise ranking of creative candidates under a single hotspot.

Rankings are proxy orderings, not acceptance decisions.  Unqualified
candidates stay in the full ordering but are excluded from the qualified
ordering, and rank stability across independent families is reported.
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from .common import PROXY_NOTE, proxy_authorization

SCHEMA = 'opseval-listwise-v0.1'
STABILITY_FLOOR = 0.8  # initial business parameter requiring validation


def _parse_ranking(judgment: Any, ids: Sequence[str]) -> dict[str, float] | None:
    if not bool(getattr(judgment, 'valid', True)):
        return None
    if str(getattr(judgment, 'verdict', '') or '').lower() in ('invalid', 'abstain'):
        return None
    scores = getattr(judgment, 'scores', None)
    if isinstance(scores, Mapping) and all(str(key) in ids for key in scores):
        try:
            return {str(key): float(scores[key]) for key in scores}
        except (TypeError, ValueError):
            return None
    reasons = getattr(judgment, 'reasons', None)
    ordering = reasons.get('ordering') or reasons.get('ranking') if isinstance(reasons, Mapping) else None
    if isinstance(ordering, str):
        parts = [part.strip() for part in ordering.replace('>', ',').split(',') if part.strip()]
        parts = [part for part in parts if part in ids]
        if len(parts) == len(ids):
            return {part: float(index + 1) for index, part in enumerate(parts)}
    return None


def _pearson(left: Sequence[float], right: Sequence[float]) -> float:
    if len(left) != len(right) or len(left) < 2:
        return 0.0
    mean_l = sum(left) / len(left)
    mean_r = sum(right) / len(right)
    num = sum((a - mean_l) * (b - mean_r) for a, b in zip(left, right))
    den_l = math.sqrt(sum((a - mean_l) ** 2 for a in left))
    den_r = math.sqrt(sum((b - mean_r) ** 2 for b in right))
    return num / (den_l * den_r) if den_l and den_r else 0.0


def rank(candidates: Sequence[Any], *,
         judgments_by_model: Mapping[str, Sequence[Any]] | None = None,
         pointwise_map: Mapping[str, Any] | None = None,
         hotspot: Mapping[str, Any] | None = None,
         generator_families: Mapping[str, str] | None = None,
         min_models: int = 2) -> dict[str, Any]:
    judgments_by_model = dict(judgments_by_model or {})
    pointwise_map = dict(pointwise_map or {})
    generator_families = dict(generator_families or {})
    for candidate in candidates:
        cid = str(getattr(candidate, 'artifact_id', ''))
        generator_families.setdefault(cid, str(getattr(candidate, 'generator_family', '') or ''))
    generators = {family for family in generator_families.values() if family}
    ids = [str(getattr(item, 'artifact_id', '')) for item in candidates]
    if len(set(ids)) != len(ids):
        raise ValueError('候选 artifact_id 不能重复')

    per_model: dict[str, dict[str, float]] = {}
    rejected: list[dict[str, str]] = []
    for model, judgments in judgments_by_model.items():
        family = str(next((getattr(j, 'judge_family', '') for j in judgments
                           if getattr(j, 'judge_family', '')), 'unknown'))
        if family and family in generators:
            rejected.append({'judge': model, 'reason': 'self_preference_guard'})
            continue
        parsed = [item for judgment in judgments
                  if (item := _parse_ranking(judgment, ids)) is not None]
        if not parsed:
            rejected.append({'judge': model, 'reason': 'invalid_or_failed_call'})
            continue
        # Average repeated runs of the same model, then normalize to 1..n ranks.
        combined: dict[str, float] = {}
        for cid in ids:
            combined[cid] = sum(item[cid] for item in parsed if cid in item) / len(parsed)
        per_model[model] = combined

    if not ids:
        full_order: list[str] = []
        avg_rank: dict[str, float] = {}
    else:
        avg_rank = {cid: sum(values[cid] for values in per_model.values()) / len(per_model)
                    if per_model else float('inf') for cid in ids}
        full_order = sorted(ids, key=lambda cid: (avg_rank[cid], cid))

    def qualified(cid: str) -> bool:
        value = pointwise_map.get(cid)
        if value is None:
            return False
        as_dict = getattr(value, 'as_dict', None)
        row = dict(as_dict()) if callable(as_dict) else dict(value) if isinstance(value, Mapping) else {}
        return bool(row.get('business_qualified', False))

    qualified_order = [cid for cid in full_order if qualified(cid)]
    correlations: list[float] = []
    model_ids = sorted(per_model)
    for index, left in enumerate(model_ids):
        for right in model_ids[index + 1:]:
            vector_l = [per_model[left][cid] for cid in ids]
            vector_r = [per_model[right][cid] for cid in ids]
            correlations.append(_pearson(vector_l, vector_r))
    variance: dict[str, float] = {}
    for cid in ids:
        values = [per_model[model][cid] for model in model_ids]
        if len(values) >= 2:
            mean = sum(values) / len(values)
            variance[cid] = round(sum((value - mean) ** 2 for value in values) / len(values), 6)
        else:
            variance[cid] = 0.0
    stable = (len(per_model) >= min_models and bool(correlations)
              and min(correlations) >= STABILITY_FLOOR)
    abstain = len(per_model) < min_models

    return {
        'schema': SCHEMA,
        'hotspot': dict(hotspot or {}),
        'full_ranking': full_order,
        'qualified_ranking': qualified_order,
        'excluded_unqualified': [cid for cid in full_order if not qualified(cid)],
        'average_rank': {cid: (round(value, 6) if math.isfinite(value) else None)
                         for cid, value in avg_rank.items()},
        'per_model_rankings': per_model,
        'rejected_judges': rejected,
        'stability': {
            'stable': stable,
            'abstain': abstain,
            'pairwise_spearman': [round(value, 6) for value in correlations],
            'mean_spearman': round(sum(correlations) / len(correlations), 6) if correlations else None,
            'min_spearman': round(min(correlations), 6) if correlations else None,
            'rank_variance': variance,
            'models_used': model_ids,
            'note': '名次稳定只表示代理排序一致，不代表客观正确概率。',
        },
        'consensus_is_probability': False,
        'objective_probability': None,
        'proxy_only': True,
        'authorization': proxy_authorization(),
        'note': PROXY_NOTE,
    }
