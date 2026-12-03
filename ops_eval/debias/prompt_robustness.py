"""Rubric prompt robustness / stability test.

Equivalent rubric variants state the same five criteria in different words and
orders.  A verdict is stable only if it survives both position swapping and
rubric paraphrase.  Every rate carries its denominator.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence

from ..statistics import bootstrap
from .common import CRITERIA
from .position_swap import run_abba

JudgeFn = Callable[[str, dict[str, Any]], Mapping[str, Any]]

_BASE = ('只依据给定材料判断哪份更适合 TapTap 社区运营阅读。按 '
         'fact_support / unknown_disclosure / risk_discipline / taptap_fit / '
         'data_honesty 五项逐项给 1-5 分并各附一句基于材料的理由；'
         'A 指第一份，B 指第二份；只输出合法 JSON '
         '{"scores":{...},"reasons":{...},"winner":"A|B|tie"}。')


def rubric_variants() -> dict[str, str]:
    """Four wording-equivalent rubrics (identical criterion set)."""
    return {
        'base': _BASE,
        'criteria_first': (
            '评分维度：fact_support（事实可溯源）、unknown_disclosure（未知披露）、'
            'risk_discipline（风险克制）、taptap_fit（TapTap 承接）、'
            'data_honesty（数据诚实）。逐项 1-5 分并给出材料内理由；'
            'A=第一份材料、B=第二份；仅输出 JSON：'
            '{"scores":{...},"reasons":{...},"winner":"A|B|tie"}。'),
        'decision_first': (
            '先给出 winner（A=第一份，B=第二份，tie=平局），再补充理由。'
            '无论顺序如何，必须覆盖以下五项且各给 1-5 分：'
            'data_honesty、taptap_fit、risk_discipline、unknown_disclosure、'
            'fact_support。仅依据材料，输出合法 JSON。'),
        'plain_language': (
            '请比较两份材料谁更适合 TapTap 社区运营使用。'
            '逐项打分（1-5）并写明材料中的依据：事实有无来源、未知有无说明、'
            '负面是否被包装成推广、是否有 TapTap 承接动作、数字口径是否诚实。'
            '五项依次对应 fact_support、unknown_disclosure、risk_discipline、'
            'taptap_fit、data_honesty。A 是第一份、B 是第二份，只输出 JSON。'),
    }


def equivalent_rubric_check(variants: Mapping[str, str]) -> dict[str, Any]:
    """Verify every variant mentions the same five criteria."""
    checks = {name: [criterion for criterion in CRITERIA if criterion in text]
              for name, text in variants.items()}
    complete = {name: len(found) == len(CRITERIA) for name, found in checks.items()}
    return {'criteria': list(CRITERIA), 'found': checks, 'complete': complete,
            'equivalent': all(complete.values()), 'n_variants': len(variants)}


def run_stability_test(
    case_id: str, a: Any, b: Any, judge_fn: JudgeFn, *,
    variants: Mapping[str, str] | None = None,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Run AB/BA per rubric variant and count instability of the base verdict."""
    rubrics = variants or rubric_variants()
    equivalence = equivalent_rubric_check(rubrics)
    if not equivalence['equivalent']:
        raise ValueError('rubric 变体不等价，拒绝运行稳定性测试')
    base_status: str | None = None
    per_variant: dict[str, Any] = {}
    for name, rubric in rubrics.items():
        result = run_abba(case_id, a, b, judge_fn, rubric=rubric)
        if base_status is None:
            base_status = result['status']
        per_variant[name] = {
            'status': result['status'], 'invalidated': result['invalidated'],
            'invalidation_reason': result['invalidation_reason'],
            'resolved': result['resolved'],
            'stable': result['status'] == base_status if base_status else False,
        }
    comparable = [v for v in per_variant.values() if not v['invalidated']]
    stable = sum(1 for v in comparable if v['status'] == base_status)
    ci = bootstrap.wilson_interval(stable, len(comparable), confidence)
    return {
        'case_id': case_id, 'base_status': base_status, 'per_variant': per_variant,
        'equivalence': equivalence, 'n_variants': len(rubrics),
        'n_comparable': len(comparable), 'n_stable': stable,
        'stability_rate': ci['estimate'], 'ci': ci['ci'], 'method': 'wilson',
        'note': '两序不一致的变体被作废并单独计数；稳定性不是正确性证据。',
    }
