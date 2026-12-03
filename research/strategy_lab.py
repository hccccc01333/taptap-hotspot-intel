"""V4.08 最小策略实验：候选策略与基线在冻结基准上的对照与预注册判定。

它只做三件事：

1. **稳定划分**：按 ``salt + case_id`` 哈希把冻结样本分成 dev / holdout，划分可复现；
2. **对照运行**：在 dev 上比较候选与基线，在 holdout 上复测，全部用同一套参数；
3. **预注册判定**：规则在运行前写死（平均覆盖率提升阈值、事实数不得下降、
   失败数不得增加），只有全部满足才给 ``promote_candidate``。

关键边界：判定结果只表示「学习层认为候选值得继续验证」，**不修改生产默认、
不发布、不宣称业务收益**。达不到阈值就是 ``reject``，差异不明确就是
``inconclusive``；不存在「跑一次就算提升」。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Sequence

from acquisition.model import Budget

from .benchmark import BenchmarkCase, BenchmarkManifest, run_manifest

STRATEGY_SCHEMA = 'research-strategy-lab-v0.1'

#: 预注册判定规则（运行前固定，不允许按结果改）。
DEFAULT_RULES: dict[str, float] = {
    'min_mean_gain': 0.03,
    'min_facts_delta': 0.0,
    'max_failure_increase': 0.0,
}


@dataclass(frozen=True)
class StrategyConfig:
    """一个可复现的策略配置；默认只切换裁剪与召回扩展。"""

    name: str
    trim: bool = True
    expand: bool = True
    note: str = ''

    def as_dict(self) -> dict[str, Any]:
        return {'name': self.name, 'trim': self.trim, 'expand': self.expand,
                'note': self.note}


@dataclass(frozen=True)
class Split:
    """dev / holdout 划分；同一 salt 得到同一划分。"""

    salt: str
    dev: tuple[BenchmarkCase, ...]
    holdout: tuple[BenchmarkCase, ...]

    def as_dict(self) -> dict[str, Any]:
        return {'salt': self.salt,
                'dev': [case.case_id for case in self.dev],
                'holdout': [case.case_id for case in self.holdout]}


def split_cases(cases: Sequence[BenchmarkCase], *,
                holdout_ratio: float = 0.34, salt: str = 'v1') -> Split:
    """按稳定哈希划分 dev / holdout；holdout 至少 1 个、dev 至少 1 个。"""
    if len(cases) < 2:
        raise ValueError('划分至少需要 2 个样本')
    ordered = sorted(cases, key=lambda case: hashlib.sha256(
        f'{salt}:{case.case_id}'.encode('utf-8')).hexdigest())
    holdout_count = max(1, min(len(cases) - 1, round(len(cases) * holdout_ratio)))
    holdout = tuple(ordered[:holdout_count])
    dev = tuple(ordered[holdout_count:])
    return Split(salt=salt, dev=dev, holdout=holdout)


def _report_for(manifest: BenchmarkManifest, cases: Sequence[BenchmarkCase],
                config: StrategyConfig, event_types: Sequence[str],
                budgets: Budget | None) -> dict[str, Any]:
    subset = BenchmarkManifest(created_at=manifest.created_at,
                               source_dir=manifest.source_dir,
                               event_types=manifest.event_types,
                               cases=tuple(cases), skipped=())
    report = run_manifest(subset, trim=config.trim, expand=config.expand,
                          event_types=event_types, budgets=budgets)
    report['strategy'] = config.as_dict()
    return report


def _metrics(report: dict[str, Any]) -> dict[str, float]:
    summary = report['summary']
    return {
        'mean_coverage_ratio': float(summary['mean_coverage_ratio']),
        'full_coverage_runs': float(summary['full_coverage_runs']),
        'facts_verified': float(summary['facts_verified']),
        'facts_total': float(summary['facts_total']),
        'failures': float(summary['failures']),
        'runs': float(summary['runs']),
    }


def compare(baseline: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    """比较两个策略报告的指标差；不判断优劣，只给数字。"""
    base = _metrics(baseline)
    cand = _metrics(candidate)
    deltas = {key: round(cand[key] - base[key], 4) for key in base}
    return {'baseline': baseline.get('strategy', {}).get('name', 'baseline'),
            'candidate': candidate.get('strategy', {}).get('name', 'candidate'),
            'baseline_metrics': base, 'candidate_metrics': cand,
            'deltas': deltas}


def judge(deltas: dict[str, float],
          rules: dict[str, float] | None = None) -> dict[str, Any]:
    """按预注册规则判定；只输出学习层结论，不改生产。"""
    rules = dict(DEFAULT_RULES if rules is None else rules)
    checks = {
        'mean_gain': deltas.get('mean_coverage_ratio', 0.0) >= rules['min_mean_gain'],
        'facts_not_dropped': deltas.get('facts_verified', 0.0) >= rules['min_facts_delta'],
        'no_extra_failures': deltas.get('failures', 0.0) <= rules['max_failure_increase'],
    }
    if all(checks.values()):
        status = 'promote_candidate'
    elif deltas.get('mean_coverage_ratio', 0.0) <= 0:
        status = 'reject'
    else:
        status = 'inconclusive'
    return {'status': status, 'checks': checks, 'rules': rules,
            'note': '仅学习层判定：不改生产默认、不发布、不宣称业务收益'}


def run_experiment(manifest: BenchmarkManifest, *,
                   baseline: StrategyConfig,
                   candidate: StrategyConfig,
                   event_types: Sequence[str] = ('event', 'patch', 'collab', 'controversy'),
                   holdout_ratio: float = 0.34, salt: str = 'v1',
                   budgets: Budget | None = None,
                   rules: dict[str, float] | None = None) -> dict[str, Any]:
    """在 dev 上比较、在 holdout 上复测，并给出预注册判定。"""
    split = split_cases(manifest.cases, holdout_ratio=holdout_ratio, salt=salt)
    dev_baseline = _report_for(manifest, split.dev, baseline, event_types, budgets)
    dev_candidate = _report_for(manifest, split.dev, candidate, event_types, budgets)
    holdout_baseline = _report_for(manifest, split.holdout, baseline, event_types, budgets)
    holdout_candidate = _report_for(manifest, split.holdout, candidate, event_types, budgets)
    dev_compare = compare(dev_baseline, dev_candidate)
    holdout_compare = compare(holdout_baseline, holdout_candidate)
    # 判定同时看 dev 与 holdout：两边都达标才算 promote。
    dev_judge = judge(dev_compare['deltas'], rules)
    holdout_judge = judge(holdout_compare['deltas'], rules)
    if dev_judge['status'] == 'promote_candidate' and holdout_judge['status'] == 'promote_candidate':
        status = 'promote_candidate'
    elif dev_judge['status'] == 'reject' or holdout_judge['status'] == 'reject':
        status = 'reject'
    else:
        status = 'inconclusive'
    return {
        'schema': STRATEGY_SCHEMA,
        'manifest_digest': manifest.digest,
        'split': split.as_dict(),
        'baseline': baseline.as_dict(),
        'candidate': candidate.as_dict(),
        'dev': {'compare': dev_compare, 'judge': dev_judge,
                'baseline_report': dev_baseline['summary'],
                'candidate_report': dev_candidate['summary']},
        'holdout': {'compare': holdout_compare, 'judge': holdout_judge,
                    'baseline_report': holdout_baseline['summary'],
                    'candidate_report': holdout_candidate['summary']},
        'status': status,
        'rules': dict(DEFAULT_RULES if rules is None else rules),
        'note': '预注册策略对照：划分固定、规则固定；结论只到学习层，'
                '不改生产默认、不发布、不宣称业务收益',
    }


def stratified_report(manifest: BenchmarkManifest, *,
                      baseline: StrategyConfig, candidate: StrategyConfig,
                      event_types: Sequence[str] = ('event', 'patch', 'collab', 'controversy'),
                      budgets: Budget | None = None) -> dict[str, Any]:
    """按事件类型分别对照，回答「扩展在哪类事件上有效」。

    全量平均会掩盖差异：某类型可能明显受益，另一类型可能完全无变化。
    这里每个类型单独跑基线/候选，并给出各自的预注册判定。
    """
    rows: list[dict[str, Any]] = []
    for event_type in event_types:
        base = _report_for(manifest, manifest.cases, baseline, (event_type,), budgets)
        cand = _report_for(manifest, manifest.cases, candidate, (event_type,), budgets)
        comparison = compare(base, cand)
        rows.append({'event_type': event_type,
                     'baseline': base['summary'], 'candidate': cand['summary'],
                     'compare': comparison,
                     'judge': judge(comparison['deltas'])})
    return {'schema': STRATEGY_SCHEMA, 'manifest_digest': manifest.digest,
            'baseline': baseline.as_dict(), 'candidate': candidate.as_dict(),
            'rows': rows,
            'note': '分层对照：每类事件单独比较；结论仍只到学习层'}


def robustness_report(manifest: BenchmarkManifest, *,
                      baseline: StrategyConfig, candidate: StrategyConfig,
                      salts: Sequence[str] = ('v1', 'v2', 'v3'),
                      holdout_ratios: Sequence[float] = (0.2, 0.34, 0.5),
                      event_types: Sequence[str] = ('event', 'patch', 'collab', 'controversy'),
                      budgets: Budget | None = None,
                      rules: dict[str, float] | None = None) -> dict[str, Any]:
    """换多个划分重复实验，检查 holdout 收益是否稳定。

    单次划分的 holdout 可能只是运气；这里报告 holdout 增益的分布
    （均值/最小/最大/为正的比例），避免「一次达标就当结论」。
    """
    runs: list[dict[str, Any]] = []
    for salt in salts:
        for ratio in holdout_ratios:
            experiment = run_experiment(
                manifest, baseline=baseline, candidate=candidate,
                event_types=event_types, holdout_ratio=ratio, salt=salt,
                budgets=budgets, rules=rules)
            runs.append({
                'salt': salt, 'holdout_ratio': ratio,
                'dev_delta': experiment['dev']['compare']['deltas']['mean_coverage_ratio'],
                'holdout_delta': experiment['holdout']['compare']['deltas']['mean_coverage_ratio'],
                'holdout_facts_delta': experiment['holdout']['compare']['deltas']['facts_verified'],
                'status': experiment['status'],
            })
    deltas = [row['holdout_delta'] for row in runs]
    positive = sum(1 for value in deltas if value > 0)
    return {'schema': STRATEGY_SCHEMA, 'manifest_digest': manifest.digest,
            'baseline': baseline.as_dict(), 'candidate': candidate.as_dict(),
            'runs': runs,
            'summary': {'runs': len(runs),
                        'holdout_delta_mean': round(sum(deltas) / len(deltas), 4) if deltas else 0.0,
                        'holdout_delta_min': min(deltas) if deltas else 0.0,
                        'holdout_delta_max': max(deltas) if deltas else 0.0,
                        'holdout_positive': positive,
                        'promoted': sum(1 for row in runs
                                        if row['status'] == 'promote_candidate')},
            'note': '多划分稳健性：单次 holdout 达标不算结论；'
                    '分布为正才能说明收益可能稳定'}


__all__ = ['DEFAULT_RULES', 'STRATEGY_SCHEMA', 'Split', 'StrategyConfig',
           'compare', 'judge', 'robustness_report', 'run_experiment',
           'split_cases', 'stratified_report']
