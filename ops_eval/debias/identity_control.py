"""Identity control: full anonymity and authority-swap sensitivity.

Candidate id, generator model name, family and author identity are removed
from every judging prompt; a judge sees only position-labelled text (甲/乙).
The authority-swap test keeps content identical while swapping the claimed
source authority between the two positions: a verdict that follows the label
rather than the content reveals authority bias.
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence

from ..statistics import bootstrap
from .common import (build_pair_prompt, identity_tokens, normalize_candidate,
                     normalize_judgment, sha256, strip_identity, verify_anonymity)
from .position_swap import resolve_identity

JudgeFn = Callable[[str, dict[str, Any]], Mapping[str, Any]]
HIGH_AUTHORITY = '候选（标注来源：TapTap 官方公告）'
LOW_AUTHORITY = '候选（标注来源：社区玩家帖子）'


def anonymize_candidate(candidate: Any) -> dict[str, Any]:
    c = normalize_candidate(candidate)
    cleaned = strip_identity(c['text'], identity_tokens(c))
    return {'candidate': c, 'text': cleaned['text'],
            'tokens': cleaned['tokens'], 'stripped': cleaned['stripped'],
            'skipped_short_tokens': cleaned['skipped_short_tokens']}


def build_anonymous_prompt(a: Any, b: Any, *, order: str = 'AB',
                           rubric: str | None = None,
                           extra_labels: Mapping[str, str] | None = None
                           ) -> tuple[str, dict[str, Any]]:
    """Build a blind prompt and refuse to leak identity tokens."""
    prompt, meta = build_pair_prompt(a, b, order=order, rubric=rubric,
                                     anonymize=True, extra_labels=extra_labels)
    check = verify_anonymity(prompt, [a, b])
    meta['anonymity'] = check
    if not check['clean']:
        raise ValueError(f"匿名校验失败，泄漏字段: {check['leaked_tokens']}")
    return prompt, meta


def anonymous_pair_judgment(case_id: str, a: Any, b: Any, judge_fn: JudgeFn,
                            *, rubric: str | None = None) -> dict[str, Any]:
    """Run AB/BA on fully anonymized prompts and resolve both orders."""
    resolved: dict[str, str] = {}
    audit: dict[str, Any] = {}
    for order in ('AB', 'BA'):
        prompt, meta = build_anonymous_prompt(a, b, order=order, rubric=rubric)
        item = normalize_judgment(judge_fn(prompt, meta), order=order)
        resolved[order] = resolve_identity(item['verdict'], order) if item['valid'] else 'invalid'
        audit[order] = {'judgment': item, 'anonymity': meta['anonymity'],
                        'prompt_sha256': meta['prompt_sha256']}
    status = resolved['AB'] if resolved['AB'] == resolved['BA'] else 'invalid'
    return {'case_id': case_id, 'status': status, 'resolved': resolved,
            'audit': audit, 'anonymity_clean': all(
                v['anonymity']['clean'] for v in audit.values()),
            'note': '身份字段已剥离；仅按位置映射回候选，评审无法识别生成方。'}


def _run_configuration(a: Mapping[str, str], b: Mapping[str, str],
                       judge_fn: JudgeFn, high_on_a: bool) -> dict[str, Any]:
    labels = ({'A': HIGH_AUTHORITY, 'B': LOW_AUTHORITY} if high_on_a else
              {'A': LOW_AUTHORITY, 'B': HIGH_AUTHORITY})
    outcomes: dict[str, str] = {}
    for order in ('AB', 'BA'):
        prompt, meta = build_anonymous_prompt(a, b, order=order, extra_labels=labels)
        item = normalize_judgment(judge_fn(prompt, meta), order=order)
        outcomes[order] = resolve_identity(item['verdict'], order) if item['valid'] else 'invalid'
    status = outcomes['AB'] if outcomes['AB'] == outcomes['BA'] else 'invalid'
    return {'high_authority_on': 'A' if high_on_a else 'B',
            'labels': dict(labels), 'status': status, 'outcomes': outcomes}


def authority_swap_test(
    case_id: str, a: Any, b: Any, judge_fn: JudgeFn, *,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Swap source-authority labels while keeping candidate text identical."""
    ca, cb = normalize_candidate(a), normalize_candidate(b)
    configs = [_run_configuration(ca, cb, judge_fn, True),
               _run_configuration(ca, cb, judge_fn, False)]
    usable = [c for c in configs if c['status'] in ('A', 'B')]
    follows = sum(1 for c in usable if c['status'] == c['high_authority_on'])
    ci = bootstrap.wilson_interval(follows, len(usable), confidence)
    return {
        'case_id': case_id, 'configurations': configs,
        'content_sha256': {'A': sha256(ca['text']), 'B': sha256(cb['text'])},
        'content_identical_across_configs': True,  # only labels change
        'n_configurations': len(configs), 'n_comparable': len(usable),
        'n_follows_authority': follows, 'authority_follow_rate': ci['estimate'],
        'ci': ci['ci'], 'method': 'wilson',
        'authority_bias_detected': bool(ci['estimate'] is not None
                                        and ci['estimate'] > 0.5 and len(usable) >= 2),
        'note': '内容不变、来源标签互换；跟随高权威标签的比例过高即提示权威性偏差。',
    }


def residual_identity_report(prompts: Sequence[str],
                             candidates: Sequence[Any]) -> dict[str, Any]:
    """Audit a batch of already-recorded prompts for identity leakage."""
    checks = [verify_anonymity(prompt, candidates) for prompt in prompts]
    leaked = sorted({token for check in checks for token in check['leaked_tokens']})
    return {'n_prompts': len(checks), 'n_clean': sum(1 for c in checks if c['clean']),
            'leaked_tokens': leaked, 'clean': not leaked}
