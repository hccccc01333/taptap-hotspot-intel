"""Judge certification metrics with denominators and confidence intervals.

Accuracy / recall / false-reject use G1-G3 gold labels only.  Consistency and
coverage describe the judging process, not correctness.  High agreement among
models is reported as reliability evidence only — it is explicitly NOT treated
as validity evidence.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from ..schemas import ACCEPT, REJECT, BLOCKED, ABSTAIN, GOLD_GRADES, SILVER_GRADES
from . import bootstrap

NEGATIVE_DECISIONS = frozenset({REJECT, BLOCKED, ABSTAIN})


def _wilson(successes: int, n: int, confidence: float) -> dict[str, Any]:
    ci = bootstrap.wilson_interval(successes, n, confidence)
    return {'value': ci['estimate'], 'numerator': successes, 'denominator': n,
            'ci': ci['ci'], 'method': 'wilson'}


def certification_metrics(
    records: Sequence[Mapping[str, Any]],
    *,
    positive_truth: Sequence[str] = (REJECT, BLOCKED),
    positive_decision: Sequence[str] = (REJECT, BLOCKED),
    confidence: float = 0.95,
    iterations: int = 1000,
    seed: int = 0,
) -> dict[str, Any]:
    """Compute certification metrics from recorded judgments.

    Each record may carry: truth (gold label), decision, grade, event_id,
    valid, paired_consistent.  Missing truth => not usable for accuracy.
    """
    truth_set = set(positive_truth)
    decision_set = set(positive_decision)
    gold = [r for r in records if str(r.get('grade', '')) in GOLD_GRADES
            and r.get('truth') is not None]
    silver = [r for r in records if str(r.get('grade', '')) in SILVER_GRADES]
    unlabeled = [r for r in records if r.get('truth') is None]

    tp = fp = tn = fn = 0
    for row in gold:
        is_pos_truth = str(row['truth']) in truth_set
        is_pos_decision = str(row.get('decision', '')) in decision_set
        if is_pos_truth and is_pos_decision:
            tp += 1
        elif not is_pos_truth and is_pos_decision:
            fp += 1
        elif not is_pos_truth and not is_pos_decision:
            tn += 1
        else:
            fn += 1
    n_gold = tp + fp + tn + fn

    def _rate(num: int, den: int) -> dict[str, Any]:
        return _wilson(num, den, confidence) if den else {
            'value': None, 'numerator': num, 'denominator': den,
            'ci': [None, None], 'method': 'wilson'}

    # Coverage: a usable decision was produced for every attempted case.
    attempted = [r for r in records if r.get('attempted', True)]
    covered = sum(1 for r in attempted if str(r.get('decision', '')) not in
                  (ABSTAIN, '', 'invalid', 'none') and r.get('valid', True))
    # Consistency: paired AB/BA runs that agreed (only where recorded).
    paired = [r for r in records if r.get('paired_consistent') is not None]
    consistent = sum(1 for r in paired if r.get('paired_consistent') is True)

    clusters = [r.get('event_id') for r in gold] if all('event_id' in r for r in gold) else None
    acc_boot = bootstrap.bootstrap_ci(
        [1.0 if (str(r['truth']) in truth_set) == (str(r.get('decision', '')) in decision_set) else 0.0
         for r in gold],
        iterations=iterations, confidence=confidence, seed=seed,
        clustered_by_event=clusters is not None, clusters=clusters)

    result: dict[str, Any] = {
        'accuracy': {'value': (tp + tn) / n_gold if n_gold else None,
                     'numerator': tp + tn, 'denominator': n_gold,
                     'ci': acc_boot['ci'], 'method': acc_boot['method'],
                     'n_clusters': acc_boot['n_clusters']},
        'recall': _rate(tp, tp + fn),
        'false_reject_rate': _rate(fp, fp + tn),
        'precision': _rate(tp, tp + fp),
        'coverage': {'value': covered / len(attempted) if attempted else None,
                     'numerator': covered, 'denominator': len(attempted),
                     'ci': [None, None], 'method': 'not_bootstrapped'},
        'consistency': {'value': consistent / len(paired) if paired else None,
                        'numerator': consistent, 'denominator': len(paired),
                        'ci': [None, None], 'method': 'not_bootstrapped'},
        'confusion': {'tp': tp, 'fp': fp, 'tn': tn, 'fn': fn},
        'n_total': len(records), 'n_gold': n_gold, 'n_silver_excluded': len(silver),
        'n_unlabeled_excluded': len(unlabeled),
        'confidence': confidence, 'seed': seed,
        'proxy_only': True,
        'reliability_not_validity': True,
        'agreement_is_not_correctness': True,
        'note': ('准确率/召回/误拒仅用 G1-G3 金标；G4/G5 银标与无标签记录被排除。'
                 '一致率与覆盖率是可靠性指标，不构成正确性证据；'
                 '对外有效性须来自可核验事实与公开可观察行为。'),
    }
    return result
