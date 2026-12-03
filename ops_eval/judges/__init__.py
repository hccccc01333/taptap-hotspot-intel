"""JUDGE LAYER of TapTap Autonomous OpsEval.

Seven role strategies, evidence-verified one-veto rules, certification on an
independent test set, and a dynamic five-judge panel.  All outputs are proxy
signals: no approval, publication, production promotion, or human operator.
No model key is required or stored here; tests use deterministic stubs.
"""
from __future__ import annotations

from . import (certification, community, content, feasibility, game_matching,
               growth, hotspot, judge_panel, risk, veto)
from ._common import (
    Artifact, JudgeClient, Judgment, RoleDefinition, RoleVerdict, StubClient,
    build_role_prompt, make_judgment, parse_role_response, session_for,
    weighted_score,
)
from .certification import (
    CERTIFICATION_TARGETS, Certification, CertificationCase, certify,
    cohens_kappa,
)
from .judge_panel import (
    FrozenPanelViolation, JudgeCandidate, PanelSpec, QuotaExhausted,
    build_panel,
)
from .veto import VetoCandidate, VetoDecision, confirm_vetoes, decide_acceptance

SCHEMA = 'opseval-judges-v0.1'
ROLE_MODULES = {
    'hotspot': hotspot,
    'game_matching': game_matching,
    'content': content,
    'community': community,
    'growth': growth,
    'feasibility': feasibility,
    'risk': risk,
}

__all__ = [
    'SCHEMA', 'ROLE_MODULES', 'certification', 'community', 'content',
    'feasibility', 'game_matching', 'growth', 'hotspot', 'judge_panel',
    'risk', 'veto', 'Artifact', 'JudgeClient', 'Judgment', 'RoleDefinition',
    'RoleVerdict', 'StubClient', 'build_role_prompt', 'make_judgment',
    'parse_role_response', 'session_for', 'weighted_score',
    'CERTIFICATION_TARGETS', 'Certification', 'CertificationCase', 'certify',
    'cohens_kappa', 'FrozenPanelViolation', 'JudgeCandidate', 'PanelSpec',
    'QuotaExhausted', 'build_panel', 'VetoCandidate', 'VetoDecision',
    'confirm_vetoes', 'decide_acceptance',
]
