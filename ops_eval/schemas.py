"""Frozen data contracts shared by every ops_eval module.

Everything is JSON-serializable, version-tagged, and append-only in the store.
Evidence grades G1-G5 are never mixed: G4/G5 are silver/soft labels and must
not be counted as objective gold accuracy.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any

SCHEMA = 'opseval-schemas-v0.1'

# Evidence grades for reference answers (§3 of the design).
G1, G2, G3, G4, G5 = 'G1', 'G2', 'G3', 'G4', 'G5'
GOLD_GRADES = frozenset({G1, G2, G3})
SILVER_GRADES = frozenset({G4, G5})

# Seven operation knowledge bases.
KNOWLEDGE_BASES = ('PlatformKB', 'OperationKB', 'ActivityKB', 'ContentKB',
                   'AudienceKB', 'GameKB', 'RiskKB')

# Judge certification tiers.
JUDGE_TIERS = ('S', 'A', 'B', 'C', 'Disabled')

# Seven operation judge roles.
JUDGE_ROLES = ('hotspot', 'game_matching', 'content', 'community',
               'growth', 'feasibility', 'risk')

# Acceptance states.
ACCEPT, REVISE, REJECT, BLOCKED, ABSTAIN, NOT_APPLICABLE = (
    'ACCEPT', 'REVISE', 'REJECT', 'BLOCKED', 'ABSTAIN', 'NOT_APPLICABLE')
ACCEPTANCE_STATES = (ACCEPT, REVISE, REJECT, BLOCKED, ABSTAIN, NOT_APPLICABLE)

# Evaluation modes.
POINTWISE, PAIRWISE, LISTWISE = 'pointwise', 'pairwise', 'listwise'
EVAL_MODES = (POINTWISE, PAIRWISE, LISTWISE)

# Benchmark splits.
SPLITS = ('development', 'calibration', 'validation', 'frozen_holdout',
          'temporal_holdout', 'live')


def _clean(value: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in value.items() if v is not None}


@dataclass(frozen=True)
class EvidenceRef:
    """One verifiable origin of a knowledge record or rule."""
    source_type: str                 # official_document | historical_case | player_discussion | ...
    source_url: str
    quote: str                       # verbatim excerpt from the source
    scope: str                       # applicability boundary
    valid_from: str | None = None
    valid_until: str | None = None
    evidence_status: str = 'unverified'  # verified | unverified | stale
    content_sha256: str = ''
    captured_at: str = ''

    def as_dict(self) -> dict[str, Any]:
        return _clean(asdict(self))


@dataclass(frozen=True)
class KnowledgeRecord:
    """A single record in one of the seven KBs (§2.1)."""
    record_id: str
    kb: str                          # one of KNOWLEDGE_BASES
    content: str
    evidence: EvidenceRef
    rules: tuple[str, ...] = ()       # extracted executable rule ids
    version: str = 'v1'
    evidence_grade: str = G2

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d['evidence'] = self.evidence.as_dict()
        return _clean(d)


@dataclass(frozen=True)
class BusinessRule:
    """Executable business rule distilled from public material (§2.1)."""
    rule_id: str
    rule_type: str                   # platform_constraint | activity_rule | content_rule ...
    scope: str
    condition: str
    expected_decision: str
    evidence: EvidenceRef
    version: str = 'v1'
    evidence_status: str = 'verified'

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d['evidence'] = self.evidence.as_dict()
        return _clean(d)


@dataclass(frozen=True)
class BenchmarkCase:
    """One test case with an evidence grade and a frozen split (§3-4)."""
    case_id: str
    event_id: str                    # grouping key; splits never cross events
    task_type: str                   # JudgeBench category or AgentBench task
    evidence_grade: str              # G1..G5
    inputs: dict[str, Any]
    expected: dict[str, Any]
    perturbations: tuple[str, ...] = ()
    split: str = 'development'
    version: str = 'v1'
    frozen: bool = False
    content_sha256: str = ''

    def as_dict(self) -> dict[str, Any]:
        return _clean(asdict(self))


@dataclass(frozen=True)
class RubricDimension:
    """One scored dimension with a five-level behavioral anchor (§6)."""
    name: str
    weight: float
    role: str
    anchors: dict[str, str] = field(default_factory=dict)  # '0'..'4' -> behavior
    veto: bool = False

    def as_dict(self) -> dict[str, Any]:
        return _clean(asdict(self))


@dataclass(frozen=True)
class Artifact:
    """A frozen snapshot of an Agent deliverable under evaluation."""
    artifact_id: str
    event_id: str
    content: str
    artifact_type: str               # intelligence | material | idea | full_pack
    generator_model: str = ''
    generator_family: str = ''
    source_sha256: str = ''
    metadata: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return _clean(asdict(self))


@dataclass(frozen=True)
class Judgment:
    """One raw judge call, immutable; position is recorded for debias (§8)."""
    request_id: str
    judge_model: str
    judge_family: str
    role: str
    mode: str
    order: str                       # AB | BA | single | rank
    verdict: str                     # A | B | tie | score | rank | invalid | abstain
    scores: dict[str, float] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)
    valid: bool = True
    prompt_sha256: str = ''
    content_sha256: str = ''
    flagged_issues: tuple[str, ...] = ()
    called_at: str = ''

    def as_dict(self) -> dict[str, Any]:
        return _clean(asdict(self))


@dataclass(frozen=True)
class AcceptanceResult:
    """Final autonomous acceptance decision (§12)."""
    artifact_id: str
    status: str                      # one of ACCEPTANCE_STATES
    score: float | None = None
    dimension_scores: dict[str, float] = field(default_factory=dict)
    vetoes: tuple[str, ...] = ()
    disagreement: list[str] = field(default_factory=list)
    arbitration_rounds: int = 0
    confidence: float | None = None
    proxy_only: bool = True
    note: str = ''

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d['vetoes'] = list(self.vetoes)
        return _clean(d)
