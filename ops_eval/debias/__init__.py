"""Bias-control layer for TapTap Autonomous OpsEval.

Every control is offline and deterministic: prompts and paired experiments are
built here, judgments are supplied by an injected callable (recorded/stub
judgments in tests).  No model key, network access, or human operator is used.

A debiased judgment remains a proxy signal.  Removing measured biases does not
establish correctness or external validity.
"""
from __future__ import annotations

SCHEMA = 'opseval-debias-v0.1'

__all__ = [
    'SCHEMA', 'common', 'position_swap', 'length_control', 'style_control',
    'identity_control', 'self_preference', 'score_calibration',
    'prompt_robustness', 'drift_detection',
]
