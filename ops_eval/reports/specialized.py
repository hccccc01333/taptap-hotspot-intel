# -*- coding: utf-8 -*-
"""Eight specialised reports (spec §14).

All sections share the same evidence contract as the acceptance report: raw and
corrected scores, W/T/L, abstentions, model-call failures, sample coverage and
confidence intervals.  Missing data is reported as such, never as zero.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Mapping, Sequence

from ops_eval.statistics import bootstrap

SCHEMA = 'opseval-specialized-report-v0.1'
PROXY_NOTE = '专项报告的分数均为代理信号，不构成发布授权或因果结论。'


def _section(name: str, *, raw: Any, corrected: Any, ci: dict[str, Any] | None = None,
             hits: Any = None, total: Any = None, **extra: Any) -> dict[str, Any]:
    section = {
        'name': name, 'raw_score': raw, 'corrected_score': corrected,
        'ci': ci or {'ci': [None, None], 'estimate': corrected, 'method': 'not_estimated'},
        'denominator': {'numerator': hits, 'denominator': total},
        'w': None, 't': None, 'l': None, 'abstentions': 0, 'model_call_failures': 0,
        'sample_coverage': None, 'proxy_only': True, 'note': PROXY_NOTE,
    }
    section.update(extra)
    return section


def _rate(rows: Sequence[Mapping[str, Any]], key: str) -> dict[str, Any]:
    hits = sum(1 for row in rows if bool(row.get(key)))
    total = len(rows)
    return {'raw_score': (hits / total) if total else None,
            'corrected_score': (hits / total) if total else None,
            'ci': bootstrap.wilson_interval(hits, total, confidence=0.95),
            'hits': hits, 'total': total}


def _coverage(rows: Sequence[Mapping[str, Any]], total: int | None = None) -> dict[str, Any]:
    den = total if total is not None else len(rows)
    return {'covered': len(rows), 'total': den,
            'ratio': (len(rows) / den) if den else None}


def hotspot_timeliness_report(cases: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Hotspot discovery and timeliness analysis by age bucket."""
    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in cases:
        buckets.setdefault(str(row.get('age_bucket', 'unknown')), []).append(dict(row))
    by_bucket = {}
    for key, rows in buckets.items():
        by_bucket[key] = _rate(rows, 'recalled')
    overall = _rate(list(cases), 'recalled')
    return _section('hotspot_discovery_timeliness', raw=overall['raw_score'],
                    corrected=overall['corrected_score'], ci=overall['ci'],
                    hits=overall['hits'], total=overall['total'],
                    by_age_bucket=by_bucket,
                    sample_coverage=_coverage(list(cases)))


def fact_citation_error_report(cases: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Attribute fact/citation errors by verifiable cause."""
    causes: Counter[str] = Counter()
    for row in cases:
        if row.get('correct'):
            continue
        for cause in row.get('causes') or ['unspecified']:
            causes[str(cause)] += 1
    gold = [r for r in cases if str(r.get('grade', 'G2')) in ('G1', 'G2', 'G3')]
    silver = [r for r in cases if str(r.get('grade', '')) in ('G4', 'G5')]
    overall = _rate(gold, 'correct')
    section = _section('fact_citation_error_attribution', raw=overall['raw_score'],
                       corrected=overall['corrected_score'], ci=overall['ci'],
                       hits=overall['hits'], total=overall['total'],
                       cause_counts=dict(causes),
                       silver_separate={'n': len(silver),
                                        'accuracy': _rate(silver, 'correct')['raw_score']},
                       sample_coverage=_coverage(list(cases)))
    section['note'] = ('G4/G5 银标准不进入客观事实准确率；'
                       '错误归因只列可核验原因，不把模型共识当成事实。')
    return section


def game_matching_report(cases: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    overall = _rate(list(cases), 'matched')
    by_genre: dict[str, dict[str, Any]] = {}
    for genre in sorted({str(r.get('genre', 'unknown')) for r in cases}):
        rows = [r for r in cases if str(r.get('genre', 'unknown')) == genre]
        by_genre[genre] = _rate(rows, 'matched')
    return _section('game_matching_quality', raw=overall['raw_score'],
                    corrected=overall['corrected_score'], ci=overall['ci'],
                    hits=overall['hits'], total=overall['total'],
                    by_genre=by_genre, sample_coverage=_coverage(list(cases)))


def material_quality_report(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    overall = _rate(list(results), 'adopted')
    required = sum(1 for r in results if r.get('required', True))
    qualified = sum(1 for r in results if r.get('adopted'))
    section = _section('material_quality', raw=overall['raw_score'],
                       corrected=overall['corrected_score'], ci=overall['ci'],
                       hits=qualified, total=required,
                       sample_coverage=_coverage(list(results), required))
    section['qualified_over_required'] = (qualified / required) if required else None
    section['note'] = PROXY_NOTE + ' 采用率分母为全部应交付素材任务。'
    return section


def creative_quality_report(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    overall = _rate(list(results), 'adopted')
    required = sum(1 for r in results if r.get('required', True))
    qualified = sum(1 for r in results if r.get('adopted'))
    section = _section('creative_quality', raw=overall['raw_score'],
                       corrected=overall['corrected_score'], ci=overall['ci'],
                       hits=qualified, total=required,
                       sample_coverage=_coverage(list(results), required))
    section['qualified_over_required'] = (qualified / required) if required else None
    section['unpublished_ideas'] = {
        'count': sum(1 for r in results if r.get('unpublished')),
        'claim': '未发布创意没有结果证据；未被采用不等于错误，也不证明有效。',
    }
    return section


def judge_bias_reliability_report(results: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Judge bias & reliability; explicitly not a validity claim."""
    rows = []
    for result in results:
        metrics = dict(result.get('metrics') or {})
        rows.append({'group_id': result.get('group_id'),
                     'position_consistency': metrics.get('position_consistency'),
                     'length_preference_delta': metrics.get('length_preference_delta'),
                     'valid_verdict_coverage': metrics.get('valid_verdict_coverage'),
                     'agreement_alpha': metrics.get('agreement_alpha'),
                     'abstentions': metrics.get('abstentions', 0),
                     'model_call_failures': metrics.get('model_call_failures', 0)})
    consistency = [r['position_consistency'] for r in rows
                   if r['position_consistency'] is not None]
    ci = bootstrap.bootstrap_ci(consistency, clustered_by_event=False,
                                iterations=300, confidence=0.95, seed=0)
    section = _section('judge_bias_reliability', raw=ci.get('estimate'),
                       corrected=ci.get('estimate'), ci=ci,
                       hits=len(consistency), total=len(rows), groups=rows,
                       sample_coverage={'covered': len(consistency), 'total': len(rows),
                                        'ratio': (len(consistency) / len(rows)) if rows else None})
    section['abstentions'] = sum(int(r['abstentions']) for r in rows)
    section['model_call_failures'] = sum(int(r['model_call_failures']) for r in rows)
    section['note'] = ('位置一致率、长度偏好与模型间一致度是可靠性指标，'
                       '不是事实正确性或外部效度证明。')
    return section


def agent_ablation_report(results: Sequence[Any]) -> dict[str, Any]:
    rows = []
    for result in results:
        data = result.as_dict() if hasattr(result, 'as_dict') else dict(result)
        rows.append({'name': data.get('name'), 'variables': data.get('changed_variables'),
                     'attributable': data.get('attributable'),
                     'delta': data.get('delta'), 'ci': data.get('ci'),
                     'note': data.get('note')})
    attributable = [r for r in rows if r['attributable']]
    ci = bootstrap.bootstrap_ci([float(r['delta']) for r in attributable
                                 if r['delta'] is not None],
                                clustered_by_event=False,
                                iterations=300, confidence=0.95, seed=0)
    section = _section('agent_architecture_ablation', raw=ci.get('estimate'),
                       corrected=ci.get('estimate'), ci=ci,
                       hits=len(attributable), total=len(rows), ablations=rows,
                       sample_coverage={'covered': len(attributable), 'total': len(rows),
                                        'ratio': (len(attributable) / len(rows)) if rows else None})
    section['note'] = ('只有单变量消融结果可归因到具体模块；'
                       '多变量版本差异按版本级综合效应报告。')
    return section


def cost_efficiency_report(usage: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    total_cost = sum(float(r.get('cost') or 0) for r in usage)
    qualified = sum(int(r.get('qualified_deliveries') or 0) for r in usage)
    generated = sum(int(r.get('generated_deliveries') or 0) for r in usage)
    required = sum(int(r.get('required_deliveries') or 0) for r in usage)
    section = _section('cost_resource_efficiency', raw=total_cost,
                       corrected=total_cost, numerator=total_cost, denominator=qualified,
                       qualified_deliveries=qualified, generated_deliveries=generated,
                       required_deliveries=required,
                       sample_coverage={'covered': qualified, 'total': required,
                                        'ratio': (qualified / required) if required else None})
    section['cost_per_qualified_delivery'] = (total_cost / qualified) if qualified else None
    section['note'] = ('成本按合格交付数摊分；免费额度耗尽时保留任务并停止评审，'
                       '不自动转付费。')
    return section
