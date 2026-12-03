# -*- coding: utf-8 -*-
"""Experiment layer for TapTap Autonomous OpsEval (spec §13).

Two **isolated** experiment families live here:

* judge-architecture experiments (J0..J10) — see ``judge_experiment``;
* agent-architecture experiments (A0..A11) — see ``agent_experiment``.

Both families operate on frozen datasets with recorded version hashes.  Every
result is a *design parameter* until the experiment is actually executed with
an injected model client; no network call, credential or key is embedded.
"""
from __future__ import annotations

from .common import (
    DESIGN_PARAMETER_NOTE,
    ExperimentError,
    ExperimentLeakage,
    FrozenDataset,
    MissingClientError,
    call_model,
    experiment_run_id,
    is_gold,
    parse_verdict,
    record_run,
)

__all__ = [
    'DESIGN_PARAMETER_NOTE', 'ExperimentError', 'ExperimentLeakage',
    'FrozenDataset', 'MissingClientError', 'call_model', 'experiment_run_id',
    'is_gold', 'parse_verdict', 'record_run',
]
