"""Monotonic-calibrated weighted fusion of proxy judge scores.

    S = sum_d w_d * sum_j v_(j,d) * s_tilde_(j,d)

``s_tilde`` is a monotone calibration of a raw rubric score into [0, 1];
``v_(j,d)`` is a non-negative judge weight whose *per-family total* is capped
so one model family cannot dominate a dimension.  For creative dimensions
without reliable gold labels we fall back to conservative cross-family equal
weighting and report both disagreement and a sensitivity band.

Agreement between models is reported as a consensus *strength*, never as an
objective probability of correctness.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .common import (PROXY_NOTE, clamp, finite_float, isotonic,
                     monotone_calibrate, proxy_authorization)

SCHEMA = 'opseval-aggregation-v0.1'
DEFAULT_FAMILY_CAP = 0.5
# Creative/growth dimensions have no reliable gold labels: use conservative
# cross-family equal weighting for them (names mirror rubric_anchors.json).
DEFAULT_CONSERVATIVE = frozenset({
    'creativity', 'novelty', 'engagement', 'emotional_resonance', 'shareability',
    'taptap_fit', 'hotspot_integration', 'player_appeal', 'originality',
    'usability', 'growth_fit', 'growth_appeal', 'growth_differentiation',
    'participation', 'intel_differentiation', 'decision_value', 'ops_value',
})


@dataclass(frozen=True)
class JudgeSignal:
    judge_id: str
    family: str
    dimension: str
    raw_score: float
    reliability: float = 1.0

    def as_dict(self) -> dict[str, Any]:
        return {'judge_id': self.judge_id, 'family': self.family,
                'dimension': self.dimension,
                'raw_score': finite_float(self.raw_score),
                'reliability': finite_float(self.reliability, 1.0)}


def _weight(spec: Any) -> float:
    if isinstance(spec, Mapping):
        value = spec.get('weight', 1.0)
    else:
        value = getattr(spec, 'weight', spec)
    value = finite_float(value, 1.0)
    return max(0.0, value)


def _veto(spec: Any) -> bool:
    if isinstance(spec, Mapping):
        return bool(spec.get('veto', False))
    return bool(getattr(spec, 'veto', False))


def _calibrate_items(items: Sequence[JudgeSignal], scale: float) -> list[float]:
    """Monotone calibration: a higher raw score can never calibrate lower.

    The pool-adjacent-violators pass enforces non-decreasingness explicitly,
    so a calibration change can never invert a judge's ordering.
    """
    if not items:
        return []
    order = sorted(range(len(items)), key=lambda index: items[index].raw_score)
    values = [monotone_calibrate(items[index].raw_score, scale) for index in order]
    adjusted = isotonic(values)
    out = [0.0] * len(items)
    for index, value in zip(order, adjusted):
        out[index] = value
    return out


def signals_from_judgments(judgments: Sequence[Any],
                           *, reliability: Mapping[str, float] | None = None,
                           family_of: Mapping[str, str] | None = None) -> list[JudgeSignal]:
    """Turn Judgment-like rows into the signals used by :func:`fuse`.

    Invalid judgments and non-numeric scores are dropped and counted as model
    call failures by the caller; they never become a verification of content.
    """
    reliability = reliability or {}
    family_of = family_of or {}
    result: list[JudgeSignal] = []
    for judgment in judgments:
        if not bool(getattr(judgment, 'valid', True)):
            continue
        if str(getattr(judgment, 'verdict', '') or '').lower() in ('invalid', 'abstain'):
            continue
        scores = getattr(judgment, 'scores', None) or {}
        if not isinstance(scores, Mapping):
            continue
        judge_id = str(getattr(judgment, 'judge_model', '') or 'unknown')
        family = str(family_of.get(judge_id) or getattr(judgment, 'judge_family', '') or 'unknown')
        rel = finite_float(reliability.get(judge_id, 1.0), 1.0)
        for dimension, raw in scores.items():
            result.append(JudgeSignal(
                judge_id=judge_id, family=family, dimension=str(dimension),
                raw_score=finite_float(raw), reliability=max(0.0, rel)))
    return result


def _family_limited_weights(signals: Sequence[JudgeSignal], family_cap: float
                            ) -> tuple[dict[str, float], set[str], float]:
    """Weights with a hard cap on the total weight of any one family.

    Renormalization is only applied when the capped mass is already >= 1:
    dividing a smaller mass would push a capped family back above the cap.
    When the mass is below 1 the caller assigns the remainder to a neutral
    prior pseudo-judge instead of handing it back to the dominant family.
    """
    weights = {signal.judge_id: max(0.0, signal.reliability) for signal in signals}
    families: dict[str, float] = {}
    for signal in signals:
        families[signal.family] = families.get(signal.family, 0.0) + weights[signal.judge_id]
    capped_families: set[str] = set()
    if len(families) >= 2:
        for signal in signals:
            family = signal.family
            total = families[family]
            if total > family_cap > 0 and total > 0:
                weights[signal.judge_id] *= family_cap / total
                capped_families.add(family)
    total = sum(weights.values())
    if total <= 0:
        equal = 1.0 / len(signals)
        weights = {signal.judge_id: equal for signal in signals}
        total = 1.0
    elif total >= 1.0:
        weights = {key: value / total for key, value in weights.items()}
        total = 1.0
    return weights, capped_families, total


def _equal_family_weights(signals: Sequence[JudgeSignal]) -> dict[str, float]:
    """Conservative fallback: equal family totals, equal judges within family."""
    by_family: dict[str, list[JudgeSignal]] = {}
    for signal in signals:
        by_family.setdefault(signal.family, []).append(signal)
    family_total = 1.0 / len(by_family)
    weights: dict[str, float] = {}
    for items in by_family.values():
        share = family_total / len(items)
        for signal in items:
            weights[signal.judge_id] = share
    return weights


def fuse(signals: Sequence[JudgeSignal],
         dimensions: Mapping[str, Any],
         *, family_cap: float = DEFAULT_FAMILY_CAP,
         conservative_dimensions: frozenset[str] | set[str] | None = None,
         scale: float = 4.0,
         critical_dimensions: Sequence[str] = ()) -> dict[str, Any]:
    """Fuse proxy signals; never return an objective probability."""
    conservative = set(conservative_dimensions or DEFAULT_CONSERVATIVE)
    dimensions = dict(dimensions)
    if not dimensions:
        raise ValueError('rubric 至少要有一个维度')
    family_cap = clamp(finite_float(family_cap, DEFAULT_FAMILY_CAP), 0.01, 1.0)

    dimension_scores: dict[str, float] = {}
    detail: dict[str, dict[str, Any]] = {}
    spreads: list[float] = []

    for name, spec in dimensions.items():
        items = [signal for signal in signals if signal.dimension == name]
        if not items:
            dimension_scores[name] = 0.0
            detail[name] = {'missing': True, 'signals': 0, 'score': 0.0,
                            'family_totals': {}, 'conservative': name in conservative,
                            'weights': {}}
            continue
        is_conservative = name in conservative
        scored_items = list(items)
        if is_conservative:
            weights = _equal_family_weights(items)
            capped: set[str] = set()
        else:
            weights, capped, mass = _family_limited_weights(items, family_cap)
            if mass < 1.0 - 1e-9:
                # Unattributed weight goes to a neutral prior, never back to
                # the family that was capped.
                prior = JudgeSignal('__prior__', '__prior__', name, scale * 0.5, 1.0)
                weights['__prior__'] = 1.0 - mass
                scored_items.append(prior)
        calibrated = _calibrate_items(scored_items, scale)
        score = sum(weights[item.judge_id] * value
                    for item, value in zip(scored_items, calibrated))
        dimension_scores[name] = clamp(score, 0.0, 1.0)
        family_totals: dict[str, float] = {}
        for item in scored_items:
            family_totals[item.family] = family_totals.get(item.family, 0.0) + weights[item.judge_id]
        family_values: dict[str, list[float]] = {}
        for item, value in zip(scored_items, calibrated):
            family_values.setdefault(item.family, []).append(value)
        family_means = {key: sum(values) / len(values)
                        for key, values in family_values.items()}
        spread = max(calibrated) - min(calibrated) if len(calibrated) >= 2 else 0.0
        if len(calibrated) >= 2:
            spreads.append(spread)
        detail[name] = {
            'missing': False,
            'signals': len(items),
            'families': sorted(family_totals),
            'family_totals': {key: round(value, 6) for key, value in family_totals.items()},
            'family_means': {key: round(value, 6) for key, value in family_means.items()},
            'cross_family_disagreement': round(
                max(family_means.values()) - min(family_means.values()), 6)
            if len(family_means) >= 2 else 0.0,
            'weights': {item.judge_id: round(weights[item.judge_id], 6) for item in scored_items},
            'conservative': is_conservative,
            'family_cap_applied': sorted(capped),
            'score': round(clamp(score, 0.0, 1.0), 6),
        }

    available = [name for name in dimensions
                 if not detail[name]['missing']]
    weight_map = {name: _weight(dimensions[name]) for name in dimensions}
    usable_total = sum(weight_map[name] for name in available)
    if usable_total <= 0:
        normalized_weights = {name: 1.0 / len(available) for name in available} if available else {}
    else:
        normalized_weights = {name: weight_map[name] / usable_total for name in available}
    overall = sum(normalized_weights[name] * dimension_scores[name] for name in available)

    # Sensitivity: recompute with conservative equal-family weights everywhere,
    # and with each single family removed in turn.
    alt_scores: dict[str, float] = {}
    for name in available:
        items = [s for s in signals if s.dimension == name]
        weights = _equal_family_weights(items)
        alt_scores[name] = sum(
            weights[signal.judge_id] * value
            for signal, value in zip(items, _calibrate_items(items, scale)))
    alt_overall = sum(normalized_weights[name] * alt_scores[name] for name in available)
    leave_one_out: dict[str, float] = {}
    all_families = sorted({s.family for s in signals})
    for family in all_families:
        kept = [name for name in available
                if any(s.dimension == name and s.family != family for s in signals)]
        if not kept:
            continue
        kept_total = sum(normalized_weights[name] for name in kept)
        if kept_total <= 0:
            continue
        leave_one_out[family] = sum(
            normalized_weights[name] / kept_total * dimension_scores[name]
            for name in kept)

    family_sizes = {s.family: len({j.judge_id for j in signals if j.family == s.family})
                    for s in signals}
    consensus = clamp(1.0 - (sum(spreads) / len(spreads) if spreads else 1.0), 0.0, 1.0)
    critical_ok = all(not detail[name]['missing'] and dimension_scores[name] >= 0.5
                      for name in critical_dimensions)

    return {
        'schema': SCHEMA,
        'family_cap': family_cap,
        'scale': scale,
        'dimension_scores': {name: round(value * 100.0, 3) for name, value in dimension_scores.items()},
        'dimension_scores_unit': [0, 100],
        'dimension_raw_fraction': {name: round(value, 6) for name, value in dimension_scores.items()},
        'dimension_weights': {name: round(value, 6) for name, value in normalized_weights.items()},
        'score': round(clamp(overall, 0.0, 1.0) * 100.0, 3),
        'coverage': round(len(available) / len(dimensions), 3),
        'dimension_detail': detail,
        'disagreement': {
            'mean_score_spread': round(sum(spreads) / len(spreads), 6) if spreads else None,
            'per_dimension': {name: detail[name]['cross_family_disagreement']
                              for name in dimensions},
            'sensitivity_equal_family_score': round(alt_overall * 100.0, 3),
            'sensitivity_delta': round((alt_overall - overall) * 100.0, 3),
            'sensitivity_leave_one_family_out': {
                key: round(value * 100.0, 3) for key, value in leave_one_out.items()},
            'sensitivity_band': round(max(
                [abs((alt_overall - overall) * 100.0)] +
                [abs(value - overall * 100.0) for value in leave_one_out.values()]), 3),
        },
        'consensus': {
            'strength': round(consensus, 6),
            'judge_count': len({s.judge_id for s in signals}),
            'family_count': len(family_sizes),
            'family_sizes': family_sizes,
            'critical_dimensions_ok': critical_ok,
            'note': PROXY_NOTE,
        },
        'missing_dimensions': [name for name in dimensions if detail[name]['missing']],
        'conservative_cross_family_dimensions': sorted(
            name for name in available if detail[name]['conservative']),
        'consensus_is_probability': False,
        'objective_probability': None,
        'model_self_report_used_as_verification': False,
        'proxy_only': True,
        'authorization': proxy_authorization(),
        'note': PROXY_NOTE,
    }
