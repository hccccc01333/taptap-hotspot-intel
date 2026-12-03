"""Inter-rater agreement statistics: Cohen's kappa, Krippendorff's alpha,
Kendall's tau.

Agreement measures **reliability**, not validity: two judges can agree on a
wrong answer.  Every result includes denominators and a bootstrap CI.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Mapping, Sequence

from . import bootstrap


def _labels(a: Sequence[Any], b: Sequence[Any]) -> list[Any]:
    if len(a) != len(b):
        raise ValueError('两组评分必须等长')
    return sorted({str(v) for v in list(a) + list(b) if v is not None})


def cohens_kappa(
    rater_a: Sequence[Any], rater_b: Sequence[Any],
    *, iterations: int = 1000, confidence: float = 0.95, seed: int = 0,
) -> dict[str, Any]:
    """Cohen's kappa for two raters on the same categorical items."""
    n = len(rater_a)
    labels = _labels(rater_a, rater_b)
    out: dict[str, Any] = {
        'kappa': None, 'observed_agreement': None, 'expected_agreement': None,
        'n': n, 'n_labels': len(labels), 'ci': [None, None],
        'confidence': confidence, 'iterations': iterations, 'seed': seed,
        'note': '',
    }
    if n == 0 or not labels:
        out['note'] = '没有可比较的评分'
        return out
    agree = sum(1 for x, y in zip(rater_a, rater_b) if x is not None and y is not None and x == y)
    valid = [(x, y) for x, y in zip(rater_a, rater_b) if x is not None and y is not None]
    n_valid = len(valid)
    if n_valid == 0:
        out['note'] = '没有成对有效评分'
        return out
    po = agree / n_valid
    pe = 0.0
    for label in labels:
        pa = sum(1 for x, _ in valid if str(x) == label) / n_valid
        pb = sum(1 for _, y in valid if str(y) == label) / n_valid
        pe += pa * pb
    out.update({'n': n_valid, 'observed_agreement': po, 'expected_agreement': pe,
                'n_agreements': agree})
    if abs(1 - pe) < 1e-12:
        out['note'] = '期望一致率为1，kappa 无定义'
        return out
    kappa = (po - pe) / (1 - pe)
    out['kappa'] = float(kappa)

    def _resample_kappa(sample: list[float]) -> float | None:  # sample = indices
        idx = [int(i) for i in sample]
        pairs = [valid[i] for i in idx]
        m = len(pairs)
        if m < 2:
            return None
        a_ok = sum(1 for x, y in pairs if x == y) / m
        e_ok = 0.0
        for label in labels:
            e_ok += (sum(1 for x, _ in pairs if str(x) == label) / m) * \
                    (sum(1 for _, y in pairs if str(y) == label) / m)
        if abs(1 - e_ok) < 1e-12:
            return None
        return (a_ok - e_ok) / (1 - e_ok)

    ci = bootstrap.bootstrap_ci(
        list(range(n_valid)), statistic=_resample_kappa,
        iterations=iterations, confidence=confidence, seed=seed)
    out['ci'] = ci['ci']
    return out


def _coincidence(data: Sequence[Sequence[Any]]) -> tuple[dict[tuple[str, str], int], list[str]]:
    """Krippendorff coincidence matrix; ``data`` is units × raters (None=missing)."""
    co: dict[tuple[str, str], int] = defaultdict(int)
    for unit in data:
        vals = [str(v) for v in unit if v is not None]
        m = len(vals)
        if m < 2:
            continue
        for i in range(m):
            for j in range(m):
                if i != j:
                    co[(vals[i], vals[j])] += 1
    labels = sorted({lab for pair in co for lab in pair})
    return dict(co), labels


def krippendorff_alpha(
    data: Sequence[Sequence[Any]],
    *,
    level: str = 'nominal',
    iterations: int = 1000,
    confidence: float = 0.95,
    seed: int = 0,
) -> dict[str, Any]:
    """Krippendorff's alpha for nominal or interval data, with missing values.

    ``data`` is a list of units, each unit a list of rater values; ``None``
    marks a missing rating.  Alpha = 1 - Do/De.
    """
    if level not in ('nominal', 'interval'):
        raise ValueError("level 必须是 'nominal' 或 'interval'")
    units = [list(unit) for unit in data]
    out: dict[str, Any] = {
        'alpha': None, 'observed_disagreement': None, 'expected_disagreement': None,
        'n_units': len(units), 'n_ratings': sum(1 for u in units for v in u if v is not None),
        'n_missing': sum(1 for u in units for v in u if v is None),
        'level': level, 'ci': [None, None], 'confidence': confidence, 'note': '',
    }
    co, labels = _coincidence(units)
    if not co:
        out['note'] = '没有可配对评分（每个单元至少需要两个评分）'
        return out
    n = sum(co.values())
    numeric: dict[str, float] = {}
    if level == 'interval':
        try:
            numeric = {lab: float(lab) for lab in labels}
        except ValueError:
            out['note'] = 'interval 水平要求数值型标签，退回名义水平解释'
            numeric = {}
    span = max(numeric.values()) - min(numeric.values()) if numeric else 0.0

    def delta(c: str, k: str) -> float:
        if c == k:
            return 0.0
        if level == 'interval' and numeric and span > 0:
            return ((numeric[c] - numeric[k]) / span) ** 2
        return 1.0

    do = sum(count * delta(c, k) for (c, k), count in co.items()) / n
    marg = defaultdict(int)
    for (c, k), count in co.items():
        # o_c = sum_k o_ck; the matrix already contains both ordered cells,
        # so adding k as well would double-count the marginals.
        marg[c] += count
    de = sum(marg[c] * marg[k] * delta(c, k) for c in labels for k in labels) / (n * (n - 1))
    out.update({'observed_disagreement': do, 'expected_disagreement': de,
                'n_pairable': n, 'n_labels': len(labels)})
    if de <= 0:
        if do <= 0:
            # No variation AND no observed disagreement: by convention perfect
            # reliability (alpha=1); report the degeneracy explicitly.
            out['alpha'] = 1.0
            out['note'] = '评分无变异且完全一致，按约定 alpha=1（退化情形）'
        else:
            out['note'] = '期望不一致度为0但存在观测不一致，alpha 无定义'
        return out
    out['alpha'] = float(1 - do / de)

    def _resample_alpha(sample: list[float]) -> float | None:
        subset = [units[int(i)] for i in sample]
        c2, labs2 = _coincidence(subset)
        if not c2:
            return None
        n2 = sum(c2.values())
        if n2 < 2:
            return None
        d_o = sum(cnt * delta(c, k) for (c, k), cnt in c2.items()) / n2
        m2: dict[str, int] = defaultdict(int)
        for (c, k), cnt in c2.items():
            m2[c] += cnt
        d_e = sum(m2[c] * m2[k] * delta(c, k) for c in labs2 for k in labs2) / (n2 * (n2 - 1))
        if d_e <= 0:
            return 1.0 if d_o <= 0 else None
        return float(1 - d_o / d_e)

    ci = bootstrap.bootstrap_ci(
        list(range(len(units))), statistic=_resample_alpha,
        iterations=iterations, confidence=confidence, seed=seed)
    out['ci'] = ci['ci']
    return out


def kendalls_tau(
    a: Sequence[float], b: Sequence[float],
    *, variant: str = 'b', iterations: int = 1000,
    confidence: float = 0.95, seed: int = 0,
) -> dict[str, Any]:
    """Kendall's tau (tau-b by default) with ties and bootstrap CI."""
    if variant not in ('a', 'b', 'c'):
        raise ValueError("variant 必须是 'a'、'b' 或 'c'")
    n = len(a)
    if n != len(b):
        raise ValueError('两组排序必须等长')
    out: dict[str, Any] = {
        'tau': None, 'n': n, 'concordant': 0, 'discordant': 0,
        'ties_a': 0, 'ties_b': 0, 'ci': [None, None], 'confidence': confidence,
        'variant': variant, 'note': '',
    }
    if n < 2:
        out['note'] = '样本不足'
        return out
    conc = disc = tie_a = tie_b = both = 0
    for i in range(n):
        for j in range(i + 1, n):
            da, db = a[i] - a[j], b[i] - b[j]
            sa, sb = (da > 0) - (da < 0), (db > 0) - (db < 0)
            if sa == 0 and sb == 0:
                both += 1
            elif sa == 0:
                tie_a += 1
            elif sb == 0:
                tie_b += 1
            elif sa == sb:
                conc += 1
            else:
                disc += 1
    n0 = n * (n - 1) / 2
    t1 = tie_a + both
    t2 = tie_b + both
    out.update({'concordant': conc, 'discordant': disc,
                'ties_a': t1, 'ties_b': t2, 'ties_both': both})
    if variant in ('a', 'c'):
        # 'a' = uncorrected tau-a; 'c' here means the same uncorrected form
        # (tau-c's category-count correction is out of scope for paired lists).
        denom = n0
    else:
        denom = math.sqrt((n0 - t1) * (n0 - t2))
    if denom <= 0:
        out['note'] = '所有配对均并列，tau 无定义'
        return out
    tau = (conc - disc) / denom
    out['tau'] = float(max(-1.0, min(1.0, tau)))

    def _resample_tau(sample: list[float]) -> float | None:
        idx = [int(i) for i in sample]
        if len(set(idx)) < 2:
            return None
        aa = [a[i] for i in idx]
        bb = [b[i] for i in idx]
        c2 = d2 = ta = tb = ba = 0
        m = len(aa)
        for i in range(m):
            for j in range(i + 1, m):
                x, y = aa[i] - aa[j], bb[i] - bb[j]
                sx, sy = (x > 0) - (x < 0), (y > 0) - (y < 0)
                if sx == 0 and sy == 0:
                    ba += 1
                elif sx == 0:
                    ta += 1
                elif sy == 0:
                    tb += 1
                elif sx == sy:
                    c2 += 1
                else:
                    d2 += 1
        d0 = m * (m - 1) / 2
        den = math.sqrt((d0 - ta - ba) * (d0 - tb - ba)) if variant == 'b' else d0
        return (c2 - d2) / den if den > 0 else None

    ci = bootstrap.bootstrap_ci(
        list(range(n)), statistic=_resample_tau,
        iterations=iterations, confidence=confidence, seed=seed)
    out['ci'] = ci['ci']
    return out
