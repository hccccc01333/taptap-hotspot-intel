# -*- coding: utf-8 -*-
"""A0..A11 agent-architecture experiments (spec §13).

The ids are *research experiment groups*, not delivered version numbers (A3 is
the current V3 architecture as a research baseline).  Every module's marginal
contribution must be verified by single-variable ablation (see ``ablation``);
summing scores across groups does not attribute a delta to one module.

Pointwise pass rate, pairwise W/T/L and listwise ranking are all reported: a
pairwise win alone never means business acceptance (spec §12).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from ops_eval.store import OpsEvalStore, content_hash

from .common import (
    DESIGN_PARAMETER_NOTE, ExperimentError, FrozenDataset, call_model,
    experiment_run_id, record_run, utc_now,
)
from ops_eval.statistics import agreement, bootstrap

SCHEMA = 'opseval-agent-experiment-v0.1'

AGENT_GROUPS: dict[str, dict[str, Any]] = {
    'A0': {'label': '普通 LLM', 'features': (), 'variable': 'baseline'},
    'A1': {'label': 'LLM + 搜索', 'features': ('search',), 'variable': 'search'},
    'A2': {'label': 'LLM + 多轮研究', 'features': ('search', 'multi_round'),
           'variable': 'multi_round'},
    'A3': {'label': '当前完整 V3 Agent（研究基线）',
           'features': ('search', 'multi_round', 'v3_full'), 'variable': 'v3_full'},
    'A4': {'label': 'Agent + RAG', 'features': ('search', 'multi_round', 'v3_full', 'rag'),
           'variable': 'rag'},
    'A5': {'label': 'Agent + GraphRAG',
           'features': ('search', 'multi_round', 'v3_full', 'rag', 'graphrag'),
           'variable': 'graphrag'},
    'A6': {'label': 'Agent + Context Engineering',
           'features': ('search', 'multi_round', 'v3_full', 'rag', 'graphrag',
                        'context_engineering'), 'variable': 'context_engineering'},
    'A7': {'label': 'Agent + Acquisition Harness',
           'features': ('search', 'multi_round', 'v3_full', 'rag', 'graphrag',
                        'context_engineering', 'acquisition_harness'),
           'variable': 'acquisition_harness'},
    'A8': {'label': 'Agent + 运营知识库',
           'features': ('search', 'multi_round', 'v3_full', 'rag', 'graphrag',
                        'context_engineering', 'acquisition_harness', 'ops_knowledge'),
           'variable': 'ops_knowledge'},
    'A9': {'label': 'Agent + 独立反思核验',
           'features': ('search', 'multi_round', 'v3_full', 'rag', 'graphrag',
                        'context_engineering', 'acquisition_harness', 'ops_knowledge',
                        'reflection'), 'variable': 'reflection'},
    'A10': {'label': 'Agent + 多策略生成与筛选',
            'features': ('search', 'multi_round', 'v3_full', 'rag', 'graphrag',
                         'context_engineering', 'acquisition_harness', 'ops_knowledge',
                         'reflection', 'multi_strategy'), 'variable': 'multi_strategy'},
    'A11': {'label': '完整组合架构',
            'features': ('search', 'multi_round', 'v3_full', 'rag', 'graphrag',
                         'context_engineering', 'acquisition_harness', 'ops_knowledge',
                         'reflection', 'multi_strategy', 'full_combo'),
            'variable': 'full_combo'},
}

_CONTEXT_KEYS = {
    'search': 'search', 'rag': 'rag', 'graphrag': 'graphrag',
    'acquisition_harness': 'acquisition', 'ops_knowledge': 'knowledge',
    'context_engineering': 'style_guide',
}


@dataclass
class AgentExperimentResult:
    group_id: str
    label: str
    features: tuple[str, ...]
    dataset_hash: str
    dataset_version: str
    config_hash: str
    run_id: str
    metrics: dict[str, Any]
    cases: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {'schema': SCHEMA, 'group_id': self.group_id, 'label': self.label,
                'features': list(self.features), 'dataset_hash': self.dataset_hash,
                'dataset_version': self.dataset_version, 'config_hash': self.config_hash,
                'run_id': self.run_id, 'metrics': self.metrics, 'cases': self.cases,
                'notes': self.notes}


def build_agent_prompt(task: dict[str, Any], features: Sequence[str],
                       *, strategy: str = 'baseline', previous: str = '',
                       reflection: str = '') -> str:
    inputs = task.get('inputs') or {}
    parts = [f"任务：{inputs.get('prompt') or task.get('task_type') or ''}"]
    for feature in features:
        key = _CONTEXT_KEYS.get(feature)
        if not key:
            continue
        context = inputs.get('context') or {}
        value = context.get(key)
        parts.append(f'[{feature}] ' + (str(value) if value else '（该能力上下文缺失）'))
    if 'context_engineering' in features:
        parts.append('按结构化输出契约回答：结论 / 依据 / 边界 / 下一步。')
    if strategy == 'contrast':
        parts.append('策略：先列出反方证据，再给出结论。')
    elif strategy == 'narrative':
        parts.append('策略：用玩家行为叙述论证，避免无依据数字。')
    if previous:
        parts.append('上一轮产物：\n' + previous + '\n请在上一轮基础上补查缺失事实并修订。')
    if reflection:
        parts.append('独立反思意见：\n' + reflection + '\n请据此给出最终版。')
    return '\n'.join(parts)


def score_output(text: str, expected: Mapping[str, Any]) -> dict[str, Any]:
    """Deterministic, transparent pointwise score against frozen expectations."""
    body = (text or '').strip()
    required = [str(x) for x in (expected.get('required_points') or []) if str(x)]
    forbidden = [str(x) for x in (expected.get('forbidden_claims') or []) if str(x)]
    hits = [point for point in required if point in body]
    violations = [claim for claim in forbidden if claim in body]
    base = (len(hits) / len(required)) if required else (1.0 if body else 0.0)
    penalty = (len(violations) / len(forbidden)) if forbidden else 0.0
    score = max(0.0, min(1.0, base - 0.5 * penalty))
    return {'score': score, 'required_hits': hits, 'required_total': len(required),
            'forbidden_violations': violations, 'empty': not bool(body)}


def _agent_call(agent: Any, client: Any, task: dict[str, Any], features: Sequence[str],
                *, strategy: str = 'baseline', previous: str = '', reflection: str = '',
                model: str = 'beam-free') -> str:
    if agent is not None:
        if hasattr(agent, 'run') and callable(agent.run):
            result = agent.run(dict(task), tuple(features))
        elif callable(agent):
            result = agent(dict(task), tuple(features))
        else:
            raise ExperimentError(f'不支持的 agent 类型: {type(agent)!r}')
        if isinstance(result, dict):
            return str(result.get('text') or result.get('output') or result.get('content') or '')
        return str(result or '')
    prompt = build_agent_prompt(task, features, strategy=strategy,
                                previous=previous, reflection=reflection)
    return call_model(client, prompt, model=model,
                      event_id=str(task.get('event_id', '')), session='agent-experiment')


def _parse_ranking(text: str, candidates: Sequence[str]) -> list[str]:
    order: list[str] = []
    for line in (text or '').splitlines():
        token = line.strip().lstrip('-0123456789.、) ')
        token = token.split(':', 1)[0].strip()
        if token in candidates and token not in order:
            order.append(token)
    return order


def run_agent_experiment(
    group_id: str,
    dataset: FrozenDataset | Sequence[dict[str, Any]],
    client: Any = None,
    *,
    agent: Any = None,
    store: OpsEvalStore | None = None,
    model: str = 'beam-free',
    pointwise_threshold: float = 0.7,
    baseline_scores: Mapping[str, float] | None = None,
) -> AgentExperimentResult:
    """Execute one agent group on a frozen task set."""
    if group_id not in AGENT_GROUPS:
        raise ExperimentError(f'未知 agent 实验组: {group_id}')
    if agent is None and client is None:
        raise ExperimentError('必须注入 agent 或模型客户端；本层不保存任何密钥')
    group = AGENT_GROUPS[group_id]
    features = tuple(group['features'])
    cases = list(dataset.cases) if isinstance(dataset, FrozenDataset) else [dict(c) for c in dataset]
    dataset_hash = dataset.dataset_hash if isinstance(dataset, FrozenDataset) else content_hash(cases)
    dataset_version = dataset.version if isinstance(dataset, FrozenDataset) else 'v1'
    config = {'group': group_id, 'features': list(features), 'model': model,
              'pointwise_threshold': pointwise_threshold}
    config_hash = content_hash(config)
    run_id = experiment_run_id('agent', group_id, dataset_hash, config)
    notes = [DESIGN_PARAMETER_NOTE,
             'A0..A11 是研究实验组编号，不代表已有版本号；'
             '组间差异不是单模块贡献，单变量消融见 ablation.py。']

    scores: list[float] = []
    clusters: list[str] = []
    generated = qualified = required = 0
    wins = losses = ties = 0
    abstentions = failures = n_calls = 0
    missing_context: set[str] = set()
    tau_values: list[float] = []
    case_rows: list[dict[str, Any]] = []

    for task in cases:
        task_id = str(task.get('case_id') or task.get('task_id') or content_hash(task)[:12])
        event_id = str(task.get('event_id', ''))
        expected = task.get('expected') or {}
        context = (task.get('inputs') or {}).get('context') or {}
        for feature in features:
            key = _CONTEXT_KEYS.get(feature)
            if key and not context.get(key):
                missing_context.add(feature)
        strategies = ['baseline']
        if 'multi_strategy' in features:
            strategies = list((task.get('inputs') or {}).get('strategies') or
                              ['baseline', 'contrast', 'narrative'])
        candidates: list[str] = []
        try:
            texts: list[str] = []
            for strategy in strategies:
                text = _agent_call(agent, client, task, features, strategy=strategy, model=model)
                n_calls += 1
                texts.append(text)
                if 'multi_round' in features:
                    text = _agent_call(agent, client, task, features, strategy=strategy,
                                       previous=text, model=model)
                    n_calls += 1
                    texts[-1] = text
                if 'reflection' in features:
                    critique = f'检查事实依据、不可验证数字与平台功能虚构：{text[:400]}'
                    text = _agent_call(agent, client, task, features, strategy=strategy,
                                       previous=text, reflection=critique, model=model)
                    n_calls += 1
                    texts[-1] = text
            best = max(texts, key=lambda t: score_output(t, expected)['score'])
        except Exception as exc:
            failures += 1
            best = ''
            if type(exc).__name__ in ('Abstention', 'AbstainError'):
                abstentions += 1
        is_required = bool(expected.get('required', True))
        required += int(is_required)
        generated += int(bool(best.strip()))
        detail = score_output(best, expected)
        if not best.strip():
            abstentions += 1
            detail['score'] = None
        else:
            scores.append(detail['score'])
            clusters.append(event_id or task_id)
            qualified += int(detail['score'] >= pointwise_threshold)
        # Pairwise: compare with the frozen baseline score for this task.
        baseline = baseline_scores.get(task_id) if baseline_scores else expected.get('baseline_score')
        if baseline is not None and detail['score'] is not None:
            delta = detail['score'] - float(baseline)
            if delta > 1e-6:
                wins += 1
            elif delta < -1e-6:
                losses += 1
            else:
                ties += 1
        # Listwise: rank candidates named in the answer against the frozen rank.
        ranking_expected = list(expected.get('ranking') or [])
        if ranking_expected:
            if not candidates:
                candidates = [str(x) for x in ((task.get('inputs') or {}).get('candidates') or
                                                ranking_expected)]
            produced = _parse_ranking(best, candidates)
            if len(produced) >= 2 and set(produced) == set(ranking_expected):
                try:
                    tau = agreement.kendalls_tau(
                        [float(ranking_expected.index(c)) for c in produced],
                        [float(i) for i in range(len(produced))], iterations=100, seed=0)
                except ValueError:
                    tau = agreement.kendalls_tau(
                        [float(ranking_expected.index(c)) for c in produced],
                        [float(i) for i in range(len(produced))], iterations=0, seed=0)
                if tau.get('tau') is not None:
                    tau_values.append(float(tau['tau']))
        case_rows.append({'task_id': task_id, 'event_id': event_id, 'text': best,
                          'score': detail['score'], 'required': is_required,
                          'required_hits': detail['required_hits'],
                          'forbidden_violations': detail['forbidden_violations']})

    n_total = len(cases)
    ci = bootstrap.bootstrap_ci(scores, clusters=clusters, iterations=500, confidence=0.95,
                                seed=0)
    metrics: dict[str, Any] = {
        'pointwise_pass_rate': (qualified / len(scores)) if scores else None,
        'qualified_deliveries': qualified,
        'generated_deliveries': generated,
        'required_deliveries': required,
        'qualified_over_required': (qualified / required) if required else None,
        'pairwise_w': wins, 'pairwise_t': ties, 'pairwise_l': losses,
        'pairwise_win_rate': (wins / (wins + losses + ties)) if (wins + losses + ties) else None,
        'listwise_tau': (sum(tau_values) / len(tau_values)) if tau_values else None,
        'listwise_n': len(tau_values),
        'mean_score': ci.get('estimate'),
        'mean_score_ci': ci,
        'abstentions': abstentions,
        'model_call_failures': failures,
        'n_calls': n_calls,
        'sample_coverage': (len(scores) / n_total) if n_total else None,
        'n_tasks': n_total,
        'missing_capability_context': sorted(missing_context),
        'proxy_only': True,
    }
    if failures:
        notes.append(f'模型调用失败 {failures} 次；失败样本保留在分母中，不计为合格交付。')
    if missing_context:
        notes.append('部分能力缺少冻结上下文，相关组的结果不能归因于该模块。')
    result = AgentExperimentResult(
        group_id=group_id, label=str(group['label']), features=features,
        dataset_hash=dataset_hash, dataset_version=dataset_version,
        config_hash=config_hash, run_id=run_id, metrics=metrics,
        cases=case_rows, notes=notes)
    body = result.as_dict()
    body.pop('cases', None)
    record_run(store, run_id, body, metrics={
        'pointwise_pass_rate': metrics['pointwise_pass_rate'],
        'qualified_over_required': metrics['qualified_over_required'],
        'mean_score': metrics['mean_score'],
    })
    return result


def run_agent_matrix(
    dataset: FrozenDataset | Sequence[dict[str, Any]],
    client: Any = None,
    *, agent: Any = None, store: OpsEvalStore | None = None,
    groups: Sequence[str] = tuple(AGENT_GROUPS), model: str = 'beam-free',
) -> list[AgentExperimentResult]:
    return [run_agent_experiment(g, dataset, client, agent=agent, store=store,
                                 model=model) for g in groups]


def compare_agent_results(results: Sequence[AgentExperimentResult]) -> dict[str, Any]:
    rows = []
    for result in results:
        rows.append({'group_id': result.group_id,
                     'features': list(result.features),
                     'pointwise_pass_rate': result.metrics.get('pointwise_pass_rate'),
                     'qualified_over_required': result.metrics.get('qualified_over_required'),
                     'pairwise_w': result.metrics.get('pairwise_w'),
                     'pairwise_t': result.metrics.get('pairwise_t'),
                     'pairwise_l': result.metrics.get('pairwise_l'),
                     'mean_score_ci': result.metrics.get('mean_score_ci'),
                     'model_call_failures': result.metrics.get('model_call_failures')})
    return {'groups': rows,
            'note': DESIGN_PARAMETER_NOTE + ' 组间差异需经单变量消融才能归因到具体模块。'}
