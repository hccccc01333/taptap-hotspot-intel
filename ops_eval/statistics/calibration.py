"""Probability calibration metrics — only for tasks with verifiable labels.

Brier score and ECE are meaningless without ground truth.  This module
explicitly filters to G1/G2/G3 gold, verified, labeled rows; G4/G5 silver and
unverified rows are counted as exclusions and never mixed into the score.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from ..schemas import GOLD_GRADES, SILVER_GRADES
from . import bootstrap


def filter_verifiable(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Partition rows into label-verifiable gold rows and counted exclusions."""
    kept: list[dict[str, Any]] = []
    excluded: dict[str, int] = {}
    for row in rows:
        grade = str(row.get('grade', ''))
        label = row.get('label')
        prob = row.get('probability')
        verifiable = row.get('verifiable')
        if verifiable is False:
            excluded['unverifiable'] = excluded.get('unverifiable', 0) + 1
            continue
        if grade in SILVER_GRADES or (verifiable is True and grade not in GOLD_GRADES):
            excluded['silver_or_non_gold_grade'] = excluded.get('silver_or_non_gold_grade', 0) + 1
            continue
        if grade not in GOLD_GRADES and verifiable is not True:
            excluded['missing_gold_grade'] = excluded.get('missing_gold_grade', 0) + 1
            continue
        if label is None:
            excluded['missing_label'] = excluded.get('missing_label', 0) + 1
            continue
        if prob is None:
            excluded['missing_probability'] = excluded.get('missing_probability', 0) + 1
            continue
        kept.append(dict(row))
    return {'kept': kept, 'n_total': len(rows), 'n_kept': len(kept),
            'n_excluded': sum(excluded.values()), 'excluded': excluded}


def _clusters(rows: Sequence[Mapping[str, Any]]) -> list[Any] | None:
    if all('event_id' in row for row in rows):
        return [row['event_id'] for row in rows]
    return None


def brier_score(
    rows: Sequence[Mapping[str, Any]],
    *, iterations: int = 1000, confidence: float = 0.95, seed: int = 0,
    clustered_by_event: bool | None = None,
) -> dict[str, Any]:
    """Mean squared error of predicted probability against verified labels."""
    part = filter_verifiable(rows)
    kept = part['kept']
    out: dict[str, Any] = {
        'brier': None, 'n_labeled': part['n_kept'], 'n_total': part['n_total'],
        'n_excluded': part['n_excluded'], 'excluded': part['excluded'],
        'ci': [None, None], 'confidence': confidence, 'seed': seed,
        'note': '仅使用 G1-G3 已核验标签；银标(G4/G5)不计入',
    }
    if not kept:
        out['note'] += '；无可用标签，指标不可计算'
        return out
    errors = [(float(row['probability']) - (1.0 if int(row['label']) == 1 else 0.0)) ** 2
              for row in kept]
    ci = bootstrap.bootstrap_ci(
        errors, iterations=iterations, confidence=confidence, seed=seed,
        clustered_by_event=clustered_by_event, clusters=_clusters(kept))
    out['brier'] = ci['estimate']
    out['ci'] = ci['ci']
    out['method'] = ci['method']
    out['n_clusters'] = ci['n_clusters']
    return out


def expected_calibration_error(
    rows: Sequence[Mapping[str, Any]],
    *,
    bins: int = 10, iterations: int = 1000, confidence: float = 0.95,
    seed: int = 0, clustered_by_event: bool | None = None,
) -> dict[str, Any]:
    """ECE on verified-label rows only, equal-width confidence bins."""
    part = filter_verifiable(rows)
    kept = part['kept']
    out: dict[str, Any] = {
        'ece': None, 'bins': bins, 'n_labeled': part['n_kept'],
        'n_total': part['n_total'], 'n_excluded': part['n_excluded'],
        'excluded': part['excluded'], 'per_bin': [], 'ci': [None, None],
        'confidence': confidence, 'seed': seed,
        'note': '仅使用 G1-G3 已核验标签；ECE 使用预测置信度 |p-0.5|*2 与正确率对比',
    }
    if not kept:
        out['note'] += '；无可用标签，指标不可计算'
        return out

    def _ece(sample: list[dict[str, Any]]) -> tuple[float, list[dict[str, Any]]]:
        m = len(sample)
        buckets: list[list[tuple[float, int]]] = [[] for _ in range(bins)]
        for row in sample:
            p = float(row['probability'])
            conf = abs(p - 0.5) * 2
            idx = min(bins - 1, int(conf * bins))
            correct = int((p >= 0.5) == (int(row['label']) == 1))
            buckets[idx].append((conf, correct))
        detail: list[dict[str, Any]] = []
        ece = 0.0
        for i, bucket in enumerate(buckets):
            count = len(bucket)
            if not count:
                continue
            avg_conf = sum(c for c, _ in bucket) / count
            acc = sum(ok for _, ok in bucket) / count
            ece += count / m * abs(avg_conf - acc)
            detail.append({'bin': i, 'n': count, 'avg_confidence': avg_conf,
                           'accuracy': acc, 'gap': abs(avg_conf - acc)})
        return ece, detail

    ece, detail = _ece(kept)
    out['ece'] = float(ece)
    out['per_bin'] = detail
    ci = bootstrap.bootstrap_ci(
        list(range(len(kept))),
        statistic=lambda idx: _ece([kept[int(i)] for i in idx])[0] if idx else None,
        iterations=iterations, confidence=confidence, seed=seed)
    out['ci'] = ci['ci']
    return out
