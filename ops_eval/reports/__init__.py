# -*- coding: utf-8 -*-
"""Automated acceptance and specialised reports (spec §14).

Every report keeps raw scores, corrected scores, W/T/L, abstentions, model-call
failures, sample coverage and confidence intervals.  Rates are computed with
``qualified_deliveries / all_required_deliveries`` so a system cannot improve
its adoption rate by simply generating less.
"""
from __future__ import annotations

from .acceptance import ACCEPTANCE_METRICS, build_acceptance_report
from .generator import generate_all_reports, write_reports
from .specialized import (
    agent_ablation_report,
    cost_efficiency_report,
    creative_quality_report,
    fact_citation_error_report,
    game_matching_report,
    hotspot_timeliness_report,
    judge_bias_reliability_report,
    material_quality_report,
)

__all__ = [
    'ACCEPTANCE_METRICS', 'build_acceptance_report', 'generate_all_reports',
    'write_reports', 'hotspot_timeliness_report', 'fact_citation_error_report',
    'game_matching_report', 'material_quality_report', 'creative_quality_report',
    'judge_bias_reliability_report', 'agent_ablation_report',
    'cost_efficiency_report',
]
