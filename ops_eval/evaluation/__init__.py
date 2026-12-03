"""Deterministic evaluation layer for autonomous operations acceptance.

Every decision returned by this package is a proxy signal: it never approves,
publishes, or changes a production default.  Per-artifact results are kept
independent so one rejected creative cannot void a passed intelligence output.
"""
from __future__ import annotations

SCHEMA = 'opseval-evaluation-v0.1'

from .common import PROXY_NOTE, cfg, load_config, proxy_authorization  # noqa: E402,F401
from . import aggregation, applicability, acceptance, factuality  # noqa: E402,F401
from . import listwise, objective_metrics, pairwise, pointwise  # noqa: E402,F401

__all__ = [
    'SCHEMA', 'PROXY_NOTE', 'cfg', 'load_config', 'proxy_authorization',
    'aggregation', 'applicability', 'acceptance', 'factuality',
    'listwise', 'objective_metrics', 'pairwise', 'pointwise',
]
