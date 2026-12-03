"""Evidence-verified one-veto rules.

A judge may NOMINATE a veto candidate; a nomination is never a veto by
itself.  Confirmation requires:
  1. a locatable evidence item that resolves in the evidence ledger and is
     verified against the exact veto code, AND
  2. either >=2 independent model families nominating the same code with such
     evidence, or a deterministic objective confirmation marker in the ledger.

Confirmed vetoes are never averaged into a score and cannot be compensated
by a high score: acceptance becomes BLOCKED while the numeric score remains
as a diagnostic only.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from ops_eval.rubrics.anchors import VETO_CODES, VETO_DIMENSIONS, VETO_POLICY
from ops_eval.schemas import BLOCKED, ACCEPT, REJECT, REVISE

from ._common import canonical_text, read_config_section

MIN_INDEPENDENT_FAMILIES_FOR_VETO = 2
DEFAULT_MIN_FAMILIES = MIN_INDEPENDENT_FAMILIES_FOR_VETO


@dataclass(frozen=True)
class VetoCandidate:
    code: str
    evidence_ref: str
    judge_model: str = ''
    judge_family: str = ''
    role: str = ''
    quote: str = ''
    evidence_id: str = ''  # key into the ledger; defaults to evidence_ref


@dataclass(frozen=True)
class VetoDecision:
    code: str
    confirmed: bool
    basis: str  # corroborated | objective_ledger | unverified_suspicion
    families: tuple[str, ...]
    evidence_ids: tuple[str, ...]
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            'code': self.code, 'confirmed': self.confirmed, 'basis': self.basis,
            'families': list(self.families), 'evidence_ids': list(self.evidence_ids),
            'reason': self.reason,
        }


def _ledger_entry(candidate: VetoCandidate,
                  ledger: Mapping[str, Mapping[str, Any]]) -> dict[str, Any] | None:
    key = candidate.evidence_id or candidate.evidence_ref
    entry = ledger.get(key)
    return dict(entry) if isinstance(entry, Mapping) else None


def evidence_verified(candidate: VetoCandidate,
                      ledger: Mapping[str, Mapping[str, Any]]) -> bool:
    """Deterministic check: verified evidence that actually supports this code."""
    if candidate.code not in VETO_CODES:
        return False
    if not canonical_text(candidate.evidence_ref):
        return False
    entry = _ledger_entry(candidate, ledger)
    if not entry or entry.get('verified') is not True:
        return False
    supports = entry.get('supports_codes')
    if supports is not None:
        codes = set(supports) if isinstance(supports, (list, tuple, set)) else {supports}
        if candidate.code not in codes and 'any' not in codes:
            return False
    else:
        entry_code = entry.get('code')
        if entry_code not in (None, candidate.code, 'any'):
            return False
    quote = canonical_text(entry.get('quote'))
    if quote and canonical_text(candidate.quote) not in quote:
        return False
    return True


def confirm_vetoes(candidates: Iterable[VetoCandidate],
                   ledger: Mapping[str, Mapping[str, Any]], *,
                   min_families: int = DEFAULT_MIN_FAMILIES) -> list[VetoDecision]:
    by_code: dict[str, list[VetoCandidate]] = {}
    for candidate in candidates:
        by_code.setdefault(candidate.code, []).append(candidate)

    decisions: list[VetoDecision] = []
    for code in sorted(by_code):
        group = by_code[code]
        eligible = [c for c in group if evidence_verified(c, ledger)]
        families = tuple(sorted({c.judge_family for c in eligible if c.judge_family}))
        evidence_ids = tuple(sorted({c.evidence_id or c.evidence_ref for c in eligible}))
        objective = any(
            (_ledger_entry(c, ledger) or {}).get('objective_confirmation') is True
            for c in eligible
        )
        if len(families) >= min_families:
            decisions.append(VetoDecision(
                code, True, 'corroborated', families, evidence_ids,
                f'{code}: {len(families)} 个独立家族以已核验证据共同提名'))
        elif objective and eligible:
            decisions.append(VetoDecision(
                code, True, 'objective_ledger', families, evidence_ids,
                f'{code}: 证据账本确定性确认（非单一评审怀疑）'))
        else:
            suspicion_only = len(eligible) == 0 and len(group) == 1
            decisions.append(VetoDecision(
                code, False,
                'unverified_suspicion' if suspicion_only else 'insufficient_corroboration',
                families, evidence_ids,
                f'{code}: 证据未核验或独立家族不足，不构成否决'))
    return decisions


def confirmed_codes(decisions: Iterable[VetoDecision]) -> tuple[str, ...]:
    return tuple(sorted(d.code for d in decisions if d.confirmed))


def apply_veto(status: str, score: float | None,
               decisions: Iterable[VetoDecision]) -> dict[str, Any]:
    """One-veto override: status becomes BLOCKED, numeric score is untouched."""
    codes = confirmed_codes(decisions)
    return {
        'status': BLOCKED if codes else status,
        'score': score,
        'vetoes': codes,
        'veto_applied': bool(codes),
        'note': ('一票否决生效；分数仅作诊断，不参与放行。'
                 if codes else '无已核验否决。'),
    }


def decide_acceptance(artifact_id: str, score: float | None,
                      decisions: Iterable[VetoDecision], *,
                      accept_score: int | None = None,
                      revise_score: int | None = None) -> dict[str, Any]:
    """Final proxy acceptance decision using frozen config thresholds."""
    cfg = read_config_section('acceptance')
    accept = accept_score if accept_score is not None else int(cfg.get('accept_score', 85))
    revise = revise_score if revise_score is not None else int(cfg.get('revise_score', 70))
    result = apply_veto(REVISE, score, decisions)
    if not result['veto_applied']:
        if score is None:
            result['status'] = 'ABSTAIN'
        elif score >= accept:
            result['status'] = ACCEPT
        elif score < revise:
            result['status'] = REJECT
    result['artifact_id'] = artifact_id
    result['thresholds'] = {'accept_score': accept, 'revise_score': revise}
    result['proxy_only'] = True
    result['authorization'] = {'approved': False, 'published': False,
                               'production_config_modified': False}
    return result


def veto_catalogue() -> tuple[dict[str, Any], ...]:
    return VETO_DIMENSIONS


__all__ = [
    'VETO_CODES', 'VETO_POLICY', 'VetoCandidate', 'VetoDecision',
    'evidence_verified', 'confirm_vetoes', 'confirmed_codes', 'apply_veto',
    'decide_acceptance', 'veto_catalogue',
    'MIN_INDEPENDENT_FAMILIES_FOR_VETO',
]
