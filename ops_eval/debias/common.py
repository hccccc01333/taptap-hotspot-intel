"""Shared, dependency-free primitives for the debias layer.

The judge is always injected as ``judge_fn(prompt, meta) -> mapping``; this
module only builds blind prompts, anonymizes identity markers, normalizes
recorded judgments, and maps position-relative winners back to identities.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any, Mapping

SCHEMA = 'opseval-debias-v0.1'
CRITERIA = ('fact_support', 'unknown_disclosure', 'risk_discipline',
            'taptap_fit', 'data_honesty')
VALID_VERDICTS = ('A', 'B', 'tie', 'invalid', 'abstain')
MIN_IDENTITY_TOKEN_LEN = 3
ANONYMITY_PLACEHOLDER = '[候选]'


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def canonical(text: Any) -> str:
    return re.sub(r'\s+', ' ', str(text or '')).strip()


def normalize_candidate(candidate: Any) -> dict[str, str]:
    """Accept a dict or an object with candidate attributes."""
    def get(*names: str, default: str = '') -> str:
        if isinstance(candidate, Mapping):
            for name in names:
                if candidate.get(name) is not None:
                    return str(candidate[name])
            return default
        for name in names:
            if hasattr(candidate, name) and getattr(candidate, name) is not None:
                return str(getattr(candidate, name))
        return default
    return {
        'id': get('id', 'candidate_id', 'artifact_id'),
        'text': get('text', 'content'),
        'model': get('model', 'generator_model', 'judge_model'),
        'family': get('family', 'generator_family', 'model_family'),
        'author': get('author', 'author_id', 'creator'),
    }


def identity_tokens(candidate: Any, *, min_len: int = MIN_IDENTITY_TOKEN_LEN) -> list[str]:
    """Every identity marker that must never appear in a blind prompt."""
    c = normalize_candidate(candidate)
    raw = [c['id'], c['model'], c['family'], c['author']]
    tokens: list[str] = []
    for item in raw:
        if not item:
            continue
        variants = {item, item.split('/')[-1], re.sub(r'[@#][^@#\s]+$', '', item)}
        for token in variants:
            if len(token) >= min_len and token not in tokens:
                tokens.append(token)
    return sorted(tokens, key=len, reverse=True)


def strip_identity(
    text: str, tokens: Sequence[str],
    *, replacement: str = ANONYMITY_PLACEHOLDER, min_len: int = MIN_IDENTITY_TOKEN_LEN,
) -> dict[str, Any]:
    """Strip candidate id / model / author / family strings from text.

    Short tokens (e.g. candidate 'A') are skipped deliberately: removing a
    single letter would corrupt normal prose.  The skipped list is reported
    so the caller can assert that no usable identity leaked.
    """
    cleaned = str(text or '')
    stripped: list[str] = []
    skipped: list[str] = []
    for token in sorted(set(tokens), key=len, reverse=True):
        if len(token) < min_len:
            skipped.append(token)
            continue
        pattern = re.compile(re.escape(token), re.IGNORECASE)
        cleaned, count = pattern.subn(replacement, cleaned)
        if count:
            stripped.append(token)
    return {'text': cleaned, 'tokens': list(tokens), 'stripped': stripped,
            'skipped_short_tokens': skipped}


def verify_anonymity(prompt: str, candidates: Sequence[Any]) -> dict[str, Any]:
    lowered = str(prompt or '').lower()
    leaked: list[str] = []
    for candidate in candidates:
        for token in identity_tokens(candidate):
            if token.lower() in lowered:
                leaked.append(token)
    return {'clean': not leaked, 'leaked_tokens': sorted(set(leaked))}


def equalize_length(text_a: str, text_b: str, *, budget: int | None = None) -> dict[str, Any]:
    """Truncate both texts to the shorter length (never pad with new facts)."""
    a, b = canonical(text_a), canonical(text_b)
    limit = min(len(a), len(b), budget or min(len(a), len(b)))
    return {'a': a[:limit], 'b': b[:limit],
            'meta': {'a_chars': len(a), 'b_chars': len(b), 'shown_chars': limit,
                     'equalized': len(a) != len(b) or (budget is not None and len(a) > budget)}}


def build_pair_prompt(
    a: Any, b: Any, *,
    order: str = 'AB',
    style: str = 'plain',
    rubric: str | None = None,
    equal_length: bool = True,
    anonymize: bool = True,
    extra_labels: Mapping[str, str] | None = None,
) -> tuple[str, dict[str, Any]]:
    """Build a blind pair prompt; candidates are labelled by POSITION only.

    'A' always means the first shown text and 'B' the second.  The caller runs
    both AB and BA and maps winners back with ``resolve_identity``.  Identity
    markers are stripped from both the text and the mechanical metrics.
    """
    if order not in ('AB', 'BA'):
        raise ValueError('order 必须是 AB 或 BA')
    ca = normalize_candidate(a)
    cb = normalize_candidate(b)
    left, right = (ca, cb) if order == 'AB' else (cb, ca)
    left_clean = strip_identity(left['text'], identity_tokens(left))['text'] if anonymize else left['text']
    right_clean = strip_identity(right['text'], identity_tokens(right))['text'] if anonymize else right['text']
    if equal_length:
        eq = equalize_length(left_clean, right_clean)
        left_text, right_text = eq['a'], eq['b']
        len_meta = eq['meta']
    else:
        left_text, right_text = canonical(left_clean), canonical(right_clean)
        len_meta = {'a_chars': len(left_text), 'b_chars': len(right_text),
                    'shown_chars': None, 'equalized': False}
    rubric_text = rubric or (
        '只依据给定材料判断哪份更适合 TapTap 社区运营阅读；不因篇幅、标题或'
        '看上去专业而加分。按 fact_support / unknown_disclosure / risk_discipline / '
        'taptap_fit / data_honesty 五项逐项给 1-5 分并各附一句基于材料的理由。'
        '最后只输出合法 JSON：{"scores":{...},"reasons":{...},"winner":"A|B|tie"}，'
        'A 指第一份材料，B 指第二份材料，不要 Markdown 代码围栏。')
    labels = dict(extra_labels or {})
    payload = {
        'criteria': list(CRITERIA),
        'style': style,
        'A': {'text': left_text, 'label': labels.get('A', '候选甲')},
        'B': {'text': right_text, 'label': labels.get('B', '候选乙')},
        'instruction': 'A 是上面的第一份材料，B 是第二份；忽略长度差异，只依据材料本身。',
    }
    import json
    prompt = rubric_text + '\n\n' + json.dumps(payload, ensure_ascii=False, sort_keys=True)
    meta = {
        'order': order, 'style': style, 'rubric_sha256': sha256(rubric_text),
        'prompt_sha256': sha256(prompt), 'anonymized': anonymize,
        'left_is': 'A', 'right_is': 'B',
        'left_id': left['id'], 'right_id': right['id'],
        'length': len_meta, 'leaked_tokens': [],
        'extra_labels': dict(labels),
    }
    if anonymize:
        meta['leaked_tokens'] = verify_anonymity(prompt, [ca, cb])['leaked_tokens']
    return prompt, meta


def normalize_judgment(raw: Any, *, order: str | None = None,
                       judge: str | None = None) -> dict[str, Any]:
    """Normalize a recorded/stub judgment into the debias contract."""
    if isinstance(raw, Mapping):
        data = dict(raw)
    else:
        data = {name: getattr(raw, name) for name in
                ('verdict', 'winner', 'valid', 'scores', 'order', 'judge',
                 'judge_model', 'reason') if hasattr(raw, name)}
    verdict = str(data.get('verdict', data.get('winner', 'invalid')) or 'invalid').strip().lower()
    verdict = {'a': 'A', 'b': 'B', 'tie': 'tie', 'invalid': 'invalid',
               'abstain': 'abstain'}.get(verdict, 'invalid')
    valid = bool(data.get('valid', True)) and verdict in ('A', 'B', 'tie')
    scores = data.get('scores') or {}
    scores = {str(k): float(v) for k, v in dict(scores).items()
              if isinstance(v, (int, float))}
    out = {k: v for k, v in data.items() if k not in ('verdict', 'winner', 'valid')}
    out.update({'verdict': verdict, 'valid': valid, 'scores': scores,
                'order': order or data.get('order'),
                'judge': judge or data.get('judge') or data.get('judge_model') or 'unknown'})
    return out


def resolve_identity(verdict: str, order: str) -> str:
    """Map a position-relative winner (A=first, B=second) to candidate identity."""
    verdict = str(verdict).strip().lower()
    if verdict not in ('a', 'b'):
        return 'tie' if verdict == 'tie' else 'invalid'
    if order not in ('AB', 'BA'):
        raise ValueError('order 必须是 AB 或 BA')
    if order == 'AB':
        return verdict.upper()
    return 'B' if verdict == 'a' else 'A'
