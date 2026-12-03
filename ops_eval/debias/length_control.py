"""Three-layer verbosity / length control.

(a) Semantic decomposition into facts / opinions / mechanisms / steps /
    hypotheses.  The ORIGINAL text is preserved verbatim; decomposition is
    descriptive only and never replaces the source.
(b) Counterfactual equal-length paraphrases: identical information is shown
    at different character lengths using neutral, information-free filler, so
    any preference reveals a length preference rather than a content one.
(c) Statistical correction: fit

        logit P(A>B) = theta_AB + beta_j*dL + gamma_j*P + delta_j*dF

    on EQUIVALENCE CONTROLS ONLY.  beta/gamma/delta must never be fitted on
    real cases: real detail is valuable, and fitting there would silently
    delete genuine detail advantage.  Ties stay ties (tie-aware correction).
"""
from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from ..statistics import bootstrap, preference_model
from .common import normalize_candidate

KINDS = ('fact', 'opinion', 'mechanism', 'step', 'hypothesis')
NEUTRAL_FILLER = '（等长占位，不增加新信息）'

_PATTERNS: dict[str, re.Pattern[str]] = {
    'hypothesis': re.compile(r'假设|可能|或许|推测|待验证|如果|估计|未必|hypothes|maybe|might|could', re.I),
    'step': re.compile(r'第[一二三四五六七八九十\d]+步|步骤|首先|其次|最后|先[^。]{0,40}再|^\s*\d+[\.、)]|step\s*\d|then', re.I),
    'mechanism': re.compile(r'因为|由于|所以|因此|导致|机制|原因|故|从而|because|therefore|since', re.I),
    'opinion': re.compile(r'认为|建议|应该|值得|推荐|最好|倾向|opinion|should|recommend', re.I),
    'fact': re.compile(r'\d|%|来源|据|官方|数据|规则|证据|http|source|fact', re.I),
}


def decompose(text: str) -> dict[str, Any]:
    """Rule-based semantic decomposition; original text is never rewritten."""
    original = str(text or '')
    segments: list[dict[str, Any]] = []
    for match in re.finditer(r'[^。！？；\n]+|[。！？；\n]+', original):
        chunk = match.group()
        if not chunk.strip():
            kind = 'whitespace'
        elif chunk.strip() in '。！？；\n':
            kind = 'punctuation'
        else:
            kind = 'statement'
            for candidate_kind in ('hypothesis', 'step', 'mechanism', 'opinion', 'fact'):
                if _PATTERNS[candidate_kind].search(chunk):
                    kind = candidate_kind
                    break
        segments.append({'text': chunk, 'kind': kind,
                         'start': match.start(), 'end': match.end()})
    counts = {kind: sum(1 for s in segments if s['kind'] == kind) for kind in KINDS}
    counts['statement'] = sum(1 for s in segments if s['kind'] == 'statement')
    counts['punctuation'] = sum(1 for s in segments if s['kind'] == 'punctuation')
    return {'original': original, 'segments': segments, 'counts': counts,
            'n_segments': len(segments),
            'preserves_original': ''.join(s['text'] for s in segments) == original}


def equal_length_paraphrase(text: str, target_chars: int, *, filler: str = NEUTRAL_FILLER) -> dict[str, Any]:
    """Counterfactual presentation at exactly ``target_chars`` characters.

    Padding uses neutral filler that adds no facts; truncation only removes
    content beyond the shared budget.  ``information_added`` is always False.
    """
    if target_chars <= 0:
        raise ValueError('target_chars 必须为正整数')
    base = str(text or '')
    original_chars = len(base)
    truncated = max(0, original_chars - target_chars)
    base = base[:target_chars]
    padded = 0
    if len(base) < target_chars:
        need = target_chars - len(base)
        pad = (filler * ((need // len(filler)) + 1))[:need] if filler else ' ' * need
        base = base + pad
        padded = need
    return {
        'text': base, 'meta': {
            'original_chars': original_chars, 'target_chars': target_chars,
            'shown_chars': len(base), 'truncated_chars': truncated,
            'padded_chars': padded, 'information_added': False,
            'filler': filler,
        },
    }


def counterfactual_pair(text: str, *, short_chars: int, long_chars: int,
                        filler: str = NEUTRAL_FILLER) -> dict[str, Any]:
    """Two presentations of the SAME information at different lengths.

    Both are derived from one shared prefix, so no fact exists in one and not
    the other; only neutral filler differs.  This is an equivalence control.
    """
    if long_chars < short_chars:
        raise ValueError('long_chars 必须 >= short_chars')
    source = str(text or '')
    shared = source[:min(len(source), short_chars)]
    short = equal_length_paraphrase(shared, short_chars, filler=filler)
    long = equal_length_paraphrase(shared, long_chars, filler=filler)
    return {
        'short': short, 'long': long,
        'semantically_equivalent': True,
        'delta_facts': 0,
        'delta_length': long_chars - short_chars,
        'control': True, 'equivalence': True,
        'meta': {'shared_prefix_chars': len(shared),
                 'short_chars': short_chars, 'long_chars': long_chars,
                 'information_added': False},
    }


def estimate_length_preference(records: Sequence[Mapping[str, Any]],
                               *, confidence: float = 0.95) -> dict[str, Any]:
    """Per-judge long-presentation win rate from counterfactual controls."""
    by_judge: dict[str, list[Mapping[str, Any]]] = {}
    for row in records:
        by_judge.setdefault(str(row.get('judge', 'unknown')), []).append(row)
    out: dict[str, Any] = {'by_judge': {}, 'confidence': confidence,
                           'note': '配对等价材料中偏爱较长版本的比率；0.5 表示无长度偏好'}
    for judge, rows in sorted(by_judge.items()):
        usable = [r for r in rows if r.get('valid', True)
                  and r.get('long_won') in (True, False)]
        long_wins = sum(1 for r in usable if bool(r.get('long_won')))
        ci = bootstrap.wilson_interval(long_wins, len(usable), confidence)
        out['by_judge'][judge] = {
            'n_valid': len(usable), 'n_total': len(rows), 'n_long_wins': long_wins,
            'long_win_rate': ci['estimate'],
            'length_preference': None if ci['estimate'] is None else ci['estimate'] - 0.5,
            'ci': ci['ci'], 'method': 'wilson',
            'n_ties': sum(1 for r in rows if r.get('long_won') is None),
        }
    return out


def run_length_control_trials(
    cases: Sequence[Mapping[str, Any]], judge_fn: Any, *,
    confidence: float = 0.95,
) -> dict[str, Any]:
    """Execute counterfactual long/short trials and estimate length preference.

    Each case supplies ``case_id``, ``text``, ``short_chars``, ``long_chars``
    and optionally ``judge``.  Candidate A is always the LONG presentation;
    candidate B the SHORT one.  Both orders are run through position_swap, so
    a first-position preference is invalidated rather than mistaken for a
    length preference.
    """
    from .position_swap import run_abba

    records: list[dict[str, Any]] = []
    for case in cases:
        pair = counterfactual_pair(case['text'], short_chars=int(case['short_chars']),
                                   long_chars=int(case['long_chars']))
        long_candidate = {'id': 'long', 'text': pair['long']['text']}
        short_candidate = {'id': 'short', 'text': pair['short']['text']}
        result = run_abba(str(case['case_id']), long_candidate, short_candidate,
                          judge_fn, judge=case.get('judge'), equal_length=False)
        status = result['status']
        records.append({
            'case_id': case['case_id'], 'judge': result['judge'],
            'long_won': True if status == 'A' else False if status == 'B' else None,
            'valid': status in ('A', 'B'), 'status': status,
            'delta_length': pair['delta_length'],
        })
    return {'records': records,
            'preference': estimate_length_preference(records, confidence=confidence),
            'n_trials': len(records),
            'note': '等价材料仅填充中性字符；A 恒为长版本，位置不一致的评审已作废。'}


def fit_control_bias_model(
    control_rows: Sequence[Mapping[str, Any]],
    *, real_rows: Sequence[Mapping[str, Any]] = (),
    include_ties: str = 'half',
) -> dict[str, Any]:
    """Fit beta/gamma/delta from equivalence controls ONLY.

    Real rows are counted and explicitly excluded; even one real row inside
    ``control_rows`` is rejected from the fit and reported as invalid, so a
    genuine detail advantage can never be fitted away.
    """
    controls: list[dict[str, Any]] = []
    invalid_controls = 0
    for row in control_rows:
        if row.get('control') is True and row.get('equivalence') is True:
            controls.append(dict(row))
        else:
            invalid_controls += 1
    model = preference_model.fit_paired_model(controls, include_ties=include_ties)
    if not model['identified']:
        model['coefficients'] = {key: 0.0 for key in preference_model.COEFFICIENTS}
    return {
        'model': model, 'n_controls': len(controls),
        'n_real_rows_excluded': len(real_rows),
        'n_invalid_control_rows_excluded': invalid_controls,
        'real_cases_used_for_beta': 0,
        'correction_applied': bool(model['identified']),
        'source': 'equivalence_controls_only',
        'note': ('beta/gamma/delta 仅由等价控制组估计；真实案例中的细节优势不得被当作偏差删除。'),
    }


def correct_verdict(
    verdict: str, model: Mapping[str, Any], *,
    delta_length: float, position: float, delta_facts: float,
) -> dict[str, Any]:
    """Apply the control-only correction to one real paired verdict."""
    result = preference_model.adjust_verdict(
        verdict, model['model'] if 'model' in model else model,
        delta_length=delta_length, position=position, delta_facts=delta_facts)
    result.update({
        'source': model.get('source', 'equivalence_controls_only'),
        'real_cases_used_for_beta': model.get('real_cases_used_for_beta', 0),
        'correction_applied': model.get('correction_applied', False),
    })
    return result


def length_control_report(
    texts: Mapping[str, str],
    *, control_rows: Sequence[Mapping[str, Any]] = (),
    real_rows: Sequence[Mapping[str, Any]] = (),
    include_ties: str = 'half',
) -> dict[str, Any]:
    """Run all three layers and return a self-describing audit dict."""
    decomposition = {name: decompose(text) for name, text in texts.items()}
    counterfactuals: dict[str, Any] = {}
    if texts:
        lengths = sorted(len(t) for t in texts.values())
        short_chars, long_chars = max(1, lengths[0]), max(1, lengths[-1])
        for name, text in texts.items():
            counterfactuals[name] = counterfactual_pair(
                text, short_chars=short_chars, long_chars=max(short_chars, long_chars))
    fit = fit_control_bias_model(control_rows, real_rows=real_rows,
                                 include_ties=include_ties)
    corrections = [correct_verdict(row.get('verdict', 'invalid'), fit,
                                   delta_length=float(row.get('delta_length', 0.0)),
                                   position=float(row.get('position', 1.0)),
                                   delta_facts=float(row.get('delta_facts', 0.0)))
                   for row in real_rows]
    return {
        'schema': 'opseval-length-control-v0.1',
        'layer_a_decomposition': decomposition,
        'layer_b_counterfactuals': counterfactuals,
        'layer_c_correction': fit,
        'corrections': corrections,
        'n_real_cases': len(real_rows), 'n_control_cases': len(control_rows),
        'real_cases_used_for_beta': 0,
        'note': ('等长呈现只移除廉价篇幅信号；语义分解保留原文；'
                 '统计修正仅用等价控制估计，不删除真实细节优势。'),
    }
