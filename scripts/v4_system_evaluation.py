#!/usr/bin/env python3
"""Aggregate real V4 evaluations without turning unlike tasks into one score."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json  # noqa: E402

SCHEMA = 'v4-system-evaluation-v0.1'
OBSERVATION_ROUNDS = (
    'v4-short-post-dev-20261125',
    'v4-signal-card-holdout-20261125',
    'v4-signal-card-holdout-20261126',
    'v4-signal-card-holdout-20261126-dnsfix',
    'v4-signal-card-stability-20261126',
)
SOURCE_FILES = (
    'v4-holdout-20261125/holdout-evaluation.json',
    'v4-short-post-dev-20261125/candidate-evaluation.json',
    'v4-signal-card-dev-20261125/candidate-evaluation.json',
    'v4-signal-card-holdout-20261125/candidate-evaluation.json',
    'v4-signal-card-holdout-20261126-dnsfix/candidate-evaluation.json',
    'v4-signal-card-stability-20261126/stability-summary.json',
)


def _load(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError(f'{path}: expected JSON object')
    return value


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _candidate_row(candidate: str, role: str, status: str, metric: str,
                   numerator: int, denominator: int, adaptive: int, legacy: int,
                   extra: int, decision: str, evidence: str) -> dict[str, Any]:
    return {
        'candidate': candidate,
        'dataset_role': role,
        'status': status,
        'business_metric': metric,
        'metric_value': numerator,
        'metric_denominator': denominator,
        'metric_rate': numerator / denominator if denominator else None,
        'adaptive_units': adaptive,
        'legacy_units': legacy,
        'extra_adaptive_units': extra,
        'decision': decision,
        'evidence': evidence,
    }


def _candidate_matrix(root: Path) -> list[dict[str, Any]]:
    holdout = _load(root / 'v4-holdout-20261125/holdout-evaluation.json')
    comment = _load(root / 'v4-short-post-dev-20261125/candidate-evaluation.json')
    signal_dev = _load(root / 'v4-signal-card-dev-20261125/candidate-evaluation.json')
    signal_failed = _load(root / 'v4-signal-card-holdout-20261125/candidate-evaluation.json')
    signal_holdout = _load(root / 'v4-signal-card-holdout-20261126-dnsfix/candidate-evaluation.json')
    stability = _load(root / 'v4-signal-card-stability-20261126/stability-summary.json')
    return [
        _candidate_row('holdout-short-body-v1', 'holdout', holdout['overall'] + '_inactive',
                       'business_fact_pack_delivered', holdout['business_eligible_events'],
                       holdout['events'], holdout['adaptive_cost_units_total'],
                       holdout['legacy_v3_cost_units_total'], 0,
                       '不晋升；短帖不得补写或放宽正文门槛',
                       'v4-holdout-20261125/holdout-evaluation.json'),
        _candidate_row('short_post_comment_evidence_v1', 'development', comment['status'],
                       'complete_candidate_observations',
                       comment['candidate_observations_delivered'],
                       comment['frozen_development_events'],
                       comment['cost_units']['article_adaptive'],
                       comment['cost_units']['article_legacy'],
                       comment['cost_units']['comments_adaptive'],
                       '失败，保持未激活；评论不可定位',
                       'v4-short-post-dev-20261125/candidate-evaluation.json'),
        _candidate_row('short_post_signal_only_v1', 'development', signal_dev['status'],
                       'signal_cards_built', signal_dev['signal_cards_built'],
                       signal_dev['frozen_development_events'],
                       signal_dev['article_adaptive_units'], signal_dev['article_legacy_units'], 0,
                       '仅允许本地人工审核；复用开发取证，不重复计成本',
                       'v4-signal-card-dev-20261125/candidate-evaluation.json'),
        _candidate_row('short_post_signal_only_v1', 'holdout-failed-dns', signal_failed['status'],
                       'signal_cards_built', signal_failed['signal_cards_built'],
                       signal_failed['frozen_events'], signal_failed['article_adaptive_units'],
                       signal_failed['article_legacy_units'], 0,
                       '失败保留；fake-IP 被公网地址守卫拒绝',
                       'v4-signal-card-holdout-20261125/candidate-evaluation.json'),
        _candidate_row('short_post_signal_only_v1', 'holdout', signal_holdout['status'],
                       'signal_cards_built', signal_holdout['signal_cards_built'],
                       signal_holdout['frozen_events'], signal_holdout['article_adaptive_units'],
                       signal_holdout['article_legacy_units'], 0,
                       '通过本地留出机械验收；未获人工批准，未晋升',
                       'v4-signal-card-holdout-20261126-dnsfix/candidate-evaluation.json'),
        _candidate_row('short_post_signal_only_v1', 'temporal-stability', stability['status'],
                       'first_line_quote_stable', stability['frozen_events'] - stability['quote_changed_events'],
                       stability['frozen_events'], stability['current_adaptive_units'],
                       stability['current_legacy_units'], 0,
                       '39分钟窗口内首行稳定；不是新留出，不推断长期稳定',
                       'v4-signal-card-stability-20261126/stability-summary.json'),
    ]


def _failure_label(trace: Mapping[str, Any]) -> str:
    if trace.get('gap') == 'objectives_uncovered':
        return 'objectives_uncovered'
    errors = []
    for receipt in trace.get('receipts') or []:
        if isinstance(receipt, Mapping) and receipt.get('error'):
            errors.append(str(receipt['error']))
    if not errors:
        return str(trace.get('stop_reason') or trace.get('status') or 'unknown_failure')
    text = errors[0]
    for marker in ('non_public_address', 'dns_lookup_failed'):
        if marker in text:
            return marker
    return text.removeprefix('WorkerProtocolError: ')


def _observation_round(root: Path, name: str) -> dict[str, Any]:
    reports = [_load(path) for path in sorted((root / name).glob('*-observation.json'))]
    if not reports:
        raise ValueError(f'{name}: no observation packages')
    counts: Counter[str] = Counter()
    costs: Counter[str] = Counter()
    failures: Counter[str] = Counter()
    run_count = 0
    for report in reports:
        for policy, run in (report.get('runs') or {}).items():
            if not isinstance(run, Mapping):
                continue
            trace = run.get('trace') or {}
            if not isinstance(trace, Mapping):
                continue
            run_count += 1
            units = (trace.get('cost') or {}).get('units')
            if isinstance(units, int) and not isinstance(units, bool):
                if policy.startswith('comments'):
                    costs['comments_adaptive'] += units
                elif policy.endswith('legacy'):
                    costs['legacy'] += units
                elif policy.endswith('adaptive'):
                    costs['adaptive'] += units
            if trace.get('status') == 'succeeded':
                counts['succeeded'] += 1
            else:
                counts['failed'] += 1
                failures[_failure_label(trace)] += 1
    return {
        'round': name,
        'event_ids': sorted({str(report.get('event', {}).get('event_id') or '')
                             for report in reports}),
        'observation_packages': len(reports),
        'delivered_events': sum(1 for report in reports if report.get('delivered') is True),
        'runs': run_count,
        'succeeded_runs': counts['succeeded'],
        'failed_runs': counts['failed'],
        'adaptive_units': costs['adaptive'],
        'legacy_units': costs['legacy'],
        'comments_adaptive_units': costs['comments_adaptive'],
        'failures': dict(sorted(failures.items())),
        'counting_note': '每个目录只计一次；signal-card-dev 复用 short-post-dev 取证，不重复计入。',
    }


def _index_summary(path: Path) -> dict[str, Any]:
    index = _load(path)
    rows = [row for row in index.get('deliveries') or [] if isinstance(row, Mapping)]
    return {
        'path': str(path),
        'sha256': _sha256(path),
        'deliveries': len(rows),
        'signal_cards': sum(1 for row in rows if row.get('kind') == 'signal_card'
                            or str(row.get('event_id', '')).startswith('signal_')),
        'needs_review': sum(1 for row in rows if row.get('review_status') == 'needs_review'
                            or row.get('status') == 'needs_review'),
        'approved': sum(1 for row in rows if row.get('review_status') == 'approved'
                        or row.get('status') == 'approved'),
    }


def build_report(evaluation_root: Path, delivery_root: Path, public_root: Path,
                 official_reference: Path, strategy_log: Path) -> dict[str, Any]:
    rounds = [_observation_round(evaluation_root, name) for name in OBSERVATION_ROUNDS]
    local = _index_summary(delivery_root / 'index.json')
    public = _index_summary(public_root / 'index.json')
    official = _load(official_reference)
    strategy_entries = []
    if strategy_log.is_file():
        for line in strategy_log.read_text(encoding='utf-8').splitlines():
            if line.strip():
                entry = json.loads(line)
                if isinstance(entry, Mapping):
                    strategy_entries.append(entry)
    v4_entries = [entry for entry in strategy_entries
                  if str(entry.get('candidate') or '').startswith(('short_post_', 'holdout-'))
                  or str(entry.get('mode') or '').startswith('v4')]
    sources = []
    for relative in SOURCE_FILES:
        path = evaluation_root / relative
        sources.append({'path': str(path), 'sha256': _sha256(path)})
    for name in OBSERVATION_ROUNDS:
        for path in sorted((evaluation_root / name).glob('*-observation.json')):
            sources.append({'path': str(path), 'sha256': _sha256(path)})
    for path in (official_reference, strategy_log):
        sources.append({'path': str(path), 'sha256': _sha256(path)})
    unique_event_ids = {event_id for row in rounds for event_id in row['event_ids'] if event_id}
    promotion_ids: set[str] = set()
    for source in sources:
        if Path(source['path']).name in {
                'candidate-evaluation.json', 'holdout-evaluation.json', 'stability-summary.json'}:
            evaluation = _load(Path(source['path']))
            promotion_ids.update(str(item) for item in evaluation.get('promoted_strategies') or [])
    for entry in v4_entries:
        if entry.get('promoted') is True or entry.get('decision') == 'promote':
            promotion_ids.add(str(entry.get('candidate') or entry.get('strategy') or 'unknown'))
    production_promotions = len(promotion_ids)
    unique_urls = set()
    for name in OBSERVATION_ROUNDS:
        for path in (evaluation_root / name).glob('*-observation.json'):
            report = _load(path)
            url = str(_mapping(report.get('event')).get('url') or '')
            if url:
                unique_urls.add(url)
    return {
        'schema': SCHEMA,
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'scope': '真实 TapTap 候选生命周期与业务边界；不同任务不合并为单一质量分。',
        'evidence_scope': {
            'observation_packages': sum(row['observation_packages'] for row in rounds),
            'unique_event_ids': len(unique_event_ids),
            'unique_urls': len(unique_urls),
            'note': '5个取证目录包含同一4事件留出集的多次复跑；20包不是20个独立事件。',
        },
        'sources': sources,
        'candidate_matrix': _candidate_matrix(evaluation_root),
        'acquisition_rounds': rounds,
        'cost_totals': {
            'adaptive_units': sum(row['adaptive_units'] for row in rounds),
            'legacy_units': sum(row['legacy_units'] for row in rounds),
            'comments_adaptive_units': sum(row['comments_adaptive_units'] for row in rounds),
            'note': '仅汇总5个取证目录（含同清单复跑）；成本单位是内部相对权重，不是金额或质量分。',
        },
        'failure_taxonomy': dict(sorted(sum(
            (Counter(row['failures']) for row in rounds), Counter()).items())),
        'delivery_boundary': {
            'local': local,
            'public': public,
            'official_reference': {
                'path': str(official_reference),
                'status': official.get('status'),
                'sources': len(official.get('sources') or []),
                'patterns': len(official.get('patterns') or []),
            },
            'strategy_log': {
                'path': str(strategy_log),
                'legacy_entries': len(strategy_entries),
                'v4_candidate_entries': len(v4_entries),
                'production_default': 'V3',
                'production_default_basis': '冻结架构的渐进迁移边界；本脚本不修改生产配置。',
            },
        },
        'decision': {
            'production_promotions': production_promotions,
            'production_promotions_basis': '候选评测 promoted_strategies 与 V4 策略日志晋升记录的去重集合。',
            'human_approvals': local['approved'],
            'new_public_deliveries': 0,
            'new_public_deliveries_basis': '本报告时点人工断言：本轮未执行公开导出或发布；单一当前索引不能派生增量。',
            'public_index_deliveries': public['deliveries'],
            'growth_effectiveness_verified': False,
            'growth_effectiveness_basis': '没有增长实验或授权经营数据。',
            'next_gate': '独立人工逐字审核4张留出信号卡；官方参考库等待授权。',
        },
        'limitations': [
            f'20个观察包仅覆盖{len(unique_event_ids)}个唯一事件；同一4事件留出集跨3个目录复跑，不把20包当作20个独立样本。',
            '样本量小，且开发集、旧留出集与新信号卡留出集任务不同，不合并计算成功率。',
            '稳定性窗口约39分钟，不能推断长期稳定或事实正确。',
            '机械检查、页面截图和模型自评均不等于独立事实核验。',
            '没有增长实验或授权经营数据，不宣称增长效果。',
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--evaluation-root', type=Path,
                        default=Path('docs_local/evaluations'))
    parser.add_argument('--delivery-root', type=Path, default=Path('data/v4/deliveries'))
    parser.add_argument('--public-root', type=Path, default=Path('spatial/public/v4-deliveries'))
    parser.add_argument('--official-reference', type=Path,
                        default=Path('data/v4/reference_libraries/official.pending.json'))
    parser.add_argument('--strategy-log', type=Path, default=Path('data/state/strategy_log.jsonl'))
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    report = build_report(args.evaluation_root, args.delivery_root, args.public_root,
                          args.official_reference, args.strategy_log)
    args.out.mkdir(parents=True, exist_ok=True)
    atomic_write_json(args.out / 'system-evaluation.json', report)
    print(json.dumps({
        'schema': report['schema'],
        'candidates': len(report['candidate_matrix']),
        'acquisition_rounds': len(report['acquisition_rounds']),
        'cost_totals': report['cost_totals'],
        'failure_taxonomy': report['failure_taxonomy'],
        'local': report['delivery_boundary']['local']['deliveries'],
        'public': report['delivery_boundary']['public']['deliveries'],
        'production_promotions': report['decision']['production_promotions'],
    }, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
