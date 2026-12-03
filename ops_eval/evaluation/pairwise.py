"""Pairwise comparison with position swap and an independent business line.

A relative preference between two inadequate deliverables is NOT a pass.  The
winner must also satisfy its own pointwise business qualification.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from .common import PROXY_NOTE, proxy_authorization

SCHEMA = 'opseval-pairwise-v0.1'
WINNER_A, WINNER_B, TIE, ABSTAIN = 'A', 'B', 'tie', 'abstain'


def _resolve(verdict: str, order: str) -> str:
    """Map a position-relative verdict back to candidate identity A/B."""
    value = str(verdict or '').strip().lower()
    if value == 'tie':
        return TIE
    if value not in ('a', 'b'):
        return 'invalid'
    if order == 'AB':
        return WINNER_A if value == 'a' else WINNER_B
    if order == 'BA':  # first position is candidate B
        return WINNER_B if value == 'a' else WINNER_A
    return 'invalid'


def compare(a: Any, b: Any, *, judgments: Sequence[Any] = (),
            pointwise_a: Any = None, pointwise_b: Any = None,
            generator_families: Mapping[str, str] | None = None,
            min_agreement: float = 2.0 / 3.0) -> dict[str, Any]:
    generator_families = dict(generator_families or {})
    generator_families.setdefault(str(getattr(a, 'artifact_id', '')), str(getattr(a, 'generator_family', '') or ''))
    generator_families.setdefault(str(getattr(b, 'artifact_id', '')), str(getattr(b, 'generator_family', '') or ''))
    generators = {family for family in generator_families.values() if family}

    by_judge: dict[str, dict[str, str]] = {}
    rejected: list[dict[str, str]] = []
    for judgment in judgments:
        judge_id = str(getattr(judgment, 'judge_model', '') or 'unknown')
        family = str(getattr(judgment, 'judge_family', '') or 'unknown')
        if family and family in generators:
            rejected.append({'judge': judge_id, 'reason': 'self_preference_guard'})
            continue
        if not bool(getattr(judgment, 'valid', True)):
            rejected.append({'judge': judge_id, 'reason': 'invalid_or_failed_call'})
            continue
        order = str(getattr(judgment, 'order', '') or '')
        if order not in ('AB', 'BA'):
            rejected.append({'judge': judge_id, 'reason': 'missing_order'})
            continue
        resolved = _resolve(getattr(judgment, 'verdict', ''), order)
        if resolved in ('invalid', TIE):
            rejected.append({'judge': judge_id, 'reason': 'invalid_or_tie'})
            continue
        by_judge.setdefault(judge_id, {})[order] = resolved

    accepted: dict[str, str] = {}
    for judge_id, orders in by_judge.items():
        if orders.get('AB') and orders.get('BA') and orders['AB'] == orders['BA']:
            accepted[judge_id] = orders['AB']
        else:
            rejected.append({'judge': judge_id, 'reason': 'position_inconsistent'})

    counts = {WINNER_A: sum(1 for value in accepted.values() if value == WINNER_A),
              WINNER_B: sum(1 for value in accepted.values() if value == WINNER_B)}
    total = len(accepted)
    if total >= 2:
        winner = WINNER_A if counts[WINNER_A] >= counts[WINNER_B] else WINNER_B
        agreement = counts[winner] / total
        decision = winner if counts[winner] >= 2 and agreement >= min_agreement else ABSTAIN
    else:
        winner, agreement, decision = 'none', 0.0, ABSTAIN

    def _pw(value: Any) -> dict[str, Any]:
        as_dict = getattr(value, 'as_dict', None)
        if callable(as_dict):
            return dict(as_dict())
        return dict(value) if isinstance(value, Mapping) else {}

    pw_a, pw_b = _pw(pointwise_a), _pw(pointwise_b)
    winner_pw = pw_a if decision == WINNER_A else pw_b if decision == WINNER_B else {}
    winner_qualified = bool(winner_pw.get('business_qualified', False))
    both_bad = bool(pw_a) and bool(pw_b) and not pw_a.get('business_qualified') and not pw_b.get('business_qualified')
    passed = decision != ABSTAIN and winner_qualified

    return {
        'schema': SCHEMA,
        'artifacts': {'A': str(getattr(a, 'artifact_id', '')),
                      'B': str(getattr(b, 'artifact_id', ''))},
        'decision': decision,
        'agreement': round(agreement, 6),
        'valid_judges': accepted,
        'rejected_judges': rejected,
        'model_call_failures': [item for item in rejected
                                if item['reason'] == 'invalid_or_failed_call'],
        'position_swap_applied': True,
        'both_business_unqualified': both_bad,
        'winner_business_qualified': winner_qualified,
        'pass': passed,
        'note': ('相对胜出不等于验收通过；胜者仍须通过自身的 pointwise 业务线。'
                 '两只不合格交付之间的胜出不构成 pass。' + PROXY_NOTE),
        'proxy_only': True,
        'authorization': proxy_authorization(),
    }
