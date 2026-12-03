"""Paired preference model used by ``debias/length_control.py``.

Model (per judge j, calibration pairs):

    logit P(A > B) = theta_AB + beta_j * dL + gamma_j * P + delta_j * dF

where dL is the length difference (A minus B), P is the presentation-position
indicator (+1 when A is shown first, -1 otherwise), and dF is the fact-count
difference.  ``theta_AB`` is the pair-level baseline; beta/gamma/delta are
nuisance (bias) coefficients.

CRITICAL: this model MUST be fitted on equivalence controls only.  Fitting it
on real cases would remove genuine detail advantage because real detailed
answers correlate with length.  ``debias.length_control`` enforces that rule;
this module provides a pure, deterministic Newton-Raphson fit with fractional
(tie-aware) responses and a pure-Python linear solver, so numpy is optional.
"""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

FEATURES = ('delta_length', 'position', 'delta_facts')
COEFFICIENTS = ('theta', 'beta', 'gamma', 'delta')


def sigmoid(z: float) -> float:
    if z >= 0:
        return 1.0 / (1.0 + math.exp(-z))
    ez = math.exp(z)
    return ez / (1.0 + ez)


def logit(p: float) -> float:
    p = min(1 - 1e-12, max(1e-12, p))
    return math.log(p / (1 - p))


def _solve(matrix: list[list[float]], rhs: list[float]) -> list[float]:
    """Gaussian elimination with partial pivoting (pure python, deterministic)."""
    n = len(rhs)
    aug = [list(row) + [rhs[i]] for i, row in enumerate(matrix)]
    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(aug[r][col]))
        if abs(aug[pivot][col]) < 1e-14:
            raise ValueError('设计矩阵奇异，无法识别偏好模型')
        aug[col], aug[pivot] = aug[pivot], aug[col]
        inv = 1.0 / aug[col][col]
        aug[col] = [v * inv for v in aug[col]]
        for r in range(n):
            if r == col:
                continue
            factor = aug[r][col]
            if factor:
                aug[r] = [v - factor * pv for v, pv in zip(aug[r], aug[col])]
    return [aug[i][n] for i in range(n)]


def _feature_row(row: Mapping[str, Any]) -> list[float]:
    try:
        return [1.0, float(row['delta_length']), float(row['position']),
                float(row['delta_facts'])]
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError(f'偏好模型的校准行缺少数值特征: {exc}') from exc


def fit_paired_model(
    rows: Sequence[Mapping[str, Any]],
    *,
    include_ties: str = 'half',  # 'half' | 'exclude'
    max_iter: int = 50,
    tol: float = 1e-10,
    ridge: float = 1e-8,
) -> dict[str, Any]:
    """Deterministic IRLS fit of logit P(A>B) on paired calibration rows.

    Ties are handled tie-aware: with ``include_ties='half'`` they contribute a
    fractional response y=0.5 (quasi-binomial likelihood) instead of being
    silently dropped or arbitrarily assigned to one side.
    """
    if include_ties not in ('half', 'exclude'):
        raise ValueError("include_ties 必须是 'half' 或 'exclude'")
    x: list[list[float]] = []
    y: list[float] = []
    for row in rows:
        winner = str(row.get('winner', '')).strip().lower()
        if winner not in ('a', 'b', 'tie'):
            continue
        if winner == 'tie' and include_ties == 'exclude':
            continue
        x.append(_feature_row(row))
        y.append(0.5 if winner == 'tie' else (1.0 if winner == 'a' else 0.0))

    n = len(y)
    n_ties = sum(1 for row in rows if str(row.get('winner', '')).lower() == 'tie')
    out: dict[str, Any] = {
        'coefficients': {name: 0.0 for name in COEFFICIENTS},
        'n': n, 'n_ties': n_ties, 'n_ties_used': n_ties if include_ties == 'half' else 0,
        'n_a': sum(1 for v in y if v == 1.0), 'n_b': sum(1 for v in y if v == 0.0),
        'include_ties': include_ties, 'converged': False, 'iterations': 0,
        'identified': False, 'note': '',
    }
    if n < 4:
        out['note'] = '校准样本过少（n<4），系数不可识别，退回零修正'
        return out

    beta = [0.0, 0.0, 0.0, 0.0]
    converged = False
    for iteration in range(1, max_iter + 1):
        grad = [0.0] * 4
        hess = [[0.0] * 4 for _ in range(4)]
        for xi, yi in zip(x, y):
            p = sigmoid(sum(b * v for b, v in zip(beta, xi)))
            w = p * (1 - p)
            err = yi - p
            for i in range(4):
                grad[i] += xi[i] * err
                for j in range(4):
                    hess[i][j] += w * xi[i] * xi[j]
        for i in range(4):
            hess[i][i] += ridge
        try:
            step = _solve(hess, grad)
        except ValueError:
            out['note'] = '设计矩阵奇异，系数不可识别，退回零修正'
            break
        beta = [b + s for b, s in zip(beta, step)]
        if max(abs(s) for s in step) < tol:
            converged = True
            out['iterations'] = iteration
            break
    else:
        out['iterations'] = max_iter
    out['converged'] = converged
    out['identified'] = bool(converged and n >= 8)
    out['coefficients'] = {name: float(value) for name, value in zip(COEFFICIENTS, beta)}
    if not out['identified'] and not out['note']:
        out['note'] = '样本不足或未收敛：报告系数但不用于修正'
    return out


def probability(model: Mapping[str, Any], *, delta_length: float,
                position: float, delta_facts: float) -> float:
    c = model['coefficients']
    z = (c['theta'] + c['beta'] * delta_length + c['gamma'] * position
         + c['delta'] * delta_facts)
    return sigmoid(z)


def nuisance_logodds(model: Mapping[str, Any], *, delta_length: float,
                     position: float, delta_facts: float) -> float:
    """The bias component beta*dL + gamma*P + delta*dF (theta excluded)."""
    c = model['coefficients']
    return float(c['beta'] * delta_length + c['gamma'] * position
                 + c['delta'] * delta_facts)


def adjust_verdict(
    verdict: str,
    model: Mapping[str, Any],
    *,
    delta_length: float,
    position: float,
    delta_facts: float,
    clamp: float = 0.99,
) -> dict[str, Any]:
    """Remove the nuisance log-odds from a paired verdict.

    ``theta_AB`` is the pair baseline and is deliberately retained.  Ties stay
    ties: a tie-aware correction reports the magnitude of the bias component
    but never manufactures a winner from a genuine tie.
    """
    verdict = str(verdict).strip().lower()
    bias = nuisance_logodds(model, delta_length=delta_length,
                            position=position, delta_facts=delta_facts)
    result: dict[str, Any] = {
        'original': verdict, 'adjusted_verdict': verdict,
        'bias_logodds': bias, 'adjusted_probability': None,
        'tie_aware': verdict == 'tie',
        'model_identified': bool(model.get('identified')),
        'n_controls': int(model.get('n', 0)),
    }
    if not model.get('identified') or verdict not in ('a', 'b'):
        return result
    p = clamp if verdict == 'a' else (1 - clamp)
    adjusted_p = sigmoid(logit(p) - bias)
    result['adjusted_probability'] = adjusted_p
    result['adjusted_verdict'] = ('a' if adjusted_p > 0.5 else
                                  'b' if adjusted_p < 0.5 else 'tie')
    return result
