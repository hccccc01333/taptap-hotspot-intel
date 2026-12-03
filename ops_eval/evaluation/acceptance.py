"""Autonomous acceptance state machine.

    NOT_APPLICABLE -> BLOCKED -> ABSTAIN -> ACCEPT / REVISE / REJECT

The thresholds (85 / 70) are initial business parameters that still require
validation; they are read from config.yaml rather than hard-coded here.  Each
artifact is decided independently, so a rejected creative never voids a passed
intelligence output for the same hotspot.  The result is always a proxy signal
with approval, publication and production promotion disabled.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from ops_eval.schemas import (ABSTAIN, ACCEPT, ACCEPTANCE_STATES, BLOCKED,
                              NOT_APPLICABLE, REJECT, REVISE, AcceptanceResult)

from .common import (PROXY_NOTE, cfg, clamp, finite_float, load_config,
                     proxy_authorization)

SCHEMA = 'opseval-acceptance-v0.1'
MIN_CONSENSUS_FOR_ACCEPT = 0.7
MIN_VALID_JUDGES = 1
BLOCKED_CATEGORIES = frozenset({'factual', 'platform', 'risk', 'factual_major'})
MAJOR_SEVERITIES = frozenset({'major', 'critical', 'confirmed_major'})


@dataclass(frozen=True)
class AcceptanceDecision:
    result: AcceptanceResult
    authorization: dict[str, Any]
    evidence: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            'schema': SCHEMA,
            'result': self.result.as_dict(),
            'authorization': dict(self.authorization),
            'evidence': dict(self.evidence),
            **dict(self.authorization),
        }


def _row(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    as_dict = getattr(value, 'as_dict', None)
    return dict(as_dict()) if callable(as_dict) else {}


def decide(artifact: Any, *, aggregated: Any = None, pointwise: Any = None,
           factuality: Any = None, applicability: Any = None,
           arbitration: Any = None, confirmed_vetoes: Any = (),
           config: Mapping[str, Any] | None = None) -> AcceptanceDecision:
    config = config if config is not None else load_config()
    acc_cfg = config.get('acceptance') if isinstance(config, Mapping) else {}
    accept_at = finite_float(cfg(acc_cfg, 'accept_score', 85), 85.0)
    revise_at = finite_float(cfg(acc_cfg, 'revise_score', 70), 70.0)
    require_critical = bool(cfg(acc_cfg, 'require_critical_dimensions', True))
    veto_enabled = bool(cfg(acc_cfg, 'critical_issue_veto', True))
    fused, pw, fact, appl, arb = (_row(value) for value in
                                  (aggregated, pointwise, factuality, applicability, arbitration))
    score = finite_float(fused.get('score', pw.get('score')), 0.0)
    consensus = _row(fused.get('consensus') or pw.get('consensus'))
    judge_count = int(consensus.get('judge_count', 0) or 0)
    consensus_strength = finite_float(consensus.get('strength'), 0.0)
    reasons: list[str] = []
    status: str | None = None

    # 1. Applicability is a gate, never a score adjustment.
    if str(appl.get('status') or '') == NOT_APPLICABLE:
        status = NOT_APPLICABLE
        reasons.append('artifact_not_applicable_for_hotspot')

    # 2. Deterministic confirmed platform/factual/risk issues block outright.
    confirmed_major: list[str] = []
    for issue in fact.get('confirmed_issues') or []:
        issue = _row(issue)
        severity = str(issue.get('severity') or '').lower()
        category = str(issue.get('category') or '').lower()
        if severity in MAJOR_SEVERITIES and (category in BLOCKED_CATEGORIES or veto_enabled):
            confirmed_major.append(str(issue.get('code') or 'unspecified'))
    # Confirmed veto decisions produced by the evidence-verified veto layer
    # are accepted as an input but never averaged into the score.
    external_vetoes: list[str] = []
    veto_input = confirmed_vetoes if isinstance(confirmed_vetoes, (list, tuple)) else [confirmed_vetoes]
    for veto in veto_input:
        veto_row = _row(veto)
        if (veto_row.get('confirmed') is True or veto_row.get('veto_applied') is True
                or str(veto_row.get('basis') or '') in ('corroborated', 'objective_ledger')):
            external_vetoes.append(str(veto_row.get('code') or 'external_veto'))
    if status is None and (confirmed_major or external_vetoes):
        status = BLOCKED
        reasons.append('confirmed_major_factual_platform_or_risk_issue')

    # 3. Insufficient evidence / model anomaly / forced arbitration -> ABSTAIN.
    forced = bool(arb.get('forced', False))
    arb_status = str(arb.get('status') or '')
    arbitration_failed = bool(arb) and (arb_status in ('failed', 'error') or forced)
    if status is None:
        if judge_count < MIN_VALID_JUDGES:
            status, _ = ABSTAIN, reasons.append('insufficient_valid_judgments')
        elif str(fact.get('status') or '') == 'unverifiable':
            status, _ = ABSTAIN, reasons.append('factuality_unverifiable')
        elif arbitration_failed:
            status, _ = ABSTAIN, reasons.append('arbitration_failure_or_forced_decision')

    unresolved = [item for item in (arb.get('unresolved') or [])
                  if isinstance(item, Mapping)]
    critical_dispute = any(bool(item.get('critical')) or
                           str(item.get('severity') or '') in MAJOR_SEVERITIES
                           for item in unresolved)
    if status is None and unresolved and critical_dispute:
        status = ABSTAIN
        reasons.append('unresolved_critical_dispute')

    # 4. Score-based transition. Unresolved non-critical disputes downgrade
    #    any ACCEPT to a low-confidence REVISE (never a forced decision).
    dimension_scores = {key: finite_float(value) for key, value in
                        (fused.get('dimension_scores') or pw.get('dimension_scores') or {}).items()}
    critical_ok = bool(consensus.get('critical_dimensions_ok', True))
    business_qualified = bool(pw.get('business_qualified', False))
    if status is None:
        if (score >= accept_at and (not require_critical or critical_ok)
                and business_qualified and consensus_strength >= MIN_CONSENSUS_FOR_ACCEPT
                and not unresolved):
            status = ACCEPT
            reasons.append('threshold_consensus_and_critical_checks_passed')
        elif score >= revise_at:
            status = REVISE
            reasons.append('fixable_issues_present' if not unresolved else 'unresolved_noncritical_dispute')
        else:
            status = REJECT
            reasons.append('below_revise_threshold')

    if status not in ACCEPTANCE_STATES:  # pragma: no cover - defensive
        status = ABSTAIN
        reasons.append('state_machine_fallback')

    if status in (BLOCKED, NOT_APPLICABLE):
        confidence: float | None = 0.9  # based on deterministic evidence, not model votes
    elif status == ABSTAIN:
        confidence = round(min(consensus_strength, 0.45), 6)
    elif unresolved:
        confidence = round(min(consensus_strength, 0.45), 6)
    else:
        confidence = round(clamp(consensus_strength * (0.6 + 0.4 * clamp(score / 100.0, 0, 1)), 0, 1), 6)

    vetoes = tuple(dict.fromkeys(
        [str(item) for item in pw.get('vetoes') or []] +
        [f'{category}:{code}' for category in ('factual', 'platform', 'risk')
         for code in confirmed_major] + external_vetoes))
    result = AcceptanceResult(
        artifact_id=str(getattr(artifact, 'artifact_id', '') or ''),
        status=status,
        score=round(score, 3) if status not in (NOT_APPLICABLE, ABSTAIN) else None,
        dimension_scores=dimension_scores,
        vetoes=vetoes,
        disagreement=list(arb.get('disagreement') or fused.get('disagreement_summary') or []),
        arbitration_rounds=int(arb.get('rounds_used', 0) or 0),
        confidence=confidence,
        proxy_only=True,
        note=('; '.join(reasons) + '。业务可用性与验收逐交付独立判定；' + PROXY_NOTE)[:1200],
    )
    return AcceptanceDecision(
        result=result,
        authorization=proxy_authorization(),
        evidence={
            'accept_threshold': accept_at,
            'revise_threshold': revise_at,
            'thresholds_require_validation': True,
            'consensus_strength': consensus_strength,
            'consensus_is_probability': False,
            'critical_dimensions_ok': critical_ok,
            'business_qualified': business_qualified,
            'confirmed_major_issues': confirmed_major,
            'confirmed_external_vetoes': external_vetoes,
            'unresolved_disputes': [str(item.get('dispute_id') or '') for item in unresolved],
            'per_artifact_independent': True,
        })
