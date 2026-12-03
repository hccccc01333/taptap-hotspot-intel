"""Fully automated, no-human arbitration layer.

Disputes are extracted from proxy judgments, supplemented only by verified
evidence, argued pro/con by an injected model client, and reviewed by a judge
from a different family.  At most two rounds are allowed and decisions are
never forced: unresolved disputes surface as low confidence or ABSTAIN.
"""
from __future__ import annotations

SCHEMA = 'opseval-arbitration-v0.1'

from . import counterargument, disagreement, evidence_research  # noqa: E402,F401
from . import final_decision, independent_review  # noqa: E402,F401

__all__ = [
    'SCHEMA', 'counterargument', 'disagreement', 'evidence_research',
    'final_decision', 'independent_review',
]
