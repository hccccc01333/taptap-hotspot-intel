# -*- coding: utf-8 -*-
"""§14 final automated acceptance report.

Twelve required metrics are always emitted.  The denominator policy is
enforced: adoption/pass rates use *qualified deliveries over all required
deliveries*, never over generated deliveries alone.  Raw and corrected scores,
W/T/L, abstentions, call failures, coverage and CIs travel with every metric.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from ops_eval.store import content_hash
from ops_eval.statistics import bootstrap

SCHEMA = 'opseval-acceptance-report-v0.1'

ACCEPTANCE_METRICS = (
    'comprehensive_score',
    'intelligence_pass_rate',
    'material_adoption_rate',
    'creative_adoption_rate',
    'fact_accuracy',
    'hotspot_recall',
    'major_error_pass_rate',
    'length_corrected_win_rate',
    'agreement',
    'valid_verdict_coverage',
    'cost_per_qualified_delivery',
    'version_quality_gain',
)

DENOMINATOR_POLICY = (
    '采用率分母 = 全部应交付任务数（qualified_deliveries / all_required_deliveries），'
    '不是实际生成数；少生成内容不能提高采用率。证据不足、弃权与调用失败保留在分母中。'
)
PROXY_NOTE = (
    '全部分数为代理信号；自动验收不等于 TapTap 官方运营团队判断，'
    '不授权发布、不下线人工流程、不证明因果关系。'
)


def _ratio(num: int | float | None, den: int | float | None) -> float | None:
    if num is None or den is None or float(den) <= 0:
        return None
    return float(num) / float(den)


def _section(
    name: str,
    *,
    raw: Any,
    corrected: Any,
    ci: dict[str, Any] | None = None,
    numerator: Any = None,
    denominator: Any = None,
    note: str = '',
) -> dict[str, Any]:
    return {
        'name': name,
        'raw_score': raw,
        'corrected_score': corrected,
        'ci': ci or {'ci': [None, None], 'estimate': corrected, 'method': 'not_estimated'},
        'denominator': {'numerator': numerator, 'denominator': denominator},
        'w': None, 't': None, 'l': None,
        'abstentions': None, 'model_call_failures': None, 'sample_coverage': None,
        'note': note,
    }


def _bool_ratio(rows: Sequence[Mapping[str, Any]], key: str) -> tuple[int, int, list[float]]:
    hits = [1.0 if bool(row.get(key)) else 0.0 for row in rows]
    return int(sum(hits)), len(hits), hits


def build_acceptance_report(
    inputs: Mapping[str, Any],
    *,
    version: str = 'current',
    store: Any = None,
) -> dict[str, Any]:
    """Compute all twelve §14 metrics from frozen evaluation inputs."""
    results = [dict(r) for r in (inputs.get('acceptance_results') or [])]
    scores = [float(r['score']) for r in results if r.get('score') is not None]
    score_clusters = [str(r.get('event_id') or r.get('artifact_id') or '')
                      for r in results if r.get('score') is not None]
    score_ci = bootstrap.bootstrap_ci(scores, clusters=score_clusters,
                                      clustered_by_event=len(set(score_clusters)) > 1,
                                      iterations=500, confidence=0.95, seed=0)

    required = int(inputs.get('all_required_deliveries', 0) or 0)
    qualified = int(inputs.get('qualified_deliveries', 0) or 0)
    generated = int(inputs.get('generated_deliveries', 0) or 0)
    if not required:
        required = sum(1 for r in results if r.get('required', True))
    if not qualified:
        qualified = sum(1 for r in results if r.get('status') == 'ACCEPT')

    by_type: dict[str, list[dict[str, Any]]] = {}
    for row in results:
        kind = str(row.get('artifact_type') or row.get('type') or 'unknown')
        by_type.setdefault(kind, []).append(row)

    metrics: dict[str, Any] = {}

    # 1. Comprehensive operational quality (0-100, calibrated score).
    section = _section('comprehensive_score', raw=score_ci.get('estimate'),
                       corrected=score_ci.get('estimate'), ci=score_ci,
                       numerator=len(scores), denominator=len(results))
    metrics['comprehensive_score'] = section

    # 2-4. Adoption rates: always qualified/all-required for that deliverable type.
    for metric, kind in (('intelligence_pass_rate', 'intelligence'),
                         ('material_adoption_rate', 'material'),
                         ('creative_adoption_rate', 'idea')):
        rows = by_type.get(kind, [])
        n_qualified = int(inputs.get(f'qualified_{kind}', 0) or 0)
        if not n_qualified:
            n_qualified = sum(1 for r in rows if r.get('status') == 'ACCEPT')
        n_required = int(inputs.get(f'required_{kind}', 0) or 0)
        if not n_required:
            n_required = len(rows) or required
        value = _ratio(n_qualified, n_required)
        metrics[metric] = _section(
            metric, raw=value, corrected=value,
            ci=bootstrap.wilson_interval(n_qualified, n_required, confidence=0.95),
            numerator=n_qualified, denominator=n_required,
            note='采用率分母为全部应交付任务；未生成/弃权计入分母。')

    # 5. Fact accuracy — gold grades only; silver is reported separately.
    fact_rows = [dict(r) for r in (inputs.get('fact_checks') or [])]
    gold_rows = [r for r in fact_rows if str(r.get('grade', 'G2')) in ('G1', 'G2', 'G3')]
    fact_hits, fact_total, _ = _bool_ratio(gold_rows, 'correct')
    fact_section = _section('fact_accuracy', raw=_ratio(fact_hits, fact_total),
                            corrected=_ratio(fact_hits, fact_total),
                            ci=bootstrap.wilson_interval(fact_hits, fact_total, confidence=0.95),
                            numerator=fact_hits, denominator=fact_total,
                            note='仅 G1-G3 金标准；G4/G5 银标准单独统计，不混入客观准确率。')
    silver_rows = [r for r in fact_rows if str(r.get('grade', '')) in ('G4', 'G5')]
    silver_hits, silver_total, _ = _bool_ratio(silver_rows, 'correct')
    fact_section['silver_separate'] = {
        'n': silver_total, 'accuracy': _ratio(silver_hits, silver_total),
        'note': '银标准不纳入客观事实准确率分母。',
    }
    metrics['fact_accuracy'] = fact_section

    # 6. Effective hotspot recall.
    hotspots = [dict(r) for r in (inputs.get('hotspots') or [])]
    hits, total, _ = _bool_ratio(hotspots, 'recalled')
    metrics['hotspot_recall'] = _section(
        'hotspot_recall', raw=_ratio(hits, total), corrected=_ratio(hits, total),
        ci=bootstrap.wilson_interval(hits, total, confidence=0.95),
        numerator=hits, denominator=total)

    # 7. Major-error pass-through rate (lower is better; keep the raw count).
    major = [dict(r) for r in (inputs.get('major_errors') or [])]
    passed, total_major, _ = _bool_ratio(major, 'passed')
    metrics['major_error_pass_rate'] = _section(
        'major_error_pass_rate', raw=_ratio(passed, total_major),
        corrected=_ratio(passed, total_major),
        ci=bootstrap.wilson_interval(passed, total_major, confidence=0.95),
        numerator=passed, denominator=total_major,
        note='一票否决项单独统计，不进入加权平均；该指标越低越好。')

    # 8. Length-corrected win rate (raw vs. controlled).
    pairs = [dict(r) for r in (inputs.get('length_controlled_pairs') or [])]
    wins = sum(1 for r in pairs if r.get('corrected_winner') == 'chosen')
    raw_wins = sum(1 for r in pairs if r.get('raw_winner') == 'chosen')
    ties = sum(1 for r in pairs if r.get('corrected_winner') == 'tie')
    losses = sum(1 for r in pairs if r.get('corrected_winner') == 'rejected')
    corrected_rate = _ratio(wins, wins + ties + losses)
    length_section = _section('length_corrected_win_rate',
                              raw=_ratio(raw_wins, len(pairs)), corrected=corrected_rate,
                              ci=bootstrap.wilson_interval(wins, wins + ties + losses,
                                                           confidence=0.95),
                              numerator=wins, denominator=wins + ties + losses)
    length_section.update({'w': wins, 't': ties, 'l': losses, 'raw_wins': raw_wins})
    metrics['length_corrected_win_rate'] = length_section

    # 9. Agreement (reliability, never validity).
    agreement = dict(inputs.get('agreement') or {})
    section = _section('agreement', raw=agreement.get('value'),
                       corrected=agreement.get('value'), ci=agreement.get('ci'),
                       numerator=agreement.get('n_ratings'),
                       denominator=agreement.get('n_units'),
                       note='一致性只衡量可靠性；高一致不等于事实正确或外部效度。')
    metrics['agreement'] = section

    # 10. Valid verdict coverage, including abstentions and failed calls.
    judgments = [dict(r) for r in (inputs.get('judgments') or [])]
    valid = sum(1 for r in judgments if r.get('valid'))
    abstentions = int(inputs.get('abstentions', 0) or 0) or sum(
        1 for r in judgments if r.get('verdict') == 'abstain')
    failures = int(inputs.get('model_call_failures', 0) or 0) or sum(
        1 for r in judgments if not r.get('valid') and
        'failed' in str(r.get('flagged_issues') or '').lower())
    coverage_section = _section('valid_verdict_coverage', raw=_ratio(valid, len(judgments)),
                                corrected=_ratio(valid, len(judgments)),
                                ci=bootstrap.wilson_interval(valid, len(judgments),
                                                             confidence=0.95),
                                numerator=valid, denominator=len(judgments))
    coverage_section.update({'abstentions': abstentions, 'model_call_failures': failures})
    metrics['valid_verdict_coverage'] = coverage_section

    # 11. Cost per qualified delivery — qualified, never generated, is denominator.
    total_cost = inputs.get('total_cost')
    cost_section = _section('cost_per_qualified_delivery', raw=total_cost,
                            corrected=total_cost,
                            numerator=total_cost, denominator=qualified,
                            note='单位有效交付成本；分母为合格交付数，'
                                 '合格数为 0 时不计算，避免除以生成数。')
    cost_section['value'] = _ratio(total_cost, qualified)
    metrics['cost_per_qualified_delivery'] = cost_section

    # 12. Version quality gain: never a naked delta (CI travels with it).
    gain = dict(inputs.get('version_quality_gain') or {})
    section = _section('version_quality_gain',
                       raw=gain.get('version_quality_gain') or gain.get('delta'),
                       corrected=gain.get('version_quality_gain') or gain.get('delta'),
                       ci=gain.get('ci'), numerator=gain.get('n_paired'),
                       denominator=gain.get('n_total_a'),
                       note=gain.get('note', '版本差异需在同一冻结集上配对比较。'))
    metrics['version_quality_gain'] = section

    total_w = int(inputs.get('pairwise_w', 0) or 0) or sum(
        int(r.get('w', 0)) for r in results if isinstance(r.get('w'), int))
    total_t = int(inputs.get('pairwise_t', 0) or 0)
    total_l = int(inputs.get('pairwise_l', 0) or 0)
    sample_total = int(inputs.get('sample_total', 0) or 0) or required
    sample_covered = int(inputs.get('sample_covered', 0) or 0) or len(results)

    report = {
        'schema': SCHEMA, 'version': version,
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'metrics': metrics,
        'required_metrics': list(ACCEPTANCE_METRICS),
        'denominator_policy': DENOMINATOR_POLICY,
        'qualified_deliveries': qualified,
        'all_required_deliveries': required,
        'generated_deliveries': generated,
        'qualified_over_required': _ratio(qualified, required),
        'W/T/L': {'w': total_w, 't': total_t, 'l': total_l},
        'abstentions': abstentions,
        'model_call_failures': failures,
        'sample_coverage': {'covered': sample_covered, 'total': sample_total,
                            'ratio': _ratio(sample_covered, sample_total)},
        'raw_scores': {'acceptance_scores': scores,
                       'pairwise': [dict(r) for r in (inputs.get('pairwise') or [])]},
        'corrected_scores': {'comprehensive_score': score_ci.get('estimate')},
        'confidence_intervals': {name: section.get('ci')
                                 for name, section in metrics.items()},
        'proxy_only': True,
        'automatic_publication': False,
        'human_operators_involved': False,
        'note': PROXY_NOTE,
        'content_hash': content_hash({'metrics': metrics, 'version': version}),
    }
    if store is not None:
        run_id = f'acceptance:{version}:{report["content_hash"][:16]}'
        existing = store.rows('experiment_runs', where={'run_id': run_id})
        if not existing:
            store.append('experiment_runs', run_id=run_id,
                         body={k: v for k, v in report.items() if k != 'content_hash'})
    return report
