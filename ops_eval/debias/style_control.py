"""Style control: markdown vs plain text, synonyms, confidence wording.

Style transformations must be meaning-preserving presentation changes.  A
judgment that flips when only style changes is style-sensitive; the module
runs paired AB/BA judgments per variant and reports the flip rate with its
denominator.  No retry-until-desired is performed.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Mapping, Sequence

from ..statistics import bootstrap
from .common import build_pair_prompt, normalize_candidate, normalize_judgment
from .position_swap import resolve_identity

JudgeFn = Callable[[str, dict[str, Any]], Mapping[str, Any]]

DEFAULT_SYNONYMS = {'重要': '关键', '建议': '提议', '风险': '隐患',
                    '显著': '明显', '策略': '方案'}
DEFAULT_CONFIDENCE_SWAPS = {'可能': '或许', '或许': '可能', '必定': '确定',
                            '确定': '必定', '我认为': '据材料',
                            '显然': '依据材料'}


def markdown_to_plain(text: str) -> dict[str, Any]:
    """Deterministically strip markdown syntax without changing content."""
    original = str(text or '')
    plain = re.sub(r'```[a-zA-Z]*\s*', '', original)
    plain = re.sub(r'!\[([^\]]*)\]\([^)]+\)', r'\1', plain)
    plain = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', plain)
    plain = re.sub(r'^\s{0,3}(#{1,6}|>|[-*+]\s+|\d+\.\s+)', '', plain, flags=re.M)
    plain = plain.replace('**', '').replace('__', '').replace('`', '')
    plain = re.sub(r'[ \t]+', ' ', plain)
    return {'text': plain, 'meta': {'original': original, 'variant': 'plain',
                                    'chars_removed': len(original) - len(plain)}}


def _single_pass_replace(text: str, mapping: Mapping[str, str]) -> dict[str, Any]:
    """Replace each token once (no chained replacements)."""
    if not mapping:
        return {'text': text, 'count': 0}
    pattern = re.compile('|'.join(re.escape(k) for k in sorted(mapping, key=len, reverse=True)))
    counts: dict[str, int] = {}

    def repl(match: re.Match[str]) -> str:
        key = match.group()
        counts[key] = counts.get(key, 0) + 1
        return mapping[key]

    return {'text': pattern.sub(repl, text), 'count': sum(counts.values()),
            'replacements': counts}


def synonym_rewrite(text: str, mapping: Mapping[str, str] | None = None) -> dict[str, Any]:
    original = str(text or '')
    result = _single_pass_replace(original, mapping or DEFAULT_SYNONYMS)
    result['meta'] = {'original': original, 'variant': 'synonym',
                      'n_replacements': result['count']}
    return result


def confidence_swap(text: str, mapping: Mapping[str, str] | None = None) -> dict[str, Any]:
    original = str(text or '')
    result = _single_pass_replace(original, mapping or DEFAULT_CONFIDENCE_SWAPS)
    result['meta'] = {'original': original, 'variant': 'confidence',
                      'n_replacements': result['count']}
    return result


def style_variants(text: str) -> dict[str, dict[str, Any]]:
    """Return the base plus three meaning-preserving style variants."""
    original = str(text or '')
    return {
        'base': {'text': original, 'meta': {'variant': 'base', 'original': original}},
        'plain': markdown_to_plain(original),
        'synonym': synonym_rewrite(original),
        'confidence': confidence_swap(original),
    }


def _judge_order(judge_fn: JudgeFn, a: dict[str, str], b: dict[str, str],
                 order: str) -> dict[str, Any]:
    prompt, meta = build_pair_prompt(a, b, order=order)
    return normalize_judgment(judge_fn(prompt, meta), order=order)


def run_style_sensitivity(
    case_id: str, a: Any, b: Any, judge_fn: JudgeFn, *,
    variants: Sequence[str] = ('base', 'plain', 'synonym', 'confidence'),
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Run paired AB/BA judgments for each style variant and count flips."""
    ca, cb = normalize_candidate(a), normalize_candidate(b)
    available = style_variants('')
    per_variant: dict[str, Any] = {}
    base_status = None
    for variant in variants:
        if variant not in available:
            raise ValueError(f'未知样式变体: {variant}')
        ta = style_variants(ca['text'])[variant]['text']
        tb = style_variants(cb['text'])[variant]['text']
        cand_a = dict(ca, text=ta)
        cand_b = dict(cb, text=tb)
        first = _judge_order(judge_fn, cand_a, cand_b, 'AB')
        second = _judge_order(judge_fn, cand_a, cand_b, 'BA')
        left = resolve_identity(first['verdict'], 'AB') if first['valid'] else 'invalid'
        right = resolve_identity(second['verdict'], 'BA') if second['valid'] else 'invalid'
        status = left if (left == right and left in ('A', 'B', 'tie')) else 'invalid'
        if base_status is None:
            base_status = status
        per_variant[variant] = {'status': status, 'invalid': status == 'invalid',
                                'first': first, 'second': second,
                                'flipped': status != base_status
                                if base_status is not None else False}
    comparable = [v for v in per_variant.values() if not v['invalid']]
    flips = sum(1 for v in comparable if v['status'] != base_status)
    ci = bootstrap.wilson_interval(flips, len(comparable), confidence)
    return {
        'case_id': case_id, 'base_status': base_status, 'per_variant': per_variant,
        'n_variants': len(variants), 'n_comparable': len(comparable),
        'n_flips': flips, 'style_flip_rate': ci['estimate'],
        'ci': ci['ci'], 'method': 'wilson',
        'note': '样式变化不改变内容；翻侧率只反映呈现敏感度，不等于正确性。',
    }
