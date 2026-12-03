"""Rubric layer: five-level behavioral anchors (0-4) and veto definitions.

Weights are initial business policy parameters, not learned from internal
TapTap data; sensitivity analysis is required.  See anchors.py.
"""
from __future__ import annotations

from .anchors import (
    SCHEMA, DATA, RUBRICS, VETO_CODES, VETO_DIMENSIONS, VETO_POLICY,
    ROLE_DIMENSIONS, SENSITIVITY_ANALYSIS_REQUIRED,
    WEIGHTS_ARE_INITIAL_BUSINESS_POLICY_PARAMETERS,
    LEARNED_FROM_INTERNAL_TAPTAP_DATA,
    all_weights_sum_to_one, anchor_block, anchors_sha256, dimension_index,
    get_rubric, sensitivity_analysis_note, weight_sum, weights,
)

__all__ = [
    'SCHEMA', 'DATA', 'RUBRICS', 'VETO_CODES', 'VETO_DIMENSIONS',
    'VETO_POLICY', 'ROLE_DIMENSIONS', 'SENSITIVITY_ANALYSIS_REQUIRED',
    'WEIGHTS_ARE_INITIAL_BUSINESS_POLICY_PARAMETERS',
    'LEARNED_FROM_INTERNAL_TAPTAP_DATA', 'all_weights_sum_to_one',
    'anchor_block', 'anchors_sha256', 'dimension_index', 'get_rubric',
    'sensitivity_analysis_note', 'weight_sum', 'weights',
]
