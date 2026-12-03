"""Weight sensitivity analysis for judge rubric aggregation.

Weights are assumptions, not facts.  This module checks whether the candidate
ranking survives a set of reasonable alternative weight vectors, and reports
the rank flips with denominators instead of hiding them behind one composite
score.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from . import agreement


def composite_scores(
    criteria_scores: Mapping[str, Mapping[str, float]],
    weights: Mapping[str, float],
) -> dict[str, float]:
    """Weighted mean of per-criterion scores; deterministic tie-breaking."""
    out: dict[str, float] = {}
    for candidate, scores in criteria_scores.items():
        total = weight_sum = 0.0
        for criterion, weight in weights.items():
            if criterion not in scores or scores[criterion] is None:
                continue
            total += float(scores[criterion]) * float(weight)
            weight_sum += float(weight)
        out[candidate] = total / weight_sum if weight_sum else 0.0
    return out


def rank_candidates(scores: Mapping[str, float]) -> list[str]:
    """Descending rank with stable alphabetical tie-break."""
    return sorted(scores, key=lambda name: (-scores[name], str(name)))


def weight_sensitivity(
    criteria_scores: Mapping[str, Mapping[str, float]],
    weight_sets: Sequence[Mapping[str, float]],
    *,
    baseline_index: int = 0,
    top_k: int = 1,
) -> dict[str, Any]:
    """Compare rankings under alternative weights.

    Returns top-k stability, full-ranking stability, mean/worst rank
    correlation (Kendall tau) and per-variant details with denominators.
    """
    if not weight_sets:
        raise ValueError('至少需要一个权重方案')
    baseline_index = max(0, min(baseline_index, len(weight_sets) - 1))
    base_weights = weight_sets[baseline_index]
    base_scores = composite_scores(criteria_scores, base_weights)
    base_rank = rank_candidates(base_scores)
    base_top = base_rank[:top_k]
    base_positions = {name: i for i, name in enumerate(base_rank)}

    variants: list[dict[str, Any]] = []
    same_top = same_full = 0
    taus: list[float] = []
    for i, weights in enumerate(weight_sets):
        scores = composite_scores(criteria_scores, weights)
        ranking = rank_candidates(scores)
        tau_result = agreement.kendalls_tau(
            [base_positions[name] for name in ranking],
            list(range(len(ranking))), iterations=0)
        tau = tau_result['tau']
        if tau is not None:
            taus.append(float(tau))
        top_ok = ranking[:top_k] == base_top and i != baseline_index
        full_ok = ranking == base_rank and i != baseline_index
        if i != baseline_index:
            same_top += int(top_ok)
            same_full += int(full_ok)
        variants.append({
            'index': i, 'weights': dict(weights), 'scores': scores,
            'ranking': ranking, 'top_k': ranking[:top_k],
            'tau_vs_baseline': tau, 'top_stable': top_ok,
            'full_stable': full_ok,
        })
    n_alt = max(0, len(weight_sets) - 1)
    out: dict[str, Any] = {
        'baseline': {'weights': dict(base_weights), 'scores': base_scores,
                     'ranking': base_rank},
        'variants': variants,
        'n_variants': len(weight_sets), 'n_alternatives': n_alt, 'top_k': top_k,
        'top_stability_rate': same_top / n_alt if n_alt else None,
        'full_stability_rate': same_full / n_alt if n_alt else None,
        'mean_tau': sum(taus) / len(taus) if taus else None,
        'worst_tau': min(taus) if taus else None,
        'weights_are_assumptions': True,
        'note': ('权重是主观假设；排名不稳定时不得把单一加权结果当作结论。'),
    }
    return out
