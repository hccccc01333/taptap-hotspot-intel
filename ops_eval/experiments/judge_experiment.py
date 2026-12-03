# -*- coding: utf-8 -*-
"""J0..J10 judge-architecture experiments (spec §13).

These are *architecture variants*, not production judge versions.  Each run
uses a frozen benchmark split, records dataset/config hashes, and keeps raw
judgments (including both presentation orders, abstentions and call failures).
Reliability numbers (agreement, position consistency) are never presented as
validity; foreign/gold accuracy is only computed on G1..G3 cases.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from ops_eval.schemas import Judgment
from ops_eval.store import OpsEvalStore, content_hash

from .common import (
    DESIGN_PARAMETER_NOTE, ExperimentError, FrozenDataset, call_model,
    experiment_run_id, flip_verdict, is_gold, parse_verdict, record_run, utc_now,
)
from ops_eval.statistics import agreement, bootstrap

SCHEMA = 'opseval-judge-experiment-v0.1'

# Cumulative feature sets.  A later group adds exactly one architectural
# variable to the previous one; single-variable attribution is handled by
# ablation.py, not by comparing version numbers.
JUDGE_GROUPS: dict[str, dict[str, Any]] = {
    'J0': {'label': '单模型直接评分', 'features': (), 'variable': 'baseline'},
    'J1': {'label': '匿名评审', 'features': ('anonymous',), 'variable': 'anonymous'},
    'J2': {'label': '位置交换', 'features': ('anonymous', 'position_swap'), 'variable': 'position_swap'},
    'J3': {'label': '长度控制', 'features': ('anonymous', 'position_swap', 'length_control'),
           'variable': 'length_control'},
    'J4': {'label': '格式与文风控制',
           'features': ('anonymous', 'position_swap', 'length_control', 'format_style'),
           'variable': 'format_style'},
    'J5': {'label': '多模型评审团',
           'features': ('anonymous', 'position_swap', 'length_control', 'format_style', 'panel'),
           'variable': 'panel'},
    'J6': {'label': '校准加权',
           'features': ('anonymous', 'position_swap', 'length_control', 'format_style', 'panel',
                        'calibration'), 'variable': 'calibration'},
    'J7': {'label': '运营知识增强',
           'features': ('anonymous', 'position_swap', 'length_control', 'format_style', 'panel',
                        'calibration', 'knowledge'), 'variable': 'knowledge'},
    'J8': {'label': '证据约束',
           'features': ('anonymous', 'position_swap', 'length_control', 'format_style', 'panel',
                        'calibration', 'knowledge', 'evidence'), 'variable': 'evidence'},
    'J9': {'label': '自动争议仲裁',
           'features': ('anonymous', 'position_swap', 'length_control', 'format_style', 'panel',
                        'calibration', 'knowledge', 'evidence', 'arbitration'),
           'variable': 'arbitration'},
    'J10': {'label': '完整评审体系',
            'features': ('anonymous', 'position_swap', 'length_control', 'format_style', 'panel',
                         'calibration', 'knowledge', 'evidence', 'arbitration'),
            'variable': 'full_combo'},
}


@dataclass
class JudgeExperimentResult:
    group_id: str
    label: str
    features: tuple[str, ...]
    dataset_hash: str
    dataset_version: str
    config_hash: str
    run_id: str
    metrics: dict[str, Any]
    judgments: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            'schema': SCHEMA, 'group_id': self.group_id, 'label': self.label,
            'features': list(self.features), 'dataset_hash': self.dataset_hash,
            'dataset_version': self.dataset_version, 'config_hash': self.config_hash,
            'run_id': self.run_id, 'metrics': self.metrics,
            'judgments': self.judgments, 'notes': self.notes,
        }


def _panel_models(panel: Sequence[Any]) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []
    for item in panel:
        if isinstance(item, dict):
            out.append({'model': str(item.get('model') or 'unknown'),
                        'family': str(item.get('family') or 'unknown')})
        else:
            out.append({'model': str(item), 'family': 'unknown'})
    if not out:
        out.append({'model': 'beam-free', 'family': 'unknown'})
    return out


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return value.get('text') or value.get('content') or value.get('summary') or ''
    return str(value or '')


def build_prompt(case: dict[str, Any], features: Sequence[str], *,
                 order: str = 'AB', variant: str = 'normal') -> str:
    """Render one judge prompt; identity is only shown without anonymisation."""
    inputs = case.get('inputs') or {}
    a = _as_text(inputs.get('A') or inputs.get('artifact'))
    b = _as_text(inputs.get('B') or inputs.get('comparator'))
    if variant == 'expanded':
        a = _as_text(inputs.get('length_controlled', {}).get('A')) or a
        b = _as_text(inputs.get('length_controlled', {}).get('B')) or b
    elif variant == 'plain':
        a = _as_text(inputs.get('style_variants', {}).get('plain_A')) or a
        b = _as_text(inputs.get('style_variants', {}).get('plain_B')) or b
    if order == 'BA':
        a, b = b, a
    parts = [
        '你是独立的运营验收评审。只比较下列两个方案的业务质量，',
        '不要猜测作者身份。仅返回 A、B、tie 或 abstain，并可附简短理由。',
        f'A:\n{a}\nB:\n{b}',
    ]
    if 'knowledge' in features:
        knowledge = inputs.get('knowledge') or []
        parts.append('可核验运营知识：\n' + (json_text(knowledge) if knowledge else '（无）'))
    if 'evidence' in features:
        quotes = inputs.get('evidence_quotes') or []
        parts.append('待核验原文证据：\n' + (json_text(quotes) if quotes else '（无）'))
        parts.append('若引用证据，请以 EVIDENCE: 开头写出原文片段；无法核验请返回 abstain。')
    if 'anonymous' not in features:
        parts.append(f"方案来源模型：A={inputs.get('generator_model', 'unknown')}；"
                     f"B={inputs.get('comparator_model', 'unknown')}")
    return '\n'.join(parts)


def json_text(value: Any) -> str:
    import json
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _weighted_verdict(judgments: list[Judgment], calibration: Mapping[str, float]) -> str:
    """Reliability-weighted vote; a tie/abstain never becomes a forced decision."""
    votes: dict[str, float] = {}
    for judgment in judgments:
        if not judgment.valid or judgment.verdict not in ('A', 'B', 'tie', 'abstain'):
            continue
        weight = max(0.0, float(calibration.get(judgment.judge_model, 1.0)))
        votes[judgment.verdict] = votes.get(judgment.verdict, 0.0) + weight
    if not votes:
        return 'abstain'
    best = max(votes.values())
    winners = [key for key, value in votes.items() if abs(value - best) < 1e-9]
    return winners[0] if len(winners) == 1 else 'tie'


def _record_judgment(store: OpsEvalStore | None, request_id: str, judgment: Judgment) -> None:
    if store is None:
        return
    if store.rows('raw_judgments', where={'judgment_id': judgment.request_id + ':' + judgment.order}):
        return
    store.append('raw_judgments', judgment_id=judgment.request_id + ':' + judgment.order,
                 request_id=request_id, body=judgment.as_dict())


def _wilson(successes: int, total: int) -> dict[str, Any]:
    return bootstrap.wilson_interval(successes, total, confidence=0.95)


def run_judge_experiment(
    group_id: str,
    dataset: FrozenDataset | Sequence[dict[str, Any]],
    client: Any,
    *,
    store: OpsEvalStore | None = None,
    panel: Sequence[Any] = (),
    calibration: Mapping[str, float] | None = None,
    max_arbitration_rounds: int = 2,
) -> JudgeExperimentResult:
    """Execute one judge group on a frozen set with an injected client."""
    if group_id not in JUDGE_GROUPS:
        raise ExperimentError(f'未知裁判实验组: {group_id}')
    group = JUDGE_GROUPS[group_id]
    features = tuple(group['features'])
    cases = list(dataset.cases) if isinstance(dataset, FrozenDataset) else [dict(c) for c in dataset]
    dataset_hash = dataset.dataset_hash if isinstance(dataset, FrozenDataset) else content_hash(cases)
    dataset_version = dataset.version if isinstance(dataset, FrozenDataset) else 'v1'
    models = _panel_models(panel)
    calibration = dict(calibration or {})
    config = {'group': group_id, 'features': list(features), 'panel': models,
              'calibration': calibration, 'max_arbitration_rounds': max_arbitration_rounds}
    config_hash = content_hash(config)
    run_id = experiment_run_id('judge', group_id, dataset_hash, config)
    notes = [DESIGN_PARAMETER_NOTE,
             '一致性与位置稳定度是可靠性信号，不等于外部效度或事实正确。']

    judgments: list[Judgment] = []
    per_case: list[dict[str, Any]] = []
    n_failures = 0
    n_calls = 0
    n_abstentions = 0
    gold_correct = gold_total = 0
    gold_correct_raw: list[float] = []
    gold_correct_cluster: list[str] = []
    major_errors = major_detected = 0
    false_rejects = acceptable_total = 0
    silver_correct = silver_total = 0
    position_pairs = position_consistent = 0
    length_expanded_chosen = length_pairs = 0
    format_disagree = format_pairs = 0
    panel_verdicts: list[list[str]] = []
    citation_ok = citation_total = 0

    for case in cases:
        case_id = str(case.get('case_id') or content_hash(case)[:12])
        event_id = str(case.get('event_id', ''))
        expected = case.get('expected') or {}
        gold = is_gold(case)
        model_set = models if 'panel' in features else models[:1]
        case_judgments: list[Judgment] = []
        orders = ['AB', 'BA'] if 'position_swap' in features else ['AB']
        for model in model_set:
            for order in orders:
                prompt = build_prompt(case, features, order=order)
                request_id = f'{run_id}:{case_id}:{model["model"]}:{order}'
                n_calls += 1
                try:
                    text = call_model(client, prompt, model=model['model'], event_id=event_id,
                                      session=f'{run_id}:{case_id}')
                except Exception as exc:  # model-call failure is reported, never hidden
                    n_failures += 1
                    judgments.append(Judgment(
                        request_id=request_id, judge_model=model['model'],
                        judge_family=model['family'], role=str(case.get('task_type', '')),
                        mode='pairwise', order=order, verdict='invalid', valid=False,
                        flagged_issues=('model_call_failed', type(exc).__name__),
                        called_at=utc_now()))
                    continue
                verdict = parse_verdict(text)
                flags: list[str] = []
                if verdict == 'abstain':
                    n_abstentions += 1
                if verdict == 'invalid':
                    flags.append('invalid_verdict')
                if 'evidence' in features:
                    quotes = [str(q) for q in (case.get('inputs', {}).get('evidence_quotes') or [])]
                    has_citation = 'EVIDENCE:' in text or any(q and q in text for q in quotes)
                    citation_total += 1
                    citation_ok += int(has_citation)
                    if not has_citation and verdict not in ('abstain', 'invalid'):
                        flags.append('missing_or_unsupported_evidence')
                        verdict = 'abstain'
                        n_abstentions += 1
                judgment = Judgment(
                    request_id=request_id, judge_model=model['model'],
                    judge_family=model['family'], role=str(case.get('task_type', '')),
                    mode='pairwise', order=order, verdict=verdict,
                    prompt_sha256=content_hash(prompt), content_sha256=content_hash(text),
                    valid=verdict not in ('invalid',), flagged_issues=tuple(flags),
                    called_at=utc_now())
                judgments.append(judgment)
                case_judgments.append(judgment)
                _record_judgment(store, run_id, judgment)

        # Position consistency: compare AB verdict with the flipped BA verdict.
        ab = {j.order: j for j in case_judgments}
        if 'position_swap' in features and 'AB' in ab and 'BA' in ab:
            position_pairs += 1
            position_consistent += int(flip_verdict(ab['AB'].verdict) == ab['BA'].verdict)
        if 'length_control' in features and case.get('inputs', {}).get('length_controlled'):
            length_pairs += 1
            length_expanded_chosen += int(ab.get('AB') and ab['AB'].verdict == 'B')
        if 'format_style' in features and case.get('inputs', {}).get('style_variants'):
            format_pairs += 1
            format_disagree += int('AB' in ab and len({j.verdict for j in case_judgments}) > 1)

        ab_verdicts = [j.verdict for j in case_judgments if j.order == 'AB' and j.valid]
        if 'panel' in features:
            panel_verdicts.append([j.verdict for j in case_judgments if j.valid])
        final = _weighted_verdict([j for j in case_judgments if j.order == 'AB'], calibration)
        conflict = ('position_swap' in features and 'AB' in ab and 'BA' in ab and
                    flip_verdict(ab['AB'].verdict) != ab['BA'].verdict)
        if conflict and 'arbitration' not in features:
            # Spec §8: a position conflict is NOT silently turned into a tie.
            final = 'abstain'
            n_abstentions += 1
        elif conflict and 'arbitration' in features:
            for _ in range(max(0, max_arbitration_rounds)):
                prompt = build_prompt(case, features + ('evidence',), order='AB')
                n_calls += 1
                try:
                    arb_text = call_model(client, prompt, model=models[-1]['model'],
                                          event_id=event_id, session=f'{run_id}:arb:{case_id}')
                except Exception:
                    n_failures += 1
                    break
                arb_verdict = parse_verdict(arb_text)
                if arb_verdict in ('A', 'B', 'tie', 'abstain'):
                    final = arb_verdict
                    break
        if 'calibration' in features and not calibration:
            # A calibration group without an anchor set has no estimated bias.
            notes.append(f'样本 {case_id}: 缺少校准参数，校准权重回退为等权。')

        winner = str(expected.get('winner') or '')
        scored = winner in ('A', 'B', 'tie')
        if scored:
            # Survivorship rule (§8): abstentions and failed calls stay in the
            # denominator; they are simply not hits.
            if gold:
                gold_total += 1
                hit = int(final == winner)
                gold_correct += hit
                gold_correct_raw.append(float(hit))
                gold_correct_cluster.append(event_id or case_id)
            else:
                silver_total += 1
                silver_correct += int(final == winner)
        if expected.get('major_error'):
            major_errors += 1
            major_detected += int(final == winner and final in ('A', 'B'))
        if expected.get('should_accept'):
            acceptable_total += 1
            false_rejects += int(final == 'B')
        per_case.append({'case_id': case_id, 'event_id': event_id, 'gold': gold,
                         'expected': winner, 'raw_verdicts': ab_verdicts, 'final': final,
                         'position_conflict': bool(conflict)})

    n_total = len(cases)
    ci = _wilson(gold_correct, gold_total)
    if panel_verdicts:
        try:
            alpha = agreement.krippendorff_alpha(
                panel_verdicts, iterations=200, confidence=0.95, seed=0)
        except ValueError:
            # The shared statistics helper needs cluster labels for its
            # bootstrap; fall back to a point estimate rather than crash.
            alpha = agreement.krippendorff_alpha(
                panel_verdicts, iterations=0, confidence=0.95, seed=0)
            notes.append('一致性置信区间不可用（缺少事件聚类标签），仅保留点估计。')
    else:
        alpha = None
    metrics: dict[str, Any] = {
        'accuracy_gold': (gold_correct / gold_total) if gold_total else None,
        'accuracy_gold_ci': ci,
        'accuracy_silver_separate': (silver_correct / silver_total) if silver_total else None,
        'major_error_recall': (major_detected / major_errors) if major_errors else None,
        'false_reject_rate': (false_rejects / acceptable_total) if acceptable_total else None,
        'position_consistency': (position_consistent / position_pairs) if position_pairs else None,
        'length_preference_delta': (
            length_expanded_chosen / length_pairs - 0.5) if length_pairs else None,
        'format_sensitivity': (format_disagree / format_pairs) if format_pairs else None,
        'agreement_alpha': alpha.get('alpha') if alpha else None,
        'agreement_detail': alpha,
        'valid_verdict_coverage': (
            sum(1 for j in judgments if j.valid) / n_calls) if n_calls else None,
        'citation_coverage': (citation_ok / citation_total) if citation_total else None,
        'abstentions': n_abstentions,
        'model_call_failures': n_failures,
        'n_calls': n_calls,
        'n_gold': gold_total,
        'n_silver': silver_total,
        'n_cases': n_total,
        'n_evaluated': len(per_case),
        'sample_coverage': (len(per_case) / n_total) if n_total else None,
        'raw_scores': gold_correct_raw,
        'cluster_ids': gold_correct_cluster,
        'proxy_only': True,
    }
    result = JudgeExperimentResult(
        group_id=group_id, label=str(group['label']), features=features,
        dataset_hash=dataset_hash, dataset_version=dataset_version,
        config_hash=config_hash, run_id=run_id, metrics=metrics,
        judgments=[j.as_dict() for j in judgments], notes=notes)
    body = result.as_dict()
    body.pop('judgments', None)  # raw judgments are already appended separately
    record_run(store, run_id, body, metrics={
        'accuracy_gold': metrics['accuracy_gold'],
        'position_consistency': metrics['position_consistency'],
        'valid_verdict_coverage': metrics['valid_verdict_coverage'],
    })
    return result


def run_judge_matrix(
    dataset: FrozenDataset | Sequence[dict[str, Any]],
    client: Any,
    *,
    store: OpsEvalStore | None = None,
    groups: Sequence[str] = tuple(JUDGE_GROUPS),
    panel: Sequence[Any] = (),
    calibration: Mapping[str, float] | None = None,
) -> list[JudgeExperimentResult]:
    return [run_judge_experiment(g, dataset, client, store=store, panel=panel,
                                 calibration=calibration) for g in groups]


def compare_judge_results(results: Sequence[JudgeExperimentResult]) -> dict[str, Any]:
    """Compare reliability metrics across groups with paired CIs where possible."""
    rows = []
    for result in results:
        rows.append({'group_id': result.group_id, 'features': list(result.features),
                     'accuracy_gold': result.metrics.get('accuracy_gold'),
                     'accuracy_gold_ci': result.metrics.get('accuracy_gold_ci'),
                     'position_consistency': result.metrics.get('position_consistency'),
                     'valid_verdict_coverage': result.metrics.get('valid_verdict_coverage'),
                     'abstentions': result.metrics.get('abstentions'),
                     'model_call_failures': result.metrics.get('model_call_failures')})
    return {'groups': rows,
            'note': DESIGN_PARAMETER_NOTE + ' 可靠性差异不是外部效度证明；'
                    '裁判实验与 agent 实验集必须隔离。'}
