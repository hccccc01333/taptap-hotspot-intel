"""Deterministic multi-judge aggregation, dispute flagging, arbitration, calibration.

This module is the offline, rule-based half of the OpsEval judge panel: it
takes raw verdicts that were produced elsewhere and turns them into one
auditable result.  It never calls a model, never reads the clock, never uses
randomness, and has no third-party dependency, so the same input always yields
the same output.

What it guarantees
------------------
* Aggregation is per dimension and weight aware.  A dimension nobody scored is
  ``covered=False`` and keeps ``score=None``; it is never filled with 0 and is
  never silently dropped from the coverage denominator.
* A spread above ``DISAGREEMENT_THRESHOLD`` inside one dimension sets
  ``disagreement=True`` and forces the arbitration decision to ``review``.
* ``arbitrate`` returns ``accept`` / ``reject`` / ``review`` plus
  ``confidence``, ``reason`` and ``contributors``.  An empty panel can only
  ever produce ``review`` -- no verdict never means accept.
* A veto is an explicit ``passed=False`` on a configured critical dimension.
  It rejects outright and is not averaged away; numeric critical scores are
  not vetoes.
* ``calibrate`` reports agreement and mean absolute deviation against human
  labels; with no labels it returns ``uncalibrated=True`` and leaves every
  metric ``None`` instead of inventing numbers.

Policy parameters
-----------------
``ACCEPT_SCORE = 0.85`` and ``REJECT_SCORE = 0.70`` mirror
``ops_eval/config.yaml`` (``acceptance.accept_score: 85`` and
``acceptance.revise_score: 70`` on a 0-100 scale).  ``CRITICAL_DIMENSIONS``
uses the rubric name ``fact_accuracy`` and mirrors
``acceptance.require_critical_dimensions: true``.  All defaults are initial
business-policy parameters, NOT values learned from TapTap data; a sensitivity
analysis is required before any of them is treated as stable.

File location
-------------
The file is ``ops_eval/arbitration.py``.  The legacy package
``ops_eval/arbitration/`` (a model-driven, no-human dispute flow) shadows this
module on a normal ``import ops_eval.arbitration``; until the two are
deliberately consolidated, load this file explicitly (for example with
``importlib.util.spec_from_file_location``) and do not merge the flows
silently.  See ``docs/V4.22-裁判仲裁与校准.md``.
"""
from __future__ import annotations

import copy
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

SCHEMA = 'opseval-arbitration-offline-v1'

DECISION_ACCEPT = 'accept'
DECISION_REJECT = 'reject'
DECISION_REVIEW = 'review'
DECISIONS = (DECISION_ACCEPT, DECISION_REJECT, DECISION_REVIEW)

SCORE_MIN = 0.0
SCORE_MAX = 1.0
#: A numeric score without an explicit pass/fail is binarised at this cut.
PASS_THRESHOLD = 0.5
#: One rubric point on the 0..4 anchor scale = 0.25 on the 0..1 scale.
DISAGREEMENT_THRESHOLD = 0.25
#: "Majority" is strict: pass_rate must be greater than this value.
MAJORITY_THRESHOLD = 0.5
#: ``config.yaml`` acceptance.accept_score: 85 / 100.
ACCEPT_SCORE = 0.85
#: ``config.yaml`` acceptance.revise_score: 70 / 100.
REJECT_SCORE = 0.70
MIN_COVERAGE_FOR_ACCEPT = 0.60
CALIBRATION_THRESHOLD = 0.5
#: ``review`` states a reservation; its confidence never claims certainty.
REVIEW_CONFIDENCE_CAP = 0.49
DEFAULT_DIMENSION_WEIGHT = 1.0
DEFAULT_JUDGE_WEIGHT = 1.0
#: Rubric dimension names that block acceptance when they fail or are missing.
CRITICAL_DIMENSIONS = ('fact_accuracy',)
DECIMALS = 6
JUDGE_ID_MAX_CHARS = 120
DIMENSION_MAX_CHARS = 120
MAX_REASON_CHARS = 400

PROXY_NOTE = (
    '聚合与仲裁结果均为代理信号，不是事实核验、人工批准、发布授权或生产晋升；'
    '外部效度只能来自可观察的公开行为与已核验事实。'
)


class ArbitrationError(ValueError):
    """Raised when an input cannot be interpreted without guessing."""


# ---------------------------------------------------------------------------
# validation helpers
# ---------------------------------------------------------------------------

def _number(value: Any, field_name: str, *, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ArbitrationError(
            f'{field_name} 必须是数字（bool 不算数字），收到 {type(value).__name__}')
    result = float(value)
    if not math.isfinite(result):
        raise ArbitrationError(f'{field_name} 必须是有限数字，收到 {result!r}')
    if result < low or result > high:
        raise ArbitrationError(
            f'{field_name} 必须落在 [{low}, {high}]，收到 {result}')
    return result


def _identifier(value: Any, field_name: str, *, max_chars: int) -> str:
    if not isinstance(value, str):
        raise ArbitrationError(
            f'{field_name} 必须是字符串，收到 {type(value).__name__}')
    text = value.strip()
    if not text:
        raise ArbitrationError(f'{field_name} 不能为空')
    if len(text) > max_chars:
        raise ArbitrationError(
            f'{field_name} 超过 {max_chars} 字符，拒绝静默截断（会合并不同 id）')
    return text


def _rationale(value: Any) -> str:
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ArbitrationError(
            f'reason 必须是字符串，收到 {type(value).__name__}')
    return value.strip()[:MAX_REASON_CHARS]


def _weights(value: Any, field_name: str) -> dict[str, float]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ArbitrationError(
            f'{field_name} 必须是 {{名称: 权重}} 映射，收到 {type(value).__name__}')
    resolved: dict[str, float] = {}
    for raw_name, raw_weight in value.items():
        if not isinstance(raw_name, str) or not raw_name.strip():
            raise ArbitrationError(f'{field_name} 的键必须是非空字符串')
        name = raw_name.strip()
        weight = _number(raw_weight, f'{field_name}[{name}]',
                         low=0.0, high=math.inf)
        if weight <= 0.0:
            raise ArbitrationError(f'{field_name}[{name}] 必须大于 0')
        resolved[name] = weight
    return resolved


def _critical_dimensions(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)):
        raise ArbitrationError('critical_dimensions 必须是维度名序列，不能是单个字符串')
    if not isinstance(value, Iterable):
        raise ArbitrationError(
            f'critical_dimensions 必须是可迭代对象，收到 {type(value).__name__}')
    names: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ArbitrationError('critical_dimensions 的每一项必须是非空字符串')
        names.append(item.strip())
    return tuple(sorted(set(names)))


# ---------------------------------------------------------------------------
# verdict model
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class JudgeVerdict:
    """One judge's verdict on one dimension.

    Exactly one of ``score`` (0..1) and ``passed`` (bool) must be supplied.
    ``confidence`` is in 0..1 and scales the verdict's effective weight.
    """

    judge_id: str
    dimension: str
    score: float | None = None
    passed: bool | None = None
    confidence: float = 1.0
    reason: str = ''

    def __post_init__(self) -> None:
        object.__setattr__(self, 'judge_id', _identifier(
            self.judge_id, 'judge_id', max_chars=JUDGE_ID_MAX_CHARS))
        object.__setattr__(self, 'dimension', _identifier(
            self.dimension, 'dimension', max_chars=DIMENSION_MAX_CHARS))
        object.__setattr__(self, 'reason', _rationale(self.reason))
        object.__setattr__(self, 'confidence', _number(
            self.confidence, 'confidence', low=SCORE_MIN, high=SCORE_MAX))
        if self.passed is not None and not isinstance(self.passed, bool):
            raise ArbitrationError(
                f'passed 必须是 bool，收到 {type(self.passed).__name__}')
        has_score = self.score is not None
        has_pass = self.passed is not None
        if has_score and has_pass:
            raise ArbitrationError('JudgeVerdict 不能同时给出 score 与 passed')
        if not has_score and not has_pass:
            raise ArbitrationError('JudgeVerdict 必须给出 score 或 passed 之一')
        if has_score:
            object.__setattr__(self, 'score', _number(
                self.score, 'score', low=SCORE_MIN, high=SCORE_MAX))

    @property
    def normalized_score(self) -> float:
        """The 0..1 value this verdict contributes (pass=1, fail=0)."""
        if self.score is not None:
            return self.score
        return 1.0 if self.passed else 0.0

    def binary_pass(self, threshold: float = PASS_THRESHOLD) -> bool:
        """Pass/fail reading used by majority and pass-rate metrics."""
        if self.passed is not None:
            return self.passed
        return bool(self.score is not None and self.score >= threshold)

    def as_dict(self) -> dict[str, Any]:
        return {
            'judge_id': self.judge_id,
            'dimension': self.dimension,
            'score': self.score,
            'passed': self.passed,
            'confidence': self.confidence,
            'reason': self.reason,
        }


_VERDICT_FIELDS = frozenset(
    {'judge_id', 'dimension', 'score', 'passed', 'confidence', 'reason'})


def _coerce_verdict(value: Any, index: int) -> JudgeVerdict:
    if isinstance(value, JudgeVerdict):
        return value
    if isinstance(value, Mapping):
        unknown = [key for key in value if key not in _VERDICT_FIELDS]
        if unknown:
            raise ArbitrationError(
                f'judgments[{index}] 含未知字段: {sorted(map(str, unknown))}')
        if 'judge_id' not in value or 'dimension' not in value:
            raise ArbitrationError(
                f'judgments[{index}] 缺少 judge_id 或 dimension')
        return JudgeVerdict(
            judge_id=value['judge_id'],
            dimension=value['dimension'],
            score=value.get('score'),
            passed=value.get('passed'),
            confidence=value.get('confidence', 1.0),
            reason=value.get('reason', ''),
        )
    raise ArbitrationError(
        f'judgments[{index}] 类型不支持: {type(value).__name__}')


def _coerce_verdicts(judgments: Any) -> list[JudgeVerdict]:
    if judgments is None or isinstance(judgments, (str, bytes)):
        raise ArbitrationError('judgments 必须是判决序列，不能是 None 或字符串')
    if isinstance(judgments, Mapping):
        raise ArbitrationError('judgments 必须是判决序列，不能是单个映射')
    if not isinstance(judgments, Iterable):
        raise ArbitrationError(
            f'judgments 必须是可迭代对象，收到 {type(judgments).__name__}')
    return [_coerce_verdict(item, index)
            for index, item in enumerate(judgments)]


def _check_unique(verdicts: Iterable[JudgeVerdict]) -> None:
    seen: set[tuple[str, str]] = set()
    for verdict in verdicts:
        key = (verdict.judge_id, verdict.dimension)
        if key in seen:
            raise ArbitrationError(
                f'同一裁判对同一维度重复判决: {verdict.judge_id} / {verdict.dimension}')
        seen.add(key)


# ---------------------------------------------------------------------------
# aggregation
# ---------------------------------------------------------------------------

def _dimension_report(name: str, verdicts: Iterable[JudgeVerdict], *,
                      dimension_weight: float,
                      judge_weights: Mapping[str, float],
                      disagreement_threshold: float,
                      pass_threshold: float) -> dict[str, Any]:
    ordered = sorted(verdicts, key=lambda item: item.judge_id)
    rows = [(verdict,
             judge_weights.get(verdict.judge_id, DEFAULT_JUDGE_WEIGHT)
             * verdict.confidence)
            for verdict in ordered]
    reasons = [{'judge_id': verdict.judge_id, 'reason': verdict.reason}
               for verdict in ordered if verdict.reason]
    total_weight = math.fsum(weight for _, weight in rows)
    if total_weight <= 0.0:
        return {
            'dimension': name,
            'dimension_weight': dimension_weight,
            'covered': False,
            'score': None,
            'judges': len(rows),
            'contributors': [],
            'pass_rate': None,
            'confidence': None,
            'spread': None,
            'disagreement': False,
            'reasons': reasons,
            'note': '无有效权重：缺维度不补 0，只降低整体覆盖率',
        }

    scored = [(verdict.normalized_score, weight)
              for verdict, weight in rows if weight > 0.0]
    weight_sum = math.fsum(weight for _, weight in scored)
    score = math.fsum(value * weight for value, weight in scored) / weight_sum
    votes = [verdict.binary_pass(pass_threshold)
             for verdict, weight in rows if weight > 0.0]
    pass_rate = sum(1 for vote in votes if vote) / len(votes)
    values = [value for value, _ in scored]
    spread = (max(values) - min(values)) if len(values) >= 2 else None
    mean_confidence = math.fsum(
        verdict.confidence for verdict, weight in rows if weight > 0.0) / len(votes)
    return {
        'dimension': name,
        'dimension_weight': dimension_weight,
        'covered': True,
        'score': round(score, DECIMALS),
        'judges': len(rows),
        'contributors': sorted(
            {verdict.judge_id for verdict, weight in rows if weight > 0.0}),
        'pass_rate': round(pass_rate, DECIMALS),
        'confidence': round(mean_confidence, DECIMALS),
        'spread': None if spread is None else round(spread, DECIMALS),
        'disagreement': spread is not None and spread > disagreement_threshold,
        'reasons': reasons,
    }


def _aggregate(verdicts: list[JudgeVerdict], *,
               dimension_weights: Any,
               judge_weights: Any,
               disagreement_threshold: Any,
               pass_threshold: Any) -> dict[str, Any]:
    dimension_weight_map = _weights(dimension_weights, 'dimension_weights')
    judge_weight_map = _weights(judge_weights, 'judge_weights')
    threshold = _number(disagreement_threshold, 'disagreement_threshold',
                        low=0.0, high=1.0)
    pass_cut = _number(pass_threshold, 'pass_threshold', low=0.0, high=1.0)

    grouped: dict[str, list[JudgeVerdict]] = {}
    for verdict in verdicts:
        grouped.setdefault(verdict.dimension, []).append(verdict)
    seen_dimensions = sorted(grouped)
    configured = sorted(set(seen_dimensions) | set(dimension_weight_map))

    dimensions: dict[str, dict[str, Any]] = {}
    for name in configured:
        dimensions[name] = _dimension_report(
            name,
            grouped.get(name, ()),
            dimension_weight=dimension_weight_map.get(
                name, DEFAULT_DIMENSION_WEIGHT),
            judge_weights=judge_weight_map,
            disagreement_threshold=threshold,
            pass_threshold=pass_cut,
        )

    covered = [name for name in configured if dimensions[name]['covered']]
    total_weight = math.fsum(
        dimensions[name]['dimension_weight'] for name in configured)
    covered_weight = math.fsum(
        dimensions[name]['dimension_weight'] for name in covered)

    overall_score: float | None = None
    coverage = 0.0
    pass_rate: float | None = None
    confidence: float | None = None
    spreads: list[float] = []
    if covered and covered_weight > 0.0:
        coverage = covered_weight / total_weight
        overall_score = round(math.fsum(
            dimensions[name]['dimension_weight'] * dimensions[name]['score']
            for name in covered) / covered_weight, DECIMALS)
        pass_rate = round(math.fsum(
            dimensions[name]['dimension_weight'] * dimensions[name]['pass_rate']
            for name in covered) / covered_weight, DECIMALS)
        confidence = round(math.fsum(
            dimensions[name]['dimension_weight'] * dimensions[name]['confidence']
            for name in covered) / covered_weight, DECIMALS)
        spreads = [dimensions[name]['spread'] for name in covered
                   if dimensions[name]['spread'] is not None]

    return {
        'schema': SCHEMA,
        'judgments': len(verdicts),
        'judges': sorted({verdict.judge_id for verdict in verdicts}),
        'judge_count': len({verdict.judge_id for verdict in verdicts}),
        'dimensions': dimensions,
        'configured_dimensions': configured,
        'covered_dimensions': covered,
        'missing_dimensions': [name for name in configured
                               if not dimensions[name]['covered']],
        'overall_score': overall_score,
        'coverage': round(coverage, DECIMALS),
        'pass_rate': pass_rate,
        'confidence': confidence,
        'disagreement': any(dimensions[name]['disagreement'] for name in covered),
        'disagreement_dimensions': [name for name in covered
                                    if dimensions[name]['disagreement']],
        'max_spread': round(max(spreads), DECIMALS) if spreads else None,
        'mean_spread': (round(math.fsum(spreads) / len(spreads), DECIMALS)
                        if spreads else None),
        'thresholds': {
            'disagreement_threshold': threshold,
            'pass_threshold': pass_cut,
        },
        'weights': {
            'dimensions': dict(dimension_weight_map),
            'judges': dict(judge_weight_map),
            'default_dimension': DEFAULT_DIMENSION_WEIGHT,
            'default_judge': DEFAULT_JUDGE_WEIGHT,
        },
        'offline': True,
        'model_calls': 0,
        'proxy_only': True,
        'note': PROXY_NOTE + ' 缺失维度不计 0，只降低 coverage。',
    }


def aggregate(judgments: Iterable[JudgeVerdict | Mapping[str, Any]], *,
              dimension_weights: Mapping[str, float] | None = None,
              judge_weights: Mapping[str, float] | None = None,
              disagreement_threshold: float = DISAGREEMENT_THRESHOLD,
              pass_threshold: float = PASS_THRESHOLD) -> dict[str, Any]:
    """Aggregate per-dimension verdicts without filling missing dimensions.

    ``dimension_weights`` and ``judge_weights`` default to 1.0.  A verdict's
    effective weight is ``judge_weight * confidence``; a dimension whose
    effective weight is zero is reported as uncovered, never as score 0.
    """
    verdicts = _coerce_verdicts(judgments)
    _check_unique(verdicts)
    return _aggregate(
        verdicts,
        dimension_weights=dimension_weights,
        judge_weights=judge_weights,
        disagreement_threshold=disagreement_threshold,
        pass_threshold=pass_threshold,
    )


# ---------------------------------------------------------------------------
# arbitration
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ArbitrationResult:
    """One auditable arbitration outcome (never a publication approval)."""

    decision: str
    confidence: float
    reason: str
    contributors: tuple[str, ...]
    basis: str
    aggregate: dict[str, Any]
    vetoes: tuple[dict[str, Any], ...] = ()
    calibration: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            'schema': SCHEMA,
            'decision': self.decision,
            'confidence': self.confidence,
            'reason': self.reason,
            'contributors': list(self.contributors),
            'basis': self.basis,
            'vetoes': [dict(item) for item in self.vetoes],
            'calibration': (copy.deepcopy(self.calibration)
                            if self.calibration is not None else None),
            'aggregate': copy.deepcopy(self.aggregate),
            'offline': True,
            'model_calls': 0,
            'proxy_only': True,
        }


def _aggregate_contributors(result: Mapping[str, Any]) -> tuple[str, ...]:
    names: set[str] = set()
    for dimension in result['covered_dimensions']:
        names.update(result['dimensions'][dimension]['contributors'])
    return tuple(sorted(names))


def _evidence_confidence(result: Mapping[str, Any]) -> float:
    """coverage x mean judge confidence, clamped to 0..1."""
    coverage = float(result['coverage'] or 0.0)
    confidence = float(result['confidence'] or 0.0)
    return max(0.0, min(1.0, coverage * confidence))


def arbitrate(judgments: Iterable[JudgeVerdict | Mapping[str, Any]], *,
              dimension_weights: Mapping[str, float] | None = None,
              judge_weights: Mapping[str, float] | None = None,
              critical_dimensions: Iterable[str] = CRITICAL_DIMENSIONS,
              disagreement_threshold: float = DISAGREEMENT_THRESHOLD,
              majority_threshold: float = MAJORITY_THRESHOLD,
              accept_score: float = ACCEPT_SCORE,
              reject_score: float = REJECT_SCORE,
              min_coverage: float = MIN_COVERAGE_FOR_ACCEPT,
              pass_threshold: float = PASS_THRESHOLD,
              calibration: Mapping[str, Any] | None = None) -> ArbitrationResult:
    """Turn a panel's verdicts into accept / reject / review.

    Rule precedence (first match wins, documented in the V4.22 note):

    1. explicit fail on a critical dimension -> ``reject`` (one-vote veto);
    2. no verdict at all -> ``review`` (an empty panel never accepts);
    3. no covered dimension -> ``review``;
    4. any dimension spread above the threshold -> ``review``;
    5. weighted score below ``reject_score`` -> ``reject``;
    6. a critical dimension was not evaluated -> ``review``;
    7. coverage below ``min_coverage`` -> ``review``;
    8. score >= ``accept_score`` and strict pass majority -> ``accept``;
    9. otherwise -> ``review``.

    ``calibration`` is attached for audit only; it never changes a decision.
    """
    verdicts = _coerce_verdicts(judgments)
    _check_unique(verdicts)
    critical = _critical_dimensions(critical_dimensions)
    majority = _number(majority_threshold, 'majority_threshold',
                       low=0.0, high=1.0)
    accept_at = _number(accept_score, 'accept_score', low=0.0, high=1.0)
    reject_at = _number(reject_score, 'reject_score', low=0.0, high=1.0)
    if reject_at > accept_at:
        raise ArbitrationError(
            f'reject_score({reject_at}) 不得高于 accept_score({accept_at})')
    coverage_floor = _number(min_coverage, 'min_coverage', low=0.0, high=1.0)

    result = _aggregate(
        verdicts,
        dimension_weights=dimension_weights,
        judge_weights=judge_weights,
        disagreement_threshold=disagreement_threshold,
        pass_threshold=pass_threshold,
    )
    calibration_result: dict[str, Any] | None = None
    if calibration is not None:
        if not isinstance(calibration, Mapping):
            raise ArbitrationError(
                f'calibration 必须是映射，收到 {type(calibration).__name__}')
        calibration_result = copy.deepcopy(dict(calibration))

    vetoes = tuple(
        {
            'judge_id': verdict.judge_id,
            'dimension': verdict.dimension,
            'confidence': verdict.confidence,
            'reason': verdict.reason,
        }
        for verdict in sorted(verdicts, key=lambda item: (item.dimension,
                                                          item.judge_id))
        if verdict.dimension in critical and verdict.passed is False
    )
    if vetoes:
        confidence = round(max(item['confidence'] for item in vetoes), DECIMALS)
        contributors = tuple(sorted({item['judge_id'] for item in vetoes}))
        reason = '关键维度一票否决：' + '；'.join(
            f"{item['dimension']} 由 {item['judge_id']} 判 fail"
            for item in vetoes)
        return ArbitrationResult(
            DECISION_REJECT, confidence, reason, contributors,
            'critical_veto', result, vetoes, calibration_result)

    if not verdicts:
        return ArbitrationResult(
            DECISION_REVIEW, 0.0,
            '无任何裁判判决：不得默认接受，只能交人工复核或补充评审。',
            (), 'no_judgment', result, (), calibration_result)

    score = result['overall_score']
    if score is None:
        return ArbitrationResult(
            DECISION_REVIEW, 0.0,
            '没有任何维度获得有效权重，无法形成裁决；缺维度不补 0。',
            (), 'no_covered_dimension', result, (), calibration_result)

    if result['disagreement']:
        confidence = round(
            min(REVIEW_CONFIDENCE_CAP, _evidence_confidence(result)), DECIMALS)
        reason = ('评审间分差超过阈值（'
                  + '、'.join(result['disagreement_dimensions'])
                  + '），不强迫一致，转人工复核。')
        return ArbitrationResult(
            DECISION_REVIEW, confidence, reason,
            _aggregate_contributors(result), 'disagreement',
            result, (), calibration_result)

    if score < reject_at:
        margin = ((reject_at - score) / reject_at) if reject_at > 0.0 else 1.0
        confidence = round(min(
            1.0, _evidence_confidence(result) * max(0.0, min(1.0, margin))),
            DECIMALS)
        reason = f'加权分 {score:.4f} 低于拒绝阈值 {reject_at:.2f}。'
        return ArbitrationResult(
            DECISION_REJECT, confidence, reason,
            _aggregate_contributors(result), 'weighted_below_reject',
            result, (), calibration_result)

    missing_critical = [name for name in critical
                        if name not in result['covered_dimensions']]
    if missing_critical:
        confidence = round(
            min(REVIEW_CONFIDENCE_CAP, _evidence_confidence(result)), DECIMALS)
        reason = ('关键维度未被评审：' + '、'.join(missing_critical)
                  + '，不允许自动接受。')
        return ArbitrationResult(
            DECISION_REVIEW, confidence, reason,
            _aggregate_contributors(result), 'critical_dimension_missing',
            result, (), calibration_result)

    if result['coverage'] < coverage_floor:
        confidence = round(
            min(REVIEW_CONFIDENCE_CAP, _evidence_confidence(result)), DECIMALS)
        reason = (f'维度覆盖率 {result["coverage"]:.4f} 低于 {coverage_floor:.2f}，'
                  '证据不足，不允许自动接受。')
        return ArbitrationResult(
            DECISION_REVIEW, confidence, reason,
            _aggregate_contributors(result), 'insufficient_coverage',
            result, (), calibration_result)

    if score >= accept_at:
        if result['pass_rate'] > majority:
            margin = ((score - accept_at) / (1.0 - accept_at)
                      if accept_at < 1.0 else 1.0)
            confidence = round(min(
                1.0, _evidence_confidence(result) * max(0.0, min(1.0, margin))),
                DECIMALS)
            reason = (f'加权分 {score:.4f} 达到接受阈值 {accept_at:.2f}，'
                      f'通过率 {result["pass_rate"]:.4f} 超过严格多数。')
            return ArbitrationResult(
                DECISION_ACCEPT, confidence, reason,
                _aggregate_contributors(result), 'accept',
                result, (), calibration_result)
        confidence = round(
            min(REVIEW_CONFIDENCE_CAP, _evidence_confidence(result)), DECIMALS)
        reason = (f'分数达标但通过率 {result["pass_rate"]:.4f} 未超过严格多数，'
                  '不允许自动接受。')
        return ArbitrationResult(
            DECISION_REVIEW, confidence, reason,
            _aggregate_contributors(result), 'majority_not_reached',
            result, (), calibration_result)

    confidence = round(
        min(REVIEW_CONFIDENCE_CAP, _evidence_confidence(result)), DECIMALS)
    reason = (f'加权分 {score:.4f} 落在复核区间 '
              f'[{reject_at:.2f}, {accept_at:.2f})，转人工复核。')
    return ArbitrationResult(
        DECISION_REVIEW, confidence, reason,
        _aggregate_contributors(result), 'between_thresholds',
        result, (), calibration_result)


# ---------------------------------------------------------------------------
# calibration against human labels
# ---------------------------------------------------------------------------

def _label_value(value: Any, field_name: str) -> float:
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    return _number(value, field_name, low=SCORE_MIN, high=SCORE_MAX)


@dataclass(frozen=True)
class CalibrationSample:
    """One historical judge score paired with a human label (or None)."""

    judge_score: float | bool
    human_label: float | bool | None = None
    judge_id: str = ''

    def __post_init__(self) -> None:
        object.__setattr__(self, 'judge_score',
                           _label_value(self.judge_score, 'judge_score'))
        if self.human_label is not None:
            object.__setattr__(self, 'human_label',
                               _label_value(self.human_label, 'human_label'))
        if not isinstance(self.judge_id, str):
            raise ArbitrationError(
                f'judge_id 必须是字符串，收到 {type(self.judge_id).__name__}')
        object.__setattr__(self, 'judge_id', self.judge_id.strip())


_SAMPLE_FIELDS = frozenset({'judge_score', 'human_label', 'judge_id'})


def _coerce_samples(samples: Any) -> list[CalibrationSample]:
    if samples is None:
        return []
    if isinstance(samples, (str, bytes)) or isinstance(samples, Mapping):
        raise ArbitrationError('samples 必须是样本序列，不能是字符串或单个映射')
    if not isinstance(samples, Iterable):
        raise ArbitrationError(
            f'samples 必须是可迭代对象，收到 {type(samples).__name__}')
    rows: list[CalibrationSample] = []
    for index, item in enumerate(samples):
        if isinstance(item, CalibrationSample):
            rows.append(item)
            continue
        if isinstance(item, Mapping):
            unknown = [key for key in item if key not in _SAMPLE_FIELDS]
            if unknown:
                raise ArbitrationError(
                    f'samples[{index}] 含未知字段: {sorted(map(str, unknown))}')
            if 'judge_score' not in item:
                raise ArbitrationError(f'samples[{index}] 缺少 judge_score')
            rows.append(CalibrationSample(
                judge_score=item['judge_score'],
                human_label=item.get('human_label'),
                judge_id=item.get('judge_id', ''),
            ))
            continue
        raise ArbitrationError(
            f'samples[{index}] 类型不支持: {type(item).__name__}')
    return rows


def _calibration_metrics(rows: list[CalibrationSample], threshold: float
                         ) -> dict[str, Any]:
    def binarize(value: float) -> int:
        return 1 if value >= threshold else 0

    agreements = [1 if binarize(row.judge_score) == binarize(row.human_label)
                  else 0 for row in rows]
    deviations = [row.judge_score - row.human_label for row in rows]
    return {
        'labeled': len(rows),
        'agreement': round(sum(agreements) / len(rows), DECIMALS),
        'mean_abs_deviation': round(
            math.fsum(abs(value) for value in deviations) / len(rows), DECIMALS),
        'mean_bias': round(
            math.fsum(deviations) / len(rows), DECIMALS),
    }


def calibrate(samples: Iterable[CalibrationSample | Mapping[str, Any]] | None = None,
              *, threshold: float = CALIBRATION_THRESHOLD) -> dict[str, Any]:
    """Agreement / deviation of historical judge scores vs human labels.

    Empty input, or input whose rows carry no human label, is *uncalibrated*:
    every metric stays ``None`` and ``uncalibrated`` is ``True``.  No number is
    invented to fill the gap, and passing a calibration into ``arbitrate``
    does not alter any decision.
    """
    cut = _number(threshold, 'threshold', low=0.0, high=1.0)
    rows = _coerce_samples(samples)
    labeled = [row for row in rows if row.human_label is not None]
    result: dict[str, Any] = {
        'schema': SCHEMA,
        'total': len(rows),
        'labeled': len(labeled),
        'agreement': None,
        'mean_abs_deviation': None,
        'mean_bias': None,
        'threshold': cut,
        'per_judge': {},
        'unattributed': 0,
        'uncalibrated': True,
        'offline': True,
        'model_calls': 0,
        'note': ('无人工标签：不计算一致率/平均偏差，保持未校准状态（不伪造数字）。'
                 if not labeled else
                 '一致率按阈值二分后计算；平均偏差为裁判分减人工标签的有符号均值，'
                 '只描述本批历史，不构成校准映射。'),
    }
    if not labeled:
        return result

    metrics = _calibration_metrics(labeled, cut)
    result.update({
        'uncalibrated': False,
        'agreement': metrics['agreement'],
        'mean_abs_deviation': metrics['mean_abs_deviation'],
        'mean_bias': metrics['mean_bias'],
    })
    grouped: dict[str, list[CalibrationSample]] = {}
    for row in labeled:
        grouped.setdefault(row.judge_id, []).append(row)
    per_judge: dict[str, dict[str, Any]] = {}
    for judge_id in sorted(grouped):
        if not judge_id:
            result['unattributed'] = len(grouped[judge_id])
            continue
        per_judge[judge_id] = _calibration_metrics(grouped[judge_id], cut)
    result['per_judge'] = per_judge
    return result


# ---------------------------------------------------------------------------
# frozen policy snapshot
# ---------------------------------------------------------------------------

POLICY: Mapping[str, Any] = MappingProxyType({
    'schema': SCHEMA,
    'accept_score': ACCEPT_SCORE,
    'reject_score': REJECT_SCORE,
    'majority_threshold': MAJORITY_THRESHOLD,
    'disagreement_threshold': DISAGREEMENT_THRESHOLD,
    'min_coverage_for_accept': MIN_COVERAGE_FOR_ACCEPT,
    'pass_threshold': PASS_THRESHOLD,
    'calibration_threshold': CALIBRATION_THRESHOLD,
    'critical_dimensions': CRITICAL_DIMENSIONS,
    'review_confidence_cap': REVIEW_CONFIDENCE_CAP,
    'default_dimension_weight': DEFAULT_DIMENSION_WEIGHT,
    'default_judge_weight': DEFAULT_JUDGE_WEIGHT,
})


def policy() -> dict[str, Any]:
    """A mutable copy of the frozen policy constants (module stays unchanged)."""
    snapshot: dict[str, Any] = dict(POLICY)
    snapshot['critical_dimensions'] = list(POLICY['critical_dimensions'])
    return snapshot


__all__ = [
    'SCHEMA', 'DECISION_ACCEPT', 'DECISION_REJECT', 'DECISION_REVIEW',
    'DECISIONS', 'SCORE_MIN', 'SCORE_MAX', 'PASS_THRESHOLD',
    'DISAGREEMENT_THRESHOLD', 'MAJORITY_THRESHOLD', 'ACCEPT_SCORE',
    'REJECT_SCORE', 'MIN_COVERAGE_FOR_ACCEPT', 'CALIBRATION_THRESHOLD',
    'REVIEW_CONFIDENCE_CAP', 'DEFAULT_DIMENSION_WEIGHT',
    'DEFAULT_JUDGE_WEIGHT', 'CRITICAL_DIMENSIONS', 'DECIMALS', 'POLICY',
    'PROXY_NOTE', 'ArbitrationError', 'JudgeVerdict', 'ArbitrationResult',
    'CalibrationSample', 'aggregate', 'arbitrate', 'calibrate', 'policy',
]
