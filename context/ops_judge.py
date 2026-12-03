"""TapTap operations-acceptance judge with bias controls (offline, deterministic).

This module does not call any model.  It defines the contract that a judge
client must satisfy, builds bias-controlled prompts/materials, and aggregates
judgments into a *proxy* acceptance signal.  It never approves, publishes, or
changes a production default: an LLM judge is a substitute for an unavailable
human operator, not an authorization.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Protocol

SCHEMA = 'v4-ops-judge-v0.1'
CRITERIA = ('fact_support', 'unknown_disclosure', 'risk_discipline',
            'taptap_fit', 'data_honesty')
WINNER_A, WINNER_B, TIE, INVALID = 'A', 'B', 'tie', 'invalid'
MAX_EXCERPT_CHARS = 1200  # equal-length presentation; see length_neutral()


class JudgeClient(Protocol):
    def complete(self, prompt: str, *, model: str, max_tokens: int,
                 event_id: str, session: str) -> dict[str, Any]:
        ...


@dataclass(frozen=True)
class Candidate:
    candidate_id: str
    generator_model: str
    text: str
    metrics: dict[str, Any]


@dataclass(frozen=True)
class Verdict:
    winner: str
    scores: dict[str, int]
    reason: str
    valid: bool
    order: str
    model: str


def canonical_text(value: Any) -> str:
    """Normalize for hashing/comparison only; never used as evidence."""
    return re.sub(r'\s+', ' ', str(value or '')).strip()


def text_sha256(text: str) -> str:
    return hashlib.sha256(canonical_text(text).encode('utf-8')).hexdigest()


def length_neutral(text_a: str, text_b: str,
                   budget: int = MAX_EXCERPT_CHARS) -> tuple[str, str, dict[str, Any]]:
    """Present both candidates at an equal character budget.

    Truncation removes verbosity as a cheap signal.  The original lengths and
    truncation flag are returned so the report can show whether a preference
    was simply a length preference in disguise.
    """
    a, b = canonical_text(text_a), canonical_text(text_b)
    limit = min(len(a), len(b), budget)
    orig = {'a_chars': len(a), 'b_chars': len(b),
            'shown_chars': limit,
            'equalized': len(a) != len(b) or len(a) > budget}
    return a[:limit], b[:limit], orig


def build_prompt(a: Candidate, b: Candidate, *, order: str,
                 budget: int = MAX_EXCERPT_CHARS) -> tuple[str, dict[str, Any]]:
    """Build one blind, order-controlled judging prompt.

    Candidates are relabeled 甲/乙 by their *position*, never by id/model, so a
    judge cannot recognize the generator.  Running the same pair in both
    orders exposes position preference.
    """
    if order not in ('AB', 'BA'):
        raise ValueError('order 必须是 AB 或 BA')
    left, right = (a, b) if order == 'AB' else (b, a)
    left_text, right_text, meta = length_neutral(left.text, right.text, budget)
    system = (
        '你是 TapTap 社区运营的验收助理。只依据给定材料判断哪份交付更适合'
        'TapTap 社区运营阅读，不要补充外部知识，不要因篇幅长短、标题花哨或'
        '看起来专业而加分。按五个维度逐项给 1-5 分并各给一句基于材料的理由：'
        'fact_support（事实是否有可定位来源）、unknown_disclosure（未知项是否'
        '充分披露）、risk_discipline（负面/争议是否被包装成推广）、'
        'taptap_fit（是否有明确 TapTap 承接与读者动作）、'
        'data_honesty（数字与来源口径是否诚实）。'
        '最后只在 winner 字段输出 A、B 或 tie。只输出合法 JSON，不要 Markdown 代码围栏。'
    )
    payload = {
        'criteria': list(CRITERIA),
        'A': {'text': left_text, 'mechanical_metrics': left.metrics},
        'B': {'text': right_text, 'mechanical_metrics': right.metrics},
        'instruction': (
            'A 指上面的第一份材料，B 指第二份。忽视长度差异；只依据材料本身。'
            '输出 {"scores":{...},"reasons":{...},"winner":"A|B|tie"}'
        ),
    }
    prompt = system + '\n\n' + json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return prompt, meta


def parse_verdict(content: str, order: str, model: str) -> Verdict:
    """Parse strict JSON from a judge response; malformed output is invalid."""
    raw = str(content or '').strip()
    if raw.startswith('```'):
        raw = re.sub(r'^```[a-zA-Z]*\s*', '', raw)
        raw = re.sub(r'\s*```$', '', raw)
    start, end = raw.find('{'), raw.rfind('}')
    if start < 0 or end <= start:
        return Verdict(INVALID, {}, 'judge 未返回 JSON', False, order, model)
    try:
        value = json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return Verdict(INVALID, {}, 'judge JSON 解析失败', False, order, model)
    winner_raw = str(value.get('winner', '')).strip().lower()
    winner = {'a': WINNER_A, 'b': WINNER_B, 'tie': TIE}.get(winner_raw, INVALID)
    if winner == INVALID:
        return Verdict(INVALID, {}, 'winner 非法', False, order, model)
    scores_raw = value.get('scores') if isinstance(value.get('scores'), dict) else {}
    scores: dict[str, int] = {}
    for criterion in CRITERIA:
        try:
            score = int(scores_raw.get(criterion))
        except (TypeError, ValueError):
            return Verdict(INVALID, {}, f'scores.{criterion} 非整数', False, order, model)
        if not 1 <= score <= 5:
            return Verdict(INVALID, {}, f'scores.{criterion} 越界', False, order, model)
        scores[criterion] = score
    reasons = value.get('reasons') if isinstance(value.get('reasons'), dict) else {}
    reason = str(reasons.get(winner.lower(), '') or value.get('reason', '')).strip()[:600]
    return Verdict(winner, scores, reason, True, order, model)


def resolve_order(verdict: Verdict, *, order: str) -> str:
    """Map a position-relative winner back to candidate A/B identities."""
    if not verdict.valid or verdict.winner == TIE:
        return TIE if verdict.valid else INVALID
    if order == 'AB':
        return verdict.winner
    return WINNER_B if verdict.winner == WINNER_A else WINNER_A


def aggregate(pairs: Iterable[tuple[str, list[Verdict]]],
              generator_models: dict[str, str]) -> dict[str, Any]:
    """Aggregate position-swapped, multi-model verdicts into a proxy decision.

    Rules (all deterministic):
    - a judge model may not judge a candidate it generated (self-enhancement);
    - each judge must return the SAME resolved winner in AB and BA orders;
      otherwise that judge is marked position_inconsistent and discarded;
    - only verdicts from >= 2 distinct judge models that agree are counted;
    - if the remaining judges do not reach >= 2/3 agreement, abstain.
    """
    by_id: dict[str, list[Verdict]] = {key: list(items) for key, items in pairs}
    valid_judges: dict[str, str] = {}
    rejected: list[dict[str, Any]] = []
    for model, verdicts in by_id.items():
        if model == generator_models.get('A') or model == generator_models.get('B'):
            rejected.append({'model': model, 'reason': 'self_enhancement_guard'})
            continue
        resolved: dict[str, str] = {}
        for verdict in verdicts:
            if verdict.valid:
                resolved[verdict.order] = resolve_order(verdict, order=verdict.order)
        if not (resolved.get('AB') and resolved.get('BA')):
            rejected.append({'model': model, 'reason': 'invalid_or_incomplete_verdicts'})
            continue
        if resolved['AB'] != resolved['BA'] or resolved['AB'] in (TIE, INVALID):
            rejected.append({'model': model, 'reason': 'position_inconsistent'})
            continue
        valid_judges[model] = resolved['AB']
    counts = {winner: sum(1 for value in valid_judges.values() if value == winner)
              for winner in (WINNER_A, WINNER_B)}
    total = len(valid_judges)
    winner = max(counts, key=lambda key: counts[key]) if total else INVALID
    agreed = counts[winner] >= 2 and counts[winner] / total >= 2 / 3 if total else False
    decision = winner if agreed else 'abstain'
    return {
        'decision': decision,
        'proxy_only': True,
        'valid_judges': valid_judges,
        'rejected_judges': rejected,
        'counts': counts,
        'agreement_ratio': counts[winner] / total if total else None,
        'authorization': {
            'approved': False, 'published': False,
            'production_config_modified': False, 'production_default': 'V3',
        },
    }


def judge_pair(client: JudgeClient, a: Candidate, b: Candidate, *,
               models: list[str], max_tokens: int = 900,
               session: str = 'ops-judge') -> dict[str, Any]:
    """Run every model in both orders; returns raw verdicts and aggregate."""
    if len(models) < 2:
        raise ValueError('至少需要两个不同评审模型')
    if len(set(models)) != len(models):
        raise ValueError('评审模型不能重复')
    pairs: list[tuple[str, list[Verdict]]] = []
    audited: list[dict[str, Any]] = []
    for model in models:
        verdicts: list[Verdict] = []
        for order in ('AB', 'BA'):
            prompt, meta = build_prompt(a, b, order=order)
            response = client.complete(
                prompt, model=model, max_tokens=max_tokens,
                event_id=a.candidate_id, session=session)
            verdict = parse_verdict(response.get('content', ''), order=order, model=model)
            verdicts.append(verdict)
            audited.append({
                'model': model, 'order': order, 'winner': verdict.winner,
                'valid': verdict.valid, 'scores': verdict.scores,
                'reason': verdict.reason,
                'length_neutral': meta,
                'prompt_sha256': hashlib.sha256(prompt.encode('utf-8')).hexdigest(),
            })
        pairs.append((model, verdicts))
    result = aggregate(pairs, generator_models={
        'A': a.generator_model, 'B': b.generator_model})
    result.update({
        'schema': SCHEMA,
        'candidates': {
            'A': {'candidate_id': a.candidate_id,
                  'generator_model': a.generator_model,
                  'text_sha256': text_sha256(a.text)},
            'B': {'candidate_id': b.candidate_id,
                  'generator_model': b.generator_model,
                  'text_sha256': text_sha256(b.text)},
        },
        'audited_verdicts': audited,
        'note': ('LLM 评审是代理信号，不是事实核验、人工批准、发布授权或生产晋升。'
                 '短帖正文限制、长度截断与位置交换均已在提示与聚合层控制。'),
    })
    return result
