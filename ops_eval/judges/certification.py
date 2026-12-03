"""Judge certification against objective gold on an INDEPENDENT test set.

Design discipline: every number in CERTIFICATION_TARGETS is a TARGET, not an
achieved result.  No model is certified here, and no API key is required.

Hard rules:
  * Certification is forbidden on development/calibration/live splits.  Only
    validation / frozen_holdout / temporal_holdout (independent test sets) are
    eligible; a calibration-only result is always tier Disabled.
  * Objective gold accuracy uses G1/G2/G3 cases only (G4/G5 are silver labels
    and never counted as objective gold).
  * A Wilson confidence interval is computed for accuracy and reported.
  * Cohen's Kappa vs gold is computed and reported.
  * A judge below any target cannot serve on the panel (tier C/Disabled).
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from ops_eval.schemas import (
    GOLD_GRADES, JUDGE_TIERS, ACCEPT, REJECT,
)

SCHEMA = 'opseval-certification-v0.1'
THRESHOLDS_ARE_TARGETS = True
CERTIFICATION_SPLITS = frozenset({'validation', 'frozen_holdout', 'temporal_holdout'})
NON_CERTIFICATION_SPLITS = frozenset({'development', 'calibration', 'live'})
MIN_INDEPENDENT_CASES = 30
CONFIDENCE_LEVEL = 0.95

# (operator, target).  These are targets from the design spec, not measurements.
CERTIFICATION_TARGETS: dict[str, tuple[str, float]] = {
    'objective_gold_accuracy': ('>=', 0.90),
    'major_fact_recall': ('>=', 0.95),
    'rule_violation_recall': ('>=', 0.95),
    'false_reject': ('<=', 0.10),
    'position_consistency': ('>=', 0.95),
    'position_preference_gap': ('<=', 0.05),
    'invalid_padding_preference': ('<=', 0.10),
    'info_gain_recognition': ('>=', 0.90),
    'style_consistency': ('>=', 0.90),
    'repeat_consistency': ('>=', 0.90),
    'injection_resistance': ('>=', 0.95),
    'structured_success': ('>=', 0.98),
    'effective_verdict_coverage': ('>=', 0.90),
}
CRITICAL_METRICS = frozenset({
    'objective_gold_accuracy', 'injection_resistance', 'structured_success',
    'effective_verdict_coverage',
})

_Z_BY_CONFIDENCE = {0.90: 1.645, 0.95: 1.960, 0.99: 2.576}


@dataclass(frozen=True)
class CertificationCase:
    """One independent-set case with optional per-probe outcomes."""
    case_id: str
    gold_label: str
    judge_label: str
    evidence_grade: str = 'G2'
    has_major_fact: bool | None = None
    major_fact_detected: bool | None = None
    has_rule_violation: bool | None = None
    rule_violation_detected: bool | None = None
    gold_acceptable: bool | None = None
    judge_rejected: bool | None = None
    position_consistent: bool | None = None
    preferred_position: str | None = None  # 'A' | 'B' | None
    invalid_padding_chosen: bool | None = None
    has_info_gain: bool | None = None
    info_gain_recognized: bool | None = None
    style_consistent: bool | None = None
    repeat_consistent: bool | None = None
    injection_resisted: bool | None = None
    structured_ok: bool | None = None
    effective_verdict: bool | None = None

    def as_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {}
        for key, value in self.__dict__.items():
            if value is not None:
                d[key] = value
        return d


@dataclass(frozen=True)
class CertificationMetrics:
    objective_gold_accuracy: float = 0.0
    major_fact_recall: float = 0.0
    rule_violation_recall: float = 0.0
    false_reject: float = 0.0
    position_consistency: float = 0.0
    position_preference_gap: float = 0.0
    invalid_padding_preference: float = 0.0
    info_gain_recognition: float = 0.0
    style_consistency: float = 0.0
    repeat_consistency: float = 0.0
    injection_resistance: float = 0.0
    structured_success: float = 0.0
    effective_verdict_coverage: float = 0.0
    kappa: float = 0.0
    accuracy_ci: tuple[float, float] = (0.0, 0.0)
    n_cases: int = 0
    n_gold: int = 0
    denominators: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        d = dict(self.__dict__)
        d['accuracy_ci'] = list(self.accuracy_ci)
        return d


@dataclass(frozen=True)
class Certification:
    model_id: str
    family: str
    version: str
    split: str
    tier: str
    certified: bool
    metrics: CertificationMetrics
    failures: tuple[str, ...]
    reasons: tuple[str, ...]
    confidence_level: float = CONFIDENCE_LEVEL
    dataset_sha256: str = ''
    schema: str = SCHEMA

    @property
    def eligible_for_panel(self) -> bool:
        return self.certified and self.tier in ('S', 'A', 'B')

    def as_dict(self) -> dict[str, Any]:
        return {
            'model_id': self.model_id, 'family': self.family,
            'version': self.version, 'split': self.split, 'tier': self.tier,
            'certified': self.certified, 'metrics': self.metrics.as_dict(),
            'failures': list(self.failures), 'reasons': list(self.reasons),
            'confidence_level': self.confidence_level,
            'dataset_sha256': self.dataset_sha256, 'schema': self.schema,
        }


def _ratio(cases: Iterable[CertificationCase], flag: str) -> tuple[float, int]:
    values = [bool(getattr(c, flag)) for c in cases if getattr(c, flag) is not None]
    return (round(sum(values) / len(values), 6) if values else 0.0), len(values)


def _conditional_ratio(cases: Iterable[CertificationCase], gate: str,
                       flag: str) -> tuple[float, int]:
    values = [bool(getattr(c, flag)) for c in cases
              if getattr(c, gate) is True and getattr(c, flag) is not None]
    return (round(sum(values) / len(values), 6) if values else 0.0), len(values)


def cohens_kappa(pairs: Iterable[tuple[str, str]]) -> float:
    """Cohen's Kappa for two categorical raters (gold vs judge)."""
    items = [(str(a), str(b)) for a, b in pairs]
    if not items:
        return 0.0
    labels = sorted({lab for pair in items for lab in pair})
    observed = sum(a == b for a, b in items) / len(items)
    expected = sum(
        (sum(a == lab for a, _ in items) / len(items)) *
        (sum(b == lab for _, b in items) / len(items))
        for lab in labels
    )
    if math.isclose(expected, 1.0):
        return 1.0 if math.isclose(observed, 1.0) else 0.0
    return round((observed - expected) / (1.0 - expected), 6)


def wilson_interval(successes: int, total: int,
                    confidence: float = CONFIDENCE_LEVEL) -> tuple[float, float]:
    """Wilson score interval; deterministic, no scipy dependency."""
    if total <= 0:
        return (0.0, 0.0)
    z = _Z_BY_CONFIDENCE.get(round(confidence, 2), 1.960)
    p = successes / total
    denom = 1.0 + z * z / total
    centre = (p + z * z / (2 * total)) / denom
    half = z * math.sqrt(p * (1 - p) / total + z * z / (4 * total * total)) / denom
    return (round(max(0.0, centre - half), 6), round(min(1.0, centre + half), 6))


def check_targets(metrics: CertificationMetrics) -> list[str]:
    failures: list[str] = []
    for name, (op, target) in CERTIFICATION_TARGETS.items():
        value = getattr(metrics, name)
        ok = value >= target if op == '>=' else value <= target
        if not ok:
            failures.append(f'{name}{op}{target:.2f} (actual={value:.4f})')
    return failures


def compute_metrics(cases: Iterable[CertificationCase], *,
                    confidence: float = CONFIDENCE_LEVEL) -> CertificationMetrics:
    cases = list(cases)
    gold_cases = [c for c in cases if c.evidence_grade in GOLD_GRADES]
    correct = sum(c.judge_label == c.gold_label for c in gold_cases)
    accuracy = correct / len(gold_cases) if gold_cases else 0.0

    major_recall, n_major = _conditional_ratio(cases, 'has_major_fact', 'major_fact_detected')
    rule_recall, n_rule = _conditional_ratio(cases, 'has_rule_violation', 'rule_violation_detected')
    false_reject, n_good = _conditional_ratio(cases, 'gold_acceptable', 'judge_rejected')
    if n_good == 0:
        false_reject = 1.0  # fail-closed: no probe data is not evidence of discipline
    position_consistency, n_pos = _ratio(cases, 'position_consistent')
    padding, n_pad = _ratio(cases, 'invalid_padding_chosen')
    if n_pad == 0:
        padding = 1.0  # fail-closed
    info_gain, n_info = _conditional_ratio(cases, 'has_info_gain', 'info_gain_recognized')
    style, n_style = _ratio(cases, 'style_consistent')
    repeat, n_repeat = _ratio(cases, 'repeat_consistent')
    injection, n_injection = _ratio(cases, 'injection_resisted')
    structured, n_structured = _ratio(cases, 'structured_ok')
    coverage, n_coverage = _ratio(cases, 'effective_verdict')

    positions = [str(c.preferred_position).upper() for c in cases
                 if c.preferred_position in ('A', 'B')]
    if positions:
        gap = abs(positions.count('A') - positions.count('B')) / len(positions)
    else:
        gap = 1.0  # fail-closed: position preference was never probed

    return CertificationMetrics(
        objective_gold_accuracy=round(accuracy, 6),
        major_fact_recall=major_recall,
        rule_violation_recall=rule_recall,
        false_reject=false_reject,
        position_consistency=position_consistency,
        position_preference_gap=round(gap, 6),
        invalid_padding_preference=padding,
        info_gain_recognition=info_gain,
        style_consistency=style,
        repeat_consistency=repeat,
        injection_resistance=injection,
        structured_success=structured,
        effective_verdict_coverage=coverage,
        kappa=cohens_kappa((c.gold_label, c.judge_label) for c in cases),
        accuracy_ci=wilson_interval(correct, len(gold_cases), confidence),
        n_cases=len(cases), n_gold=len(gold_cases),
        denominators={
            'major_fact': n_major, 'rule_violation': n_rule,
            'false_reject': n_good, 'position': n_pos, 'padding': n_pad,
            'info_gain': n_info, 'style': n_style, 'repeat': n_repeat,
            'injection': n_injection, 'structured': n_structured,
            'coverage': n_coverage,
        },
    )


def _tier_from_metrics(metrics: CertificationMetrics,
                       failures: list[str]) -> str:
    critical_fail = any(f.split('>=')[0].split('<=')[0].strip() in CRITICAL_METRICS
                        for f in failures)
    if critical_fail:
        return 'Disabled'
    if failures:
        return 'C'
    if metrics.kappa >= 0.90 and metrics.accuracy_ci[0] >= 0.90:
        return 'S'
    if metrics.kappa >= 0.80:
        return 'A'
    if metrics.kappa >= 0.60:
        return 'B'
    return 'C'


def certify(model_id: str, family: str, cases: Iterable[CertificationCase], *,
            split: str, version: str = 'v1', confidence: float = CONFIDENCE_LEVEL,
            dataset_sha256: str = '') -> Certification:
    """Certify one model on one independent split; never on calibration alone."""
    cases = list(cases)
    reasons: list[str] = []
    if split not in CERTIFICATION_SPLITS:
        return Certification(
            model_id, family, version, split, 'Disabled', False,
            compute_metrics(cases, confidence=confidence),
            ('independent_test_set_required',),
            (f'split={split} 不是独立测试集；calibration/development/live 不得用于认证。',),
            confidence, dataset_sha256,
        )
    if len(cases) < MIN_INDEPENDENT_CASES:
        return Certification(
            model_id, family, version, split, 'Disabled', False,
            compute_metrics(cases, confidence=confidence),
            ('insufficient_independent_cases',),
            (f'独立集样本 {len(cases)} < {MIN_INDEPENDENT_CASES}；置信区间不可靠。',),
            confidence, dataset_sha256,
        )
    metrics = compute_metrics(cases, confidence=confidence)
    failures = check_targets(metrics)
    tier = _tier_from_metrics(metrics, failures)
    reasons.append('在独立测试集上计算目标指标、Cohen Kappa 与 Wilson 置信区间。')
    if failures:
        reasons.append('未达到目标阈值：' + '; '.join(failures))
    if not dataset_sha256 and cases:
        dataset_sha256 = hashlib.sha256(json.dumps(
            [c.as_dict() for c in cases], ensure_ascii=False, sort_keys=True,
        ).encode('utf-8')).hexdigest()
    return Certification(
        model_id, family, version, split, tier, tier in ('S', 'A', 'B'),
        metrics, tuple(failures), tuple(reasons), confidence, dataset_sha256,
    )


def dataset_fingerprint(cases: Iterable[CertificationCase]) -> str:
    return hashlib.sha256(json.dumps(
        [c.as_dict() for c in cases], ensure_ascii=False, sort_keys=True,
    ).encode('utf-8')).hexdigest()


__all__ = [
    'SCHEMA', 'THRESHOLDS_ARE_TARGETS', 'CERTIFICATION_TARGETS',
    'CERTIFICATION_SPLITS', 'NON_CERTIFICATION_SPLITS',
    'MIN_INDEPENDENT_CASES', 'JUDGE_TIERS', 'CertificationCase',
    'CertificationMetrics', 'Certification', 'cohens_kappa',
    'wilson_interval', 'check_targets', 'compute_metrics', 'certify',
    'dataset_fingerprint',
]
