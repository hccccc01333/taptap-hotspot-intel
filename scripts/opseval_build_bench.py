# -*- coding: utf-8 -*-
"""Build a small REAL, GROUNDED benchmark version from official rules.

No fabricated TapTap cases.  Everything here is either:
  * G1 — a verbatim-verified official handbook rule (from the ingestion step);
  * G3 — a controlled counterfactual derived from that rule, marked synthetic.

V4 deliveries are registered separately as agent_artifacts (evaluation
TARGETS, never gold labels).  The 3000/5500 targets are design parameters;
this script reports actual achieved counts honestly.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKSPACE))

from ops_eval.adapters.v4 import V4Adapter  # noqa: E402
from ops_eval.benchmark._common import ActivityCase  # noqa: E402
from ops_eval.benchmark.counterfactual import variants_to_cases  # noqa: E402
from ops_eval.benchmark.dataset_registry import (  # noqa: E402
    assert_event_isolation, assert_no_silver_in_gold, freeze_dataset,
)
from ops_eval.benchmark.gold_builder import GoldBuilder  # noqa: E402
from ops_eval.store import OpsEvalStore  # noqa: E402

STORE_PATH = WORKSPACE / 'data' / 'ops_eval' / 'opseval.sqlite'
OUT_DIR = WORKSPACE / 'docs_local' / 'ops-eval-spec-20261127' / 'benchmark'


def _load_verified_rules(store: OpsEvalStore) -> list[dict]:
    rules = []
    for row in store.rows('operation_knowledge'):
        body = json.loads(row['body'])
        if not body.get('rule_id'):
            continue
        if body['rule_id'].startswith('OPS-UNGROUNDED-'):
            continue
        ev = body.get('evidence') or {}
        if ev.get('evidence_status') != 'verified' or ev.get('source_type') != 'official_document':
            continue
        rules.append(body)
    return rules


def _activity_for(rule: dict) -> ActivityCase:
    rule_id = rule['rule_id']
    condition = str(rule.get('condition') or '')
    return ActivityCase(
        event_id=f'rule-{rule_id}',
        title=f'{rule_id} 官方规则受控样本',
        body=condition,
        target_players='该规则适用范围内的玩家',
        platform_functions=(condition,),
        participation_conditions=(rule.get('expected_decision') or '',),
        execution_mechanism='依据官方公开指南描述',
        effect_data='',
        evidence=(rule.get('evidence') or {}).get('source_url', ''),
    )


def run(*, dry: bool) -> int:
    store = None if dry else OpsEvalStore(STORE_PATH)
    rules = _load_verified_rules(store) if store else []
    if dry and not rules:
        # Offline dry run can still read the existing store read-only.
        rules = _load_verified_rules(OpsEvalStore(STORE_PATH))
    if not rules:
        raise SystemExit('没有已验证的官方规则；请先运行 opseval_ingest_official.py')

    builder = GoldBuilder(version='v1')
    g1 = builder.build_g1(rules)
    g3: list = []
    for rule in rules:
        g3.extend(variants_to_cases(_activity_for(rule), event_id=f'rule-{rule["rule_id"]}'))
    cases = [*g1, *g3]
    assert_event_isolation(cases)
    assert_no_silver_in_gold(cases)

    frozen_cases, version = freeze_dataset(
        cases, version='opseval-official-rules-v1', seed=1,
        store=store, do_split=True)

    # V4 deliveries are evaluation targets, not answer keys.
    artifacts = V4Adapter().snapshot()
    if store is not None:
        for artifact in artifacts:
            store.append('agent_artifacts', artifact_id=artifact.artifact_id,
                         event_id=artifact.event_id, body=artifact.as_dict())

    manifest = {
        'schema': 'opseval-benchmark-build-v0.1',
        'built_at': datetime.now(timezone.utc).isoformat(),
        'dataset_version': version.as_dict(),
        'achieved': {'g1_cases': len(g1), 'g3_cases': len(g3),
                     'total_cases': len(frozen_cases),
                     'v4_artifacts_registered': len(artifacts)},
        'targets_are_design_parameters': {
            'judge_bench': 3000, 'agent_bench': 5500},
        'note': 'G1 来自逐字核验的 TapTap 官方公开指南；G3 为受控反事实（synthetic=True）；'
                'V4 交付仅为待评测产物，不是金标准。样本规模是设计目标，不是已达成结论。',
        'difficult_pool': builder.difficult_pool,
        'rule_ids': sorted({r['rule_id'] for r in rules}),
    }
    if not dry:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        (OUT_DIR / 'manifest.json').write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'dry': dry, 'achieved': manifest['achieved'],
                      'dataset_hash': version.dataset_sha256 if hasattr(version, 'dataset_sha256')
                      else version.as_dict().get('content_sha256'),
                      'manifest': str(OUT_DIR / 'manifest.json') if not dry else None},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--dry', action='store_true')
    raise SystemExit(run(dry=parser.parse_args().dry))
