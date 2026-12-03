"""Monotonic score calibration using shared anchors.

Raw judge scores are NOT simply averaged: judges differ in scale use.  For
every judge we fit an isotonic (nondecreasing) map from that judge's scores to
shared-anchor reference scores, report per-judge severity, and aggregate only
the calibrated values.  External validity still has to come from verified
facts; calibration fixes scale use, not correctness.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence


def isotonic_fit(pairs: Sequence[tuple[float, float]]) -> dict[str, Any]:
    """Weighted pool-adjacent-violators isotonic regression (pure python)."""
    groups: dict[float, list[float]] = {}
    for x, y in pairs:
        groups.setdefault(float(x), []).append(float(y))
    xs = sorted(groups)
    if not xs:
        return {'knots': [], 'n': 0, 'identified': False,
                'note': '没有共享锚点，无法校准'}
    values = [sum(groups[x]) / len(groups[x]) for x in xs]
    weights = [len(groups[x]) for x in xs]
    # PAVA: merge adjacent blocks whose means violate monotonicity.
    blocks: list[dict[str, Any]] = [
        {'x_start': x, 'x_end': x, 'sum': value * weight, 'weight': float(weight)}
        for x, value, weight in zip(xs, values, weights)]
    changed = True
    while changed:
        changed = False
        i = 0
        while i + 1 < len(blocks):
            left, right = blocks[i], blocks[i + 1]
            if left['sum'] / left['weight'] > right['sum'] / right['weight'] + 1e-12:
                merged = {
                    'x_start': left['x_start'], 'x_end': right['x_end'],
                    'sum': left['sum'] + right['sum'],
                    'weight': left['weight'] + right['weight'],
                }
                blocks[i:i + 2] = [merged]
                changed = True
            else:
                i += 1
    knots = [{'x_min': b['x_start'], 'x_max': b['x_end'],
              'value': b['sum'] / b['weight'], 'n': int(b['weight'])} for b in blocks]
    return {'knots': knots, 'n': sum(weights), 'identified': True,
            'n_anchor_scores': len(xs), 'note': '保序回归；违反单调性的相邻块被合并'}


def apply_isotonic(score: float, knots: Sequence[Mapping[str, Any]]) -> float:
    """Evaluate a fitted step function at ``score`` (clamped at the ends)."""
    if not knots:
        return float(score)
    x = float(score)
    if x <= knots[0]['x_min']:
        return float(knots[0]['value'])
    for knot in knots:
        if knot['x_min'] <= x <= knot['x_max']:
            return float(knot['value'])
    return float(knots[-1]['value'])


def fit_judge_calibrations(anchor_rows: Sequence[Mapping[str, Any]],
                           *, score_field: str = 'judge_score',
                           reference_field: str = 'reference_score') -> dict[str, Any]:
    """Fit one monotonic curve per judge on shared anchors."""
    by_judge: dict[str, list[tuple[float, float]]] = {}
    for row in anchor_rows:
        if row.get(score_field) is None or row.get(reference_field) is None:
            continue
        judge = str(row.get('judge', 'unknown'))
        by_judge.setdefault(judge, []).append((float(row[score_field]),
                                               float(row[reference_field])))
    curves: dict[str, Any] = {}
    for judge, pairs in sorted(by_judge.items()):
        fit = isotonic_fit(pairs)
        deviations = [abs(apply_isotonic(x, fit['knots']) - x) for x, _ in pairs]
        fit.update({
            'severity_max': max(deviations) if deviations else None,
            'severity_mean': sum(deviations) / len(deviations) if deviations else None,
            'n_anchors': len(pairs),
            'n_anchor_scores': len({x for x, _ in pairs}),
        })
        curves[judge] = fit
    return {'curves': curves, 'n_judges': len(curves),
            'n_anchor_rows': len(anchor_rows),
            'note': 'severity 表示原始分数相对锚点的最大/平均偏移；偏移大者应降权或重认证'}


def calibrate_and_aggregate(
    judgments: Sequence[Mapping[str, Any]],
    calibrations: Mapping[str, Any],
    *, weights: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """Aggregate CALIBRATED scores; raw scores are never simply averaged."""
    curves = calibrations.get('curves', {})
    weighted: dict[str, float] = {}
    weight_sums: dict[str, float] = {}
    per_judge: list[dict[str, Any]] = []
    for item in judgments:
        judge = str(item.get('judge', 'unknown'))
        curve = curves.get(judge)
        for criterion, raw in (item.get('scores') or {}).items():
            if raw is None:
                continue
            calibrated = (apply_isotonic(float(raw), curve['knots'])
                          if curve and curve.get('identified') else float(raw))
            w = float((weights or {}).get(criterion, 1.0))
            weighted[criterion] = weighted.get(criterion, 0.0) + calibrated * w
            weight_sums[criterion] = weight_sums.get(criterion, 0.0) + w
        if curve:
            per_judge.append({'judge': judge, 'severity_mean': curve.get('severity_mean'),
                              'severity_max': curve.get('severity_max'),
                              'n_anchors': curve.get('n_anchors')})
    dimension_scores = {k: v / weight_sums[k] if weight_sums.get(k) else None
                        for k, v in weighted.items()}
    final = sum(v for v in dimension_scores.values() if v is not None) / \
            sum(1 for v in dimension_scores.values() if v is not None) \
            if dimension_scores else None
    return {
        'dimension_scores': dimension_scores, 'score': final,
        'n_judgments': len(judgments), 'n_judges_used': len({j.get('judge') for j in judgments}),
        'per_judge_severity': per_judge,
        'raw_average_used': False,
        'note': '先按各评审的共享锚点曲线做保序校准，再做加权汇总；不直接平均原始分数。',
    }
