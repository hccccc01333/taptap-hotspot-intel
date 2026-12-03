"""Final arbitration decision with a hard two-round ceiling.

Each dispute is examined against the evidence behind it — verified facts
first, then genuinely independent cross-family review with balanced pro/con
arguments.  Majority agreement alone never resolves a dispute.  Unresolved
disputes stay unresolved; no decision is ever forced.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from ..evaluation.common import PROXY_NOTE, cfg, finite_float, load_config, proxy_authorization

SCHEMA = 'opseval-final-decision-v0.1'
MIN_INDEPENDENT_FAMILIES = 2
VERIFIED_CONFIDENCE = 0.8
REVIEW_CONFIDENCE = 0.55


def _row(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    as_dict = getattr(value, 'as_dict', None)
    return dict(as_dict()) if callable(as_dict) else {}


def _disputes(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, Mapping):
        return [dict(_row(item)) for item in (value.get('disputes') or [])]
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [dict(_row(item)) for item in value]
    return []


def _index(value: Any, key: str = 'dispute_id') -> dict[str, list[dict[str, Any]]]:
    if isinstance(value, Mapping) and key in value:
        value = [value]
    if isinstance(value, Mapping):
        return {str(name): [dict(_row(row)) for row in rows]
                for name, rows in value.items()}
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        result: dict[str, list[dict[str, Any]]] = {}
        for row in value:
            item = dict(_row(row))
            result.setdefault(str(item.get(key) or 'global'), []).append(item)
        return result
    return {}


def finalize(disputes: Any, *, research: Any = None,
             arguments: Any = None, reviews: Any = None,
             config: Mapping[str, Any] | None = None) -> dict[str, Any]:
    config = config if config is not None else load_config()
    arb_cfg = config.get('arbitration') if isinstance(config, Mapping) else {}
    max_rounds = max(1, int(finite_float(cfg(arb_cfg, 'max_rounds', 2), 2)))
    force_requested = bool(cfg(arb_cfg, 'force_decision', False))

    research = _row(research)
    by_dispute = research.get('verified_by_dispute') or {}
    if not isinstance(by_dispute, Mapping):
        by_dispute = {}
    verified_flat = [dict(_row(item)) for item in (research.get('verified_facts') or [])]
    args_index = _index(arguments)
    review_index = _index(reviews)

    outcomes: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    round_violations: list[dict[str, Any]] = []
    used_rounds: list[int] = []
    for dispute in _disputes(disputes):
        did = str(dispute.get('dispute_id') or 'global')
        facts = [dict(_row(item)) for item in (by_dispute.get(did) or [])]
        if not facts:
            facts = [item for item in verified_flat if str(item.get('dispute_id') or '') == did]
        arg_rows = args_index.get(did, [])
        balanced = any(bool(row.get('balanced')) for row in arg_rows)
        eligible: list[dict[str, Any]] = []
        for row in review_index.get(did, []):
            round_no = int(finite_float(row.get('round', 0), 0))
            if round_no > max_rounds:
                round_violations.append({'dispute_id': did, 'round': round_no,
                                         'reason': 'exceeds_max_rounds'})
                continue
            if (bool(row.get('valid')) and bool(row.get('independent'))
                    and str(row.get('verdict') or 'unresolved') != 'unresolved'):
                eligible.append(row)
                used_rounds.append(round_no)
        families = {str(row.get('family') or '') for row in eligible if row.get('family')}
        verdicts = {str(row.get('verdict')) for row in eligible}
        one_verdict = len(verdicts) == 1
        basis = 'none'
        resolved = False
        confidence = 0.0
        if facts:
            resolved, basis, confidence = True, 'verified_facts', VERIFIED_CONFIDENCE
        elif (len(families) >= MIN_INDEPENDENT_FAMILIES and one_verdict and balanced):
            resolved, basis, confidence = True, 'independent_cross_family_review_plus_balanced_arguments', REVIEW_CONFIDENCE
        outcome = {
            'dispute_id': did, 'topic': dispute.get('topic'),
            'critical': bool(dispute.get('critical')),
            'severity': str(dispute.get('severity') or 'minor'),
            'resolved': resolved, 'basis': basis,
            'confidence': round(confidence, 6),
            'evidence_count': len(facts),
            'independent_reviewers': sorted(families),
            'verdicts': sorted(verdicts),
            'arguments_balanced': balanced,
            'reason': ('已核验事实支持' if resolved and basis == 'verified_facts' else
                       '跨家族独立复核且正反论证齐备' if resolved else
                       '证据不足：未获逐字核验事实，或独立复核不足两家族/正反论证不齐'),
        }
        outcomes.append(outcome)
        if not resolved:
            unresolved.append(dict(outcome))

    total = len(outcomes)
    resolved_count = total - len(unresolved)
    if not total:
        status = 'resolved'
    elif not unresolved:
        status = 'resolved'
    elif resolved_count:
        status = 'partial'
    else:
        status = 'unresolved'
    confidences = [item['confidence'] for item in outcomes if item['resolved']]
    overall_confidence = (sum(confidences) / len(confidences) if confidences else 0.0)
    if unresolved:
        overall_confidence = min(overall_confidence, 0.4)
    note = '争议未解决时保持未解决状态，不依据多数票强行裁决。' + PROXY_NOTE
    if force_requested:
        note = '配置请求 force_decision=true，已被拒绝：本层永不强制裁决。' + note

    return {
        'schema': SCHEMA,
        'status': status,
        'rounds_used': max(used_rounds) if used_rounds else 0,
        'max_rounds': max_rounds,
        'round_violations': round_violations,
        'outcomes': outcomes,
        'unresolved': unresolved,
        'resolved_count': resolved_count,
        'dispute_count': total,
        'confidence': round(overall_confidence, 6),
        'forced': False,
        'force_decision_requested': force_requested,
        'model_call_failures': list(research.get('fetch_failures') or []),
        'disagreement': [str(item.get('dispute_id') or '') for item in unresolved],
        'agreement_is_probability': False,
        'objective_probability': None,
        'proxy_only': True,
        'authorization': proxy_authorization(),
        'note': note,
    }
