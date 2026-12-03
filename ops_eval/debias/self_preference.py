"""Self-preference control: same-family detection, exclusion, estimation.

A judge that shares a model family with a candidate may reward its own style.
The generator family is excluded from the panel before judging (config:
``judges.exclude_generator_family``).  The remaining self-preference estimate
compares same-family vs cross-family win rates from RECORDED pairs; no model
is called here.
"""
from __future__ import annotations

import math
import random
from typing import Any, Mapping, Sequence

from ..statistics.bootstrap import DEFAULT_CONFIDENCE, DEFAULT_ITERATIONS, normal_quantile


def family_of(entity: Any) -> str:
    if isinstance(entity, Mapping):
        family = entity.get('family') or entity.get('judge_family') or \
                 entity.get('generator_family') or ''
        model = entity.get('judge_model') or entity.get('model') or \
                entity.get('generator_model') or ''
    else:
        family = str(getattr(entity, 'family', '') or
                     getattr(entity, 'judge_family', '') or
                     getattr(entity, 'generator_family', '') or '')
        model = str(getattr(entity, 'judge_model', '') or
                    getattr(entity, 'model', '') or
                    getattr(entity, 'generator_model', '') or '')
    if family:
        return str(family).lower()
    base = str(model).split('/')[-1].split('@')[0]
    return base.split('-')[0].lower() if base else ''


def is_same_family(judge: Any, candidate: Any) -> bool:
    jf, cf = family_of(judge), family_of(candidate)
    return bool(jf and cf and jf == cf)


def detect_same_family_artifacts(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Count recorded pairs where the judge shares a candidate's family."""
    flagged = []
    for row in records:
        jf = family_of(row)
        families = {family_of(row.get('candidate_a') or {}),
                    family_of(row.get('candidate_b') or {})}
        if jf and jf in families:
            flagged.append(dict(row))
    return {'n_records': len(records), 'n_flagged': len(flagged),
            'flagged': flagged, 'note': '同族评审记录；应排除后重新统计'}


def exclude_generator_family(
    judges: Sequence[Any], candidates: Sequence[Any], *,
    exclude: bool = True,
) -> dict[str, Any]:
    """Return eligible judges and the excluded ones with explicit reasons."""
    candidate_families = {family_of(c) for c in candidates if family_of(c)}
    eligible: list[Any] = []
    excluded: list[dict[str, Any]] = []
    for judge in judges:
        jf = family_of(judge)
        name = judge.get('judge_model') or judge.get('model') or str(judge) \
            if isinstance(judge, Mapping) else str(getattr(judge, 'judge_model', judge))
        if exclude and jf and jf in candidate_families:
            excluded.append({'judge': name, 'family': jf,
                             'reason': 'generator_family_excluded'})
        else:
            eligible.append(judge)
    return {'eligible': eligible, 'n_eligible': len(eligible),
            'excluded': excluded, 'n_excluded': len(excluded),
            'candidate_families': sorted(candidate_families),
            'exclude_generator_family': exclude}


def _bootstrap_rate_difference(same: Sequence[int], cross: Sequence[int], *,
                               iterations: int, confidence: float, seed: int) -> list[float | None]:
    rng = random.Random(seed)
    diffs: list[float] = []
    for _ in range(iterations):
        a = [same[rng.randrange(len(same))] for _ in range(len(same))] if same else []
        b = [cross[rng.randrange(len(cross))] for _ in range(len(cross))] if cross else []
        if a and b:
            diffs.append(sum(a) / len(a) - sum(b) / len(b))
    diffs.sort()
    if not diffs:
        return [None, None]
    alpha = (1 - confidence) / 2

    def q(p: float) -> float:
        pos = p * (len(diffs) - 1)
        lo, hi = int(math.floor(pos)), int(math.ceil(pos))
        return diffs[lo] if lo == hi else diffs[lo] * (hi - pos) + diffs[hi] * (pos - lo)

    return [q(alpha), q(1 - alpha)]


def estimate_self_preference(
    records: Sequence[Mapping[str, Any]], *,
    iterations: int = DEFAULT_ITERATIONS,
    confidence: float = DEFAULT_CONFIDENCE, seed: int = 0,
) -> dict[str, Any]:
    """Self-preference = same-family win rate minus cross-family win rate."""
    same: list[int] = []   # judge has a same-family candidate in the pair
    cross: list[int] = []  # judge unrelated to both: "family A wins" baseline
    excluded: dict[str, int] = {}
    for row in records:
        winner = str(row.get('verdict', row.get('winner', ''))).lower()
        if not row.get('valid', True) or winner == 'tie':
            excluded['invalid_or_tie'] = excluded.get('invalid_or_tie', 0) + 1
            continue
        jf = family_of(row)
        ca, cb = row.get('candidate_a') or {}, row.get('candidate_b') or {}
        fam_a, fam_b = family_of(ca), family_of(cb)
        if not jf or not (fam_a or fam_b):
            excluded['missing_family'] = excluded.get('missing_family', 0) + 1
            continue
        if jf in (fam_a, fam_b):
            winner_family = fam_a if winner == 'a' else fam_b
            same.append(1 if winner_family == jf else 0)
        else:
            # Assumption: family-to-position assignment is random, so a
            # cross-family judge's A-win rate is an unbiased ~0.5 baseline.
            cross.append(1 if winner == 'a' else 0)
    same_rate = sum(same) / len(same) if same else None
    cross_rate = sum(cross) / len(cross) if cross else None
    diff = same_rate - cross_rate if (same_rate is not None and cross_rate is not None) else None
    ci = _bootstrap_rate_difference(same, cross, iterations=iterations,
                                   confidence=confidence, seed=seed)
    return {
        'same_family_win_rate': same_rate, 'cross_family_win_rate': cross_rate,
        'self_preference': diff, 'ci': ci, 'confidence': confidence,
        'n_same_family': len(same), 'n_cross_family': len(cross),
        'n_total': len(records), 'n_excluded': sum(excluded.values()),
        'excluded': excluded, 'seed': seed, 'method': 'bootstrap_rate_difference',
        'note': '同族胜率高于异族胜率才提示自偏好；样本量不足时不得下结论。',
    }
