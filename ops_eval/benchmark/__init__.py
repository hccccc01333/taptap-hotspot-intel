"""Benchmark / construction layer of TapTap Autonomous OpsEval.

Builds objective gold (G1-G3), soft silver labels (G4-G5), controlled
counterfactuals, adversarial cases and frozen, event-grouped dataset versions.
Offline by default: no network calls and no model calls.

Sample counts and weights in this layer are DESIGN PARAMETERS, not verified
conclusions.  Nothing here fabricates real TapTap cases; generated records are
explicitly marked ``synthetic``.
"""
from __future__ import annotations

from ._common import DESIGN_PARAMETER_NOTE, SCHEMA_VERSION
from .gold_builder import GoldBuilder
from .silver_builder import SilverBuilder
from .counterfactual import CounterfactualBuilder, generate_variants
from .adversarial import AdversarialBuilder
from .semantic_validation import (confirm_equivalence, validate_perturbation,
                                   assert_equivalence_label_allowed)
from .judge_bench import JudgeBenchRegistry, JUDGE_BENCH_TOTAL
from .agent_bench import AgentBenchRegistry, AGENT_BENCH_TOTAL, SHARED_EVENT_NOTE
from .dataset_registry import (SPLIT_RATIOS, assign_splits, freeze_dataset,
                                assert_event_isolation,
                                assert_no_silver_in_gold)
from .temporal_holdout import KnowledgeVersion, TemporalHoldout
from .live_bench import LiveBench

SCHEMA = 'opseval-benchmark-v0.1'

__all__ = [
    'SCHEMA', 'SCHEMA_VERSION', 'DESIGN_PARAMETER_NOTE',
    'GoldBuilder', 'SilverBuilder', 'CounterfactualBuilder',
    'generate_variants', 'AdversarialBuilder', 'confirm_equivalence',
    'validate_perturbation', 'assert_equivalence_label_allowed',
    'JudgeBenchRegistry', 'JUDGE_BENCH_TOTAL',
    'AgentBenchRegistry', 'AGENT_BENCH_TOTAL', 'SHARED_EVENT_NOTE',
    'SPLIT_RATIOS', 'assign_splits', 'freeze_dataset',
    'assert_event_isolation', 'assert_no_silver_in_gold',
    'KnowledgeVersion', 'TemporalHoldout', 'LiveBench',
]
