"""Paired significance tests and multiple-testing correction.

Pure-python and deterministic: exact binomial tests (sign / McNemar) and an
asymptotic normal approximation for paired mean differences.  No model calls,
no RNG.  Each result carries n and denominators.
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from .bootstrap import normal_two_sided_p


def _binom_pmf(k: int, n: int, p: float = 0.5) -> float:
    return math.comb(n, k) * (p ** k) * ((1 - p) ** (n - k))


def exact_binomial_two_sided(k: int, n: int, p: float = 0.5) -> float:
    """Exact two-sided p-value for a binomial count under H0: p = 0.5."""
    if n <= 0:
        return 1.0
    observed = _binom_pmf(k, n, p)
    tol = 1e-12
    total = sum(pmf for i in range(n + 1)
                if (pmf := _binom_pmf(i, n, p)) <= observed + tol)
    return float(min(1.0, total))


def sign_test(differences: Sequence[float]) -> dict[str, Any]:
    """Exact paired sign test on non-zero differences."""
    nz = [float(d) for d in differences if d]
    pos = sum(1 for d in nz if d > 0)
    neg = len(nz) - pos
    return {
        'test': 'sign', 'n': len(nz), 'n_positive': pos, 'n_negative': neg,
        'n_zero_excluded': len(differences) - len(nz),
        'p_value': exact_binomial_two_sided(pos, len(nz)),
        'note': '精确二项检验；0 差值被排除并计数',
    }


def paired_t_test(differences: Sequence[float]) -> dict[str, Any]:
    """Paired difference test using an asymptotic normal approximation."""
    diffs = [float(d) for d in differences]
    n = len(diffs)
    out: dict[str, Any] = {'test': 'paired_normal', 'n': n, 'mean': None,
                           'sd': None, 'se': None, 'z': None, 'p_value': None,
                           'note': '大样本正态近似；小样本请用 sign_test'}
    if n < 2:
        return out
    mean = sum(diffs) / n
    var = sum((d - mean) ** 2 for d in diffs) / (n - 1)
    se = math.sqrt(var / n)
    out['mean'] = mean
    out['sd'] = math.sqrt(var)
    out['se'] = se
    if se <= 0:
        out['p_value'] = 0.0 if mean else 1.0
        out['z'] = None
    else:
        z = mean / se
        out['z'] = z
        out['p_value'] = normal_two_sided_p(z)
    return out


def mcnemar_test(discordant_a: int, discordant_b: int) -> dict[str, Any]:
    """Exact McNemar test on the two discordant cell counts."""
    n = int(discordant_a) + int(discordant_b)
    return {
        'test': 'mcnemar_exact', 'n_discordant': n,
        'b': int(discordant_a), 'c': int(discordant_b),
        'p_value': exact_binomial_two_sided(int(discordant_a), n) if n else 1.0,
        'note': '仅使用不一致对；一致对无信息量',
    }


def adjust_pvalues(
    pvalues: Sequence[float],
    *,
    method: str = 'holm', alpha: float = 0.05,
) -> dict[str, Any]:
    """Holm, Bonferroni or Benjamini-Hochberg adjustment (deterministic)."""
    if method not in ('holm', 'bonferroni', 'bh'):
        raise ValueError("method 必须是 'holm'、'bonferroni' 或 'bh'")
    ps = [min(1.0, max(0.0, float(p))) for p in pvalues]
    m = len(ps)
    if m == 0:
        return {'method': method, 'alpha': alpha, 'results': [], 'any_rejected': False}
    order = sorted(range(m), key=lambda i: ps[i])
    adjusted = [0.0] * m
    if method == 'bonferroni':
        adjusted = [min(1.0, p * m) for p in ps]
    elif method == 'holm':
        running = 0.0
        for rank, idx in enumerate(order):
            val = (m - rank) * ps[idx]
            running = max(running, val)
            adjusted[idx] = min(1.0, running)
    else:  # BH
        running = 1.0
        for rank in range(m - 1, -1, -1):
            idx = order[rank]
            val = ps[idx] * m / (rank + 1)
            running = min(running, val)
            adjusted[idx] = min(1.0, running)
    results = [{'p': ps[i], 'adjusted': adjusted[i], 'reject': adjusted[i] <= alpha}
               for i in range(m)]
    return {'method': method, 'alpha': alpha, 'm': m, 'results': results,
            'any_rejected': any(r['reject'] for r in results)}
