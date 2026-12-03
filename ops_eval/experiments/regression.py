# -*- coding: utf-8 -*-
"""Version-to-version quality regression on frozen sets (spec §14).

Every comparison is paired by case/event and carries a bootstrap confidence
interval.  Comparing two versions on different frozen sets is refused — a
regression claim requires identical inputs and hashes.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from ops_eval.store import OpsEvalStore, content_hash

from .common import DESIGN_PARAMETER_NOTE, ExperimentError, experiment_run_id, record_run
from ops_eval.statistics import bootstrap

SCHEMA = 'opseval-regression-v0.1'


class FrozenSetMismatch(ExperimentError):
    """Versions were measured on different data; delta would be meaningless."""


class RegressionTracker:
    def __init__(self, store: OpsEvalStore) -> None:
        self.store = store

    def record(
        self,
        version: str,
        dataset_hash: str,
        scores: Mapping[str, float | None],
        *,
        clusters: Mapping[str, str] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> str:
        """Append one version's per-case scores; existing rows stay untouched."""
        if not version or not dataset_hash:
            raise ExperimentError('version 与 dataset_hash 不能为空')
        payload = {str(k): (float(v) if v is not None else None) for k, v in scores.items()}
        if not payload:
            raise ExperimentError('版本分数不能为空')
        version_hash = content_hash({'version': version, 'dataset': dataset_hash,
                                     'scores': payload, 'meta': dict(metadata or {})})
        run_id = experiment_run_id('regression', version, dataset_hash,
                                   {'version_hash': version_hash})
        body = {'schema': SCHEMA, 'kind': 'version_scores', 'version': version,
                'dataset_hash': dataset_hash, 'version_hash': version_hash,
                'scores': payload, 'clusters': dict(clusters or {}),
                'metadata': dict(metadata or {}), 'n_cases': len(payload)}
        record_run(self.store, run_id, body, {'mean_score': _mean(payload.values())})
        return version_hash

    def versions(self, dataset_hash: str | None = None) -> list[dict[str, Any]]:
        import json
        out = []
        for row in self.store.rows('experiment_runs'):
            try:
                body = json.loads(row['body'])
            except (ValueError, TypeError):
                continue
            if body.get('schema') != SCHEMA or body.get('kind') != 'version_scores':
                continue
            if dataset_hash and body.get('dataset_hash') != dataset_hash:
                continue
            out.append(body)
        return out

    def _version(self, version: str, dataset_hash: str | None) -> dict[str, Any]:
        rows = self.versions(dataset_hash)
        matches = [row for row in rows if row.get('version') == version]
        if not matches:
            raise ExperimentError(f'找不到版本记录: {version}')
        return matches[-1]

    def compare(
        self,
        version_a: str,
        version_b: str,
        *,
        dataset_hash: str | None = None,
        iterations: int = 500,
        seed: int = 0,
    ) -> dict[str, Any]:
        """Paired regression report with an explicit, preserved CI."""
        a = self._version(version_a, dataset_hash)
        b = self._version(version_b, dataset_hash)
        if a['dataset_hash'] != b['dataset_hash']:
            raise FrozenSetMismatch('两个版本使用不同冻结集，不能比较版本质量变化')
        ids = sorted(set(a['scores']) & set(b['scores']))
        if not ids:
            raise FrozenSetMismatch('两个版本没有共同的冻结样本，无法配对')
        values_a = [a['scores'][key] for key in ids]
        values_b = [b['scores'][key] for key in ids]
        pairs_a = [v if v is not None else 0.0 for v in values_a]
        pairs_b = [v if v is not None else 0.0 for v in values_b]
        clusters = [a.get('clusters', {}).get(key, key) for key in ids]
        ci = bootstrap.bootstrap_difference(pairs_b, pairs_a, clusters=clusters,
                                            iterations=iterations, confidence=0.95, seed=seed)
        mean_a, mean_b = _mean(pairs_a), _mean(pairs_b)
        delta = ci['estimate']
        lower, upper = ci['ci']
        significant_drop = lower is not None and upper is not None and upper < 0
        significant_gain = lower is not None and upper is not None and lower > 0
        return {
            'schema': SCHEMA, 'version_a': version_a, 'version_b': version_b,
            'dataset_hash': a['dataset_hash'],
            'version_hashes': {'a': a['version_hash'], 'b': b['version_hash']},
            'mean_a': mean_a, 'mean_b': mean_b, 'delta': delta,
            'ci': ci,  # full CI object: method, n, n_clusters, iterations, seed
            'ci_low': lower, 'ci_high': upper,
            'significant_drop': significant_drop, 'significant_gain': significant_gain,
            'n_paired': len(ids),
            'n_total_a': a['n_cases'], 'n_total_b': b['n_cases'],
            'coverage': len(ids) / max(a['n_cases'], b['n_cases']),
            'label': ('regression' if significant_drop else
                      'improvement' if significant_gain else 'not_significant'),
            'note': DESIGN_PARAMETER_NOTE + ' 置信区间保留原始方法、样本数与聚类信息。',
        }

    def quality_gain(self, version_a: str, version_b: str, **kwargs: Any) -> dict[str, Any]:
        """§14 version quality gain — includes the CI and cannot be a bare delta."""
        report = self.compare(version_a, version_b, **kwargs)
        return {'version_quality_gain': report['delta'], 'ci': report['ci'],
                'significant_gain': report['significant_gain'],
                'dataset_hash': report['dataset_hash'], 'proxy_only': True}


def _mean(values: Any) -> float | None:
    items = [float(v) for v in values if v is not None]
    return (sum(items) / len(items)) if items else None
