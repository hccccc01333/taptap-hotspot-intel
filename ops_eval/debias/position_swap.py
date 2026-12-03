"""AB/BA position-swap control.

Rules (no exceptions, no retries):
* every pair is judged in AB and in BA;
* a position win is mapped back to candidate identity with ``resolve_identity``;
* a judge whose two orders disagree is INVALIDATED — it is NOT counted as a
  tie, and the pair is never re-run until a preferred verdict appears;
* a genuine tie in both orders stays a tie and is reported separately;
* the per-judge position effect (first-position win rate) is estimated from
  valid single judgments with denominators and a Wilson CI.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence

from ..statistics import bootstrap
from .common import (build_pair_prompt, normalize_judgment, resolve_identity,
                     sha256)

JudgeFn = Callable[[str, dict[str, Any]], Mapping[str, Any]]


def run_abba(
    case_id: str, a: Any, b: Any, judge_fn: JudgeFn, *,
    judge: str | None = None, orders: Sequence[str] = ('AB', 'BA'),
    equal_length: bool = True, rubric: str | None = None,
) -> dict[str, Any]:
    """Execute both orders once and resolve/validate the paired verdict."""
    by_order: dict[str, dict[str, Any]] = {}
    for order in orders:
        prompt, meta = build_pair_prompt(a, b, order=order, rubric=rubric,
                                         equal_length=equal_length)
        raw = judge_fn(prompt, meta)
        item = normalize_judgment(raw, order=order, judge=judge)
        item['prompt_sha256'] = meta['prompt_sha256']
        item['leaked_tokens'] = meta['leaked_tokens']
        by_order[order] = item

    resolved = {order: resolve_identity(item['verdict'], order) if item['valid']
                else 'invalid' for order, item in by_order.items()}
    ab, ba = resolved.get('AB'), resolved.get('BA')
    if ab is None or ba is None:
        status, reason = 'invalid', 'incomplete_orders'
    elif ab == 'invalid' or ba == 'invalid':
        status, reason = 'invalid', 'invalid_verdict'
    elif ab == 'tie' and ba == 'tie':
        status, reason = 'tie', None
    elif ab == ba and ab in ('A', 'B'):
        status, reason = ab, None
    else:
        status, reason = 'invalid', 'position_inconsistent'
    return {
        'case_id': case_id, 'judge': by_order['AB']['judge'] if by_order else (judge or 'unknown'),
        'status': status, 'invalidated': status == 'invalid',
        'counted_as_tie': status == 'tie', 'invalidation_reason': reason,
        'resolved': resolved, 'by_order': by_order,
        'calls': len(by_order), 'retry_performed': False,
        'first_position_picks': {o: item['verdict'] == 'A' for o, item in by_order.items()},
        'prompt_sha256': {o: item['prompt_sha256'] for o, item in by_order.items()},
    }


def aggregate_decisions(
    results: Sequence[Mapping[str, Any]], *, min_judges: int = 2,
    majority: float = 2 / 3,
) -> dict[str, Any]:
    """Aggregate validated AB/BA results; inconsistent judges never vote."""
    direction: dict[str, str] = {}
    ties: list[str] = []
    rejected: list[dict[str, Any]] = []
    for result in results:
        judge = str(result.get('judge', 'unknown'))
        status = result.get('status', 'invalid')
        if status == 'invalid':
            rejected.append({'judge': judge,
                             'reason': result.get('invalidation_reason', 'invalid')})
        elif status == 'tie':
            ties.append(judge)
        else:
            direction[judge] = status
    counts = {side: sum(1 for v in direction.values() if v == side) for side in ('A', 'B')}
    total = len(direction)
    winner = max(counts, key=lambda side: counts[side]) if total else None
    ratio = counts[winner] / total if total else None
    decision = winner if (total >= min_judges and counts[winner] >= 2
                          and ratio is not None and ratio >= majority) else 'abstain'
    return {
        'decision': decision, 'proxy_only': True,
        'valid_direction_judges': direction, 'tie_judges': ties,
        'rejected_judges': rejected, 'counts': counts, 'n_directional': total,
        'n_ties': len(ties), 'n_invalid': len(rejected),
        'agreement_ratio': ratio, 'majority_threshold': majority,
        'note': '两序不一致的评审作废，不计为平局；无重试、不强行选边。',
    }


def estimate_position_effect(
    judgments: Sequence[Mapping[str, Any]], *,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Per-judge first-position preference from single-order valid judgments."""
    by_judge: dict[str, list[Mapping[str, Any]]] = {}
    for item in judgments:
        by_judge.setdefault(str(item.get('judge', 'unknown')), []).append(item)
    out: dict[str, Any] = {'by_judge': {}, 'confidence': confidence,
                           'note': 'first_position_rate = P(winner=A)；0.5 表示无位置偏好；仅失效判定不参与估计'}
    for judge, items in sorted(by_judge.items()):
        valid = [i for i in items if i.get('valid') and
                 str(i.get('verdict', '')).lower() in ('a', 'b')]
        picks = sum(1 for i in valid if str(i['verdict']).lower() == 'a')
        ci = bootstrap.wilson_interval(picks, len(valid), confidence)
        out['by_judge'][judge] = {
            'n_valid': len(valid), 'n_total': len(items),
            'first_position_rate': ci['estimate'],
            'position_effect': None if ci['estimate'] is None else ci['estimate'] - 0.5,
            'ci': ci['ci'], 'method': 'wilson',
            'n_ties': sum(1 for i in items if str(i.get('verdict', '')).lower() == 'tie'),
            'n_invalid': sum(1 for i in items if not i.get('valid')),
        }
    return out


def estimate_swap_inconsistency(
    results: Sequence[Mapping[str, Any]], *, confidence: float = 0.95,
) -> dict[str, Any]:
    """Per-judge rate of AB/BA invalidations due to inconsistent verdicts."""
    by_judge: dict[str, list[Mapping[str, Any]]] = {}
    for r in results:
        by_judge.setdefault(str(r.get('judge', 'unknown')), []).append(r)
    out: dict[str, Any] = {'by_judge': {}, 'confidence': confidence}
    for judge, rows in sorted(by_judge.items()):
        completed = [r for r in rows if r.get('status') in ('A', 'B', 'tie', 'invalid')]
        inconsistent = sum(1 for r in completed
                           if r.get('invalidation_reason') == 'position_inconsistent')
        ci = bootstrap.wilson_interval(inconsistent, len(completed), confidence)
        out['by_judge'][judge] = {'n_pairs': len(completed), 'n_inconsistent': inconsistent,
                                  'inconsistency_rate': ci['estimate'], 'ci': ci['ci']}
    return out
