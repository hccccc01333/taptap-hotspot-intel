# -*- coding: utf-8 -*-
"""Read-only adapters from production delivery artifacts to evaluation inputs.

No adapter writes to production data; a fingerprint of every source file is
recorded so an evaluation can be replayed against the exact snapshot.
"""
from __future__ import annotations

from .benchmark_bridge import (artifact_to_case, artifacts_from_deliveries,
                               case_to_artifact, load_cases_from_json,
                               load_cases_from_store, snapshot_fingerprint)
from .v3 import V3Adapter
from .v4 import V4Adapter, discover_index

__all__ = [
    'V3Adapter', 'V4Adapter', 'discover_index', 'case_to_artifact',
    'artifact_to_case', 'artifacts_from_deliveries', 'load_cases_from_store',
    'load_cases_from_json', 'snapshot_fingerprint',
]
