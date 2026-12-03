# -*- coding: utf-8 -*-
"""Single-variable ablation (spec §13).

A module can only be credited with a marginal effect when the two compared
configurations differ in **exactly one** variable on the same frozen dataset.
Version-to-version differences are always reported as combined effects: never
attribute every change between V(n) and V(n+1) to one module.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from ops_eval.store import OpsEvalStore, content_hash

from .common import (
    DESIGN_PARAMETER_NOTE, ExperimentError, FrozenDataset, experiment_run_id,
    record_run, utc_now,
)
from ops_eval.statistics import bootstrap

SCHEMA = 'opseval-ablation-v0.1'
MULTI_CHANGE_NOTE = (
    '两个版本之间存在多个变量变化；本结果是版本级综合差异，'
    '不能归因到单一模块。请使用单变量消融实验。'
)


@dataclass(frozen=True)
class AblationResult:
    name: str
    baseline_hash: str
    variant_hash: str
    dataset_hash: str
    changed_variables: tuple[str, ...]
    attributable: bool
    baseline_metric: float | None
    variant_metric: float | None
    delta: float | None
    ci: dict[str, Any]
    note: str

    def as_dict(self) -> dict[str, Any]:
        return {'schema': SCHEMA, 'name': self.name,
                'baseline_hash': self.baseline_hash, 'variant_hash': self.variant_hash,
                'dataset_hash': self.dataset_hash,
                'changed_variables': list(self.changed_variables),
                'attributable': self.attributable,
                'baseline_metric': self.baseline_metric,
                'variant_metric': self.variant_metric, 'delta': self.delta,
                'ci': self.ci, 'note': self.note}


def diff_configs(baseline: Mapping[str, Any], variant: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """Return {variable: {'before': ..., 'after': ...}} for all differing keys."""
    keys = sorted(set(baseline) | set(variant))
    return {key: {'before': baseline.get(key), 'after': variant.get(key)}
            for key in keys
            if content_hash(baseline.get(key)) != content_hash(variant.get(key))}


def _metric_payload(metric: Any) -> tuple[list[float], list[str] | None, float | None]:
    """Normalise a runner result: number, {scores,...}, or {value:...}."""
    if isinstance(metric, dict):
        scores = [float(v) for v in (metric.get('scores') or []) if v is not None]
        clusters = list(metric.get('clusters')) if metric.get('clusters') is not None else None
        point = metric.get('value')
        if point is None and scores:
            point = sum(scores) / len(scores)
        return scores, clusters, float(point) if point is not None else None
    if isinstance(metric, (int, float)):
        return [], None, float(metric)
    raise ExperimentError(f'消融 runner 返回了无法识别的指标: {type(metric)!r}')


def run_ablation(
    name: str,
    baseline_config: Mapping[str, Any],
    variant_config: Mapping[str, Any],
    runner: Callable[[dict[str, Any], FrozenDataset | Sequence[dict[str, Any]]], Any],
    dataset: FrozenDataset | Sequence[dict[str, Any]],
    *,
    store: OpsEvalStore | None = None,
    iterations: int = 500,
    seed: int = 0,
) -> AblationResult:
    """Run both configs on the same frozen data and estimate a paired delta.

    ``runner`` is injected (no model client is created here).  If more than one
    variable differs, the delta is still computed but marked non-attributable.
    """
    changed = diff_configs(baseline_config, variant_config)
    if not changed:
        raise ExperimentError('基线与变体配置相同，无法做消融')
    dataset_hash = dataset.dataset_hash if isinstance(dataset, FrozenDataset) else content_hash(list(dataset))
    base_payload = runner(dict(baseline_config), dataset)
    variant_payload = runner(dict(variant_config), dataset)
    base_scores, clusters, base_point = _metric_payload(base_payload)
    var_scores, _, var_point = _metric_payload(variant_payload)
    delta = (var_point - base_point) if (base_point is not None and var_point is not None) else None
    attributable = len(changed) == 1
    ci: dict[str, Any] = {'ci': [None, None], 'estimate': delta, 'method': 'paired_bootstrap',
                          'n': 0}
    if base_scores and var_scores and len(base_scores) == len(var_scores):
        paired = bootstrap.bootstrap_difference(
            var_scores, base_scores, clusters=clusters, iterations=iterations,
            confidence=0.95, seed=seed)
        ci = {'ci': paired['ci'], 'estimate': paired['estimate'],
              'method': paired['method'], 'n': paired['n'], 'seed': seed}
    note = (DESIGN_PARAMETER_NOTE if attributable else MULTI_CHANGE_NOTE)
    if not (base_scores and var_scores and len(base_scores) == len(var_scores)):
        note += ' 缺少逐样本配对分数，差异置信区间不可用。'
    result = AblationResult(
        name=name, baseline_hash=content_hash(dict(baseline_config)),
        variant_hash=content_hash(dict(variant_config)), dataset_hash=dataset_hash,
        changed_variables=tuple(changed), attributable=attributable,
        baseline_metric=base_point, variant_metric=var_point, delta=delta,
        ci=ci, note=note)
    run_id = experiment_run_id('ablation', name, dataset_hash,
                               {'base': result.baseline_hash, 'variant': result.variant_hash})
    record_run(store, run_id, result.as_dict(), {'delta': delta, 'attributable': int(attributable)})
    return result


def ablation_grid(
    base_config: Mapping[str, Any],
    variables: Mapping[str, Sequence[Any]],
    runner: Callable[[dict[str, Any], FrozenDataset | Sequence[dict[str, Any]]], Any],
    dataset: FrozenDataset | Sequence[dict[str, Any]],
    *, store: OpsEvalStore | None = None,
) -> list[AblationResult]:
    """One-variable-at-a-time grid; every variant differs from base once only."""
    results: list[AblationResult] = []
    for variable, values in variables.items():
        for value in values:
            variant = dict(base_config)
            variant[variable] = value
            results.append(run_ablation(f'{variable}={content_hash(value)[:8]}',
                                        base_config, variant, runner, dataset, store=store))
    return results


def version_comparison(
    version_a: str,
    version_b: str,
    config_a: Mapping[str, Any],
    config_b: Mapping[str, Any],
    score_a: float,
    score_b: float,
    *,
    dataset_hash: str = '',
) -> dict[str, Any]:
    """Report a version delta without claiming a single-module cause."""
    changed = diff_configs(config_a, config_b)
    return {
        'schema': SCHEMA, 'version_a': version_a, 'version_b': version_b,
        'dataset_hash': dataset_hash,
        'changed_variables': sorted(changed),
        'delta': score_b - score_a,
        'attributable_to_single_module': len(changed) == 1,
        'label': 'single_variable_effect' if len(changed) == 1 else 'version_level_combined_effect',
        'note': DESIGN_PARAMETER_NOTE if len(changed) == 1 else MULTI_CHANGE_NOTE,
        'recorded_at': utc_now(),
    }
