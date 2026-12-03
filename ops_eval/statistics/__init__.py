"""Statistics layer for TapTap Autonomous OpsEval.

Design discipline (§ design docs):

* Reliability is NOT validity.  Agreement between judges is NOT evidence that
  a judgment is correct; external validity must come from verifiable facts /
  observable public behavior.
* Every reported metric carries its denominator (n, successes, exclusions)
  and an uncertainty interval; a bare point estimate is never a certification.
* Metrics that require ground truth are computed ONLY on G1-G3 (gold) rows;
  G4/G5 silver labels are reported as excluded, never merged into accuracy.
* Everything here is deterministic given a seed; no model key or network call
  is involved.  numpy/scipy are optional and never required.
"""
from __future__ import annotations

SCHEMA = 'opseval-statistics-v0.1'

__all__ = [
    'SCHEMA',
    'bootstrap',
    'preference_model',
    'agreement',
    'calibration',
    'reliability',
    'significance',
    'sensitivity',
]
