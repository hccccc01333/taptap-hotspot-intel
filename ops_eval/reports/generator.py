# -*- coding: utf-8 -*-
"""One-shot generation of all §14 reports with an auditable output file."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ops_eval.store import content_hash

from .acceptance import build_acceptance_report
from .specialized import (
    agent_ablation_report, cost_efficiency_report, creative_quality_report,
    fact_citation_error_report, game_matching_report, hotspot_timeliness_report,
    judge_bias_reliability_report, material_quality_report,
)

OUT_DIR = Path(__file__).resolve().parent / 'out'
SCHEMA = 'opseval-report-bundle-v0.1'


def generate_all_reports(inputs: Mapping[str, Any], *, version: str = 'current',
                         store: Any = None) -> dict[str, Any]:
    """Acceptance report plus every specialised report with the same invariants."""
    acceptance = build_acceptance_report(inputs, version=version, store=store)
    specialized = {
        'hotspot_discovery_timeliness': hotspot_timeliness_report(
            list(inputs.get('hotspots') or [])),
        'fact_citation_error_attribution': fact_citation_error_report(
            list(inputs.get('fact_checks') or [])),
        'game_matching_quality': game_matching_report(list(inputs.get('game_matching') or [])),
        'material_quality': material_quality_report(list(inputs.get('materials') or [])),
        'creative_quality': creative_quality_report(list(inputs.get('creatives') or [])),
        'judge_bias_reliability': judge_bias_reliability_report(
            list(inputs.get('judge_results') or [])),
        'agent_architecture_ablation': agent_ablation_report(
            list(inputs.get('ablation_results') or [])),
        'cost_resource_efficiency': cost_efficiency_report(list(inputs.get('usage') or [])),
    }
    bundle = {
        'schema': SCHEMA, 'version': version,
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'acceptance_report': acceptance,
        'specialized_reports': specialized,
        'automatic_publication': False,
        'human_operators_involved': False,
        'note': ('全部报告均为代理信号；保留原始得分、校正后得分、胜平负、弃权、'
                 '调用失败、样本覆盖与置信区间。'),
    }
    bundle['content_hash'] = content_hash({k: v for k, v in bundle.items()
                                            if k != 'content_hash'})
    if store is not None:
        run_id = f'reports:{version}:{bundle["content_hash"][:16]}'
        if not store.rows('experiment_runs', where={'run_id': run_id}):
            store.append('experiment_runs', run_id=run_id,
                         body={k: v for k, v in bundle.items() if k != 'content_hash'})
    return bundle


def write_reports(bundle: Mapping[str, Any], out_dir: str | Path | None = None) -> Path:
    """Persist a report bundle as JSON inside ops_eval/reports/out/."""
    target_dir = Path(out_dir) if out_dir else OUT_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    digest = str(bundle.get('content_hash') or content_hash(dict(bundle)))[:16]
    path = target_dir / f'acceptance_{digest}.json'
    path.write_text(json.dumps(bundle, ensure_ascii=False, sort_keys=True, indent=2,
                               default=str), encoding='utf-8')
    return path
