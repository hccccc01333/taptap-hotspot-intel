"""Standalone (pointwise) scoring of one artifact.

The business qualification line here is computed from this artifact's own
evidence only.  It deliberately never consults pairwise wins, listwise ranks,
or any other artifact's result.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ops_eval.schemas import NOT_APPLICABLE, RubricDimension

from . import aggregation
from .common import (PROXY_NOTE, cfg, finite_float, load_config,
                     proxy_authorization)

SCHEMA = 'opseval-pointwise-v0.1'
# Initial business parameters: they require validation before being treated
# as anything more than calibration defaults.
VETO_FLOOR = 50.0
MIN_JUDGE_COUNT = 1


@dataclass(frozen=True)
class PointwiseResult:
    artifact_id: str
    score: float
    dimension_scores: dict[str, float]
    vetoes: tuple[str, ...]
    business_qualified: bool
    business_qualification_line: str
    reason_codes: tuple[str, ...]
    consensus: dict[str, Any]
    confirmed_issues: tuple[str, ...]
    proxy_flags: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            'schema': SCHEMA, 'artifact_id': self.artifact_id,
            'score': self.score, 'dimension_scores': dict(self.dimension_scores),
            'vetoes': list(self.vetoes),
            'business_qualified': self.business_qualified,
            'business_qualification_line': self.business_qualification_line,
            'reason_codes': list(self.reason_codes),
            'consensus': dict(self.consensus),
            'confirmed_issues': list(self.confirmed_issues),
            'proxy_flags': list(self.proxy_flags),
            'pairwise_independent': True,
            'proxy_only': True, 'authorization': proxy_authorization(),
            'note': PROXY_NOTE,
        }


def _dimension_map(dimensions: Any) -> dict[str, Any]:
    if isinstance(dimensions, Mapping):
        return dict(dimensions)
    if isinstance(dimensions, Sequence) and not isinstance(dimensions, (str, bytes)):
        return {getattr(item, 'name', str(index)): item
                for index, item in enumerate(dimensions)}
    return {}


def score_pointwise(artifact: Any, dimensions: Any,
                    *, judgments: Sequence[Any] = (),
                    aggregated: Mapping[str, Any] | None = None,
                    factuality: Mapping[str, Any] | None = None,
                    applicability: Mapping[str, Any] | None = None,
                    family_cap: float = 0.5,
                    conservative_dimensions: set[str] | None = None,
                    critical_dimensions: Sequence[str] = (),
                    config: Mapping[str, Any] | None = None) -> PointwiseResult:
    config = config if config is not None else load_config()
    dim_map = _dimension_map(dimensions)
    critical = list(critical_dimensions) or [
        name for name, spec in dim_map.items()
        if (spec.get('veto', False) if isinstance(spec, Mapping)
            else bool(getattr(spec, 'veto', False)))
    ]
    fused = dict(aggregated) if aggregated is not None else aggregation.fuse(
        aggregation.signals_from_judgments(judgments),
        dim_map, family_cap=family_cap,
        conservative_dimensions=conservative_dimensions,
        critical_dimensions=critical)
    scores = {name: finite_float(value) for name, value in fused.get('dimension_scores', {}).items()}
    score = finite_float(fused.get('score'), 0.0)

    vetoes: list[str] = []
    confirmed: list[str] = []
    factuality = factuality if isinstance(factuality, Mapping) else {}
    for issue in factuality.get('confirmed_issues') or []:
        if not isinstance(issue, Mapping):
            continue
        code = str(issue.get('code') or 'unspecified')
        category = str(issue.get('category') or 'factual')
        confirmed.append(code)
        vetoes.append(f'{category}:{code}')
    for name, spec in dim_map.items():
        is_veto = (spec.get('veto', False) if isinstance(spec, Mapping)
                   else bool(getattr(spec, 'veto', False)))
        if is_veto and finite_float(scores.get(name), 0.0) < VETO_FLOOR:
            vetoes.append(f'dimension:{name}:below_veto_floor')

    proxy_flags: list[str] = []
    for judgment in judgments:
        for flag in (getattr(judgment, 'flagged_issues', None) or ()):
            proxy_flags.append(str(flag))

    reasons: list[str] = []
    accept_cfg = config.get('acceptance') if isinstance(config, Mapping) else {}
    floor = finite_float(cfg(accept_cfg, 'revise_score', 70), 70.0)
    require_critical = bool(cfg(accept_cfg, 'require_critical_dimensions', True))
    consensus = dict(fused.get('consensus') or {})
    judge_count = int(consensus.get('judge_count', 0) or 0)
    if judge_count < MIN_JUDGE_COUNT:
        reasons.append('insufficient_valid_judgments')
    if finite_float(fused.get('coverage'), 1.0) <= 0:
        reasons.append('no_rubric_dimension_scored')
    if score < floor:
        reasons.append(f'score_below_pointwise_floor:{floor:g}')
    if require_critical and not bool(consensus.get('critical_dimensions_ok', True)):
        reasons.append('critical_dimension_below_floor')
    if str(factuality.get('status') or '') == 'failed':
        reasons.append('deterministic_fact_check_failed')
    if applicability is not None and str(applicability.get('status') or '') == NOT_APPLICABLE:
        reasons.append('not_applicable_for_hotspot')
    if confirmed:
        reasons.append('confirmed_veto_present')

    qualified = not reasons
    if qualified:
        line = (
            f'业务可用（仅代理信号）：score={score:.1f}/{floor:g} 下限，'
            f'{len(dim_map)} 个维度已评，无确定性事实否决，关键点均达标；'
            '不参考 pairwise/listwise 名次。')
    else:
        line = f'业务不可用（仅代理信号）：{", ".join(reasons)}；不参考 pairwise/listwise 名次。'
    return PointwiseResult(
        artifact_id=str(getattr(artifact, 'artifact_id', '') or ''),
        score=round(score, 3), dimension_scores=scores,
        vetoes=tuple(dict.fromkeys(vetoes)), business_qualified=qualified,
        business_qualification_line=line, reason_codes=tuple(reasons),
        consensus=consensus, confirmed_issues=tuple(dict.fromkeys(confirmed)),
        proxy_flags=tuple(proxy_flags))
