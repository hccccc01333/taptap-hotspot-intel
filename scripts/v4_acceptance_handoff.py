#!/usr/bin/env python3
"""Prepare a non-authorizing human-review handoff and final acceptance status."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json  # noqa: E402

PACKET_SCHEMA = 'v4-human-review-handoff-v0.1'
STATUS_SCHEMA = 'v4-final-acceptance-status-v0.1'
HOLDOUT_DIR = 'v4-signal-card-holdout-20261126-dnsfix'
STABILITY_DIR = 'v4-signal-card-stability-20261126'
CHECKLIST = (
    'quote_is_author_first_line',
    'quote_matches_current_page_and_capture',
    'no_fact_or_consensus_inference',
    'unknowns_and_non_fact_boundary_visible',
    'approval_does_not_authorize_publication',
)


def _load(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError(f'{path}: expected JSON object')
    return value


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _first_line(body: Any) -> str:
    if not isinstance(body, str) or not body.splitlines():
        return ''
    return body.splitlines()[0]


def _canonical_url(value: Any) -> str:
    if not isinstance(value, str):
        return ''
    parsed = urlsplit(value.strip())
    if parsed.scheme.lower() not in {'http', 'https'} or not parsed.hostname:
        return ''
    host = parsed.hostname.lower()
    if ':' in host:
        host = f'[{host}]'
    port = parsed.port
    if port and not ((parsed.scheme.lower() == 'http' and port == 80)
                     or (parsed.scheme.lower() == 'https' and port == 443)):
        host = f'{host}:{port}'
    return f'{parsed.scheme.lower()}://{host}{parsed.path.rstrip("/")}'


def _event_keys(path: Path) -> tuple[set[str], set[str]]:
    manifest = _load(path)
    events = manifest.get('events') or []
    ids = {str(_mapping(event).get('event_id') or '') for event in events}
    urls = {_canonical_url(_mapping(event).get('url')) for event in events}
    ids.discard('')
    urls.discard('')
    return ids, urls


def _independent_exclusions(frozen_path: Path, excluded_paths: list[Path]) -> list[dict[str, Any]]:
    frozen_ids, frozen_urls = _event_keys(frozen_path)
    rows = []
    for path in excluded_paths:
        ids, urls = _event_keys(path)
        rows.append({
            'path': str(path),
            'sha256': _sha(path),
            'id_overlap': sorted(frozen_ids & ids),
            'canonical_url_overlap': sorted(frozen_urls & urls),
        })
    return rows


def _card_handoff(delivery_root: Path, evaluation_root: Path, source_event: Mapping[str, Any],
                  frozen_event: Mapping[str, Any], frozen_path: Path,
                  exclusions: list[dict[str, Any]]) -> dict[str, Any]:
    event_id = str(source_event['event_id'])
    delivery_id = f'signal_{event_id}'
    delivery_path = delivery_root / delivery_id / 'delivery.json'
    delivery = _load(delivery_path)
    signal = _mapping(delivery.get('signal_card'))
    card_event = _mapping(delivery.get('event'))
    acquisition = _mapping(_mapping(delivery.get('evidence')).get('acquisition'))
    quote = str(signal.get('quote') or '')
    page_version = str(signal.get('page_version') or '')
    capture_id = str(signal.get('capture_id') or '')
    source_url = str(source_event['url'])
    holdout_path = evaluation_root / HOLDOUT_DIR / f'{event_id}-observation.json'
    stability_path = evaluation_root / STABILITY_DIR / f'{event_id}-observation.json'
    holdout = _load(holdout_path)
    stability = _load(stability_path)
    holdout_article = _mapping(holdout.get('article'))
    stability_article = _mapping(stability.get('article'))
    current_trace = _mapping(_mapping(_mapping(stability.get('runs')).get('article_adaptive')).get('trace'))
    current_evidence = [
        _mapping(item) for item in current_trace.get('evidence') or []
        if _mapping(item).get('capture_id') == capture_id
    ]
    current_capture = [
        _mapping(item) for item in stability.get('article_captures') or []
        if _mapping(item).get('capture_id') == capture_id
    ]
    checks = {
        'source_event_and_url_match': card_event.get('source_event_id') == event_id
            and card_event.get('url') == source_url,
        'quote_is_current_first_line': quote == _first_line(stability_article.get('body')),
        'quote_unchanged_from_holdout': quote == _first_line(holdout_article.get('body')),
        'current_page_version_matches_observation': page_version == stability_article.get('page_version'),
        'current_capture_matches_observation': bool(current_capture)
            and current_capture[0].get('page_version') == page_version,
        'trace_evidence_bound': len(current_evidence) == 1
            and current_evidence[0].get('page_version') == page_version
            and current_evidence[0].get('source_url') == source_url,
        'trace_evidence_unverified': bool(current_evidence)
            and all(item.get('verified') is False for item in current_evidence),
        'checks_passed': _mapping(delivery.get('checks')).get('passed') is True,
        'signal_only_boundary': all(delivery.get(key) is None
                                    for key in ('intelligence', 'material', 'growth_creative')),
        'needs_human_review': delivery.get('status') == 'needs_review'
            and _mapping(delivery.get('review')).get('status') == 'needs_review',
        'frozen_event_metadata_matches': all(
            _mapping(holdout.get('event')).get(key) == frozen_event.get(key)
            for key in ('event_id', 'url', 'title', 'source', 'published_at', 'allowed_hosts')),
        'holdout_disjoint': _mapping(delivery.get('holdout_check')).get('checked') is True
            and bool(exclusions)
            and all(not row['id_overlap'] and not row['canonical_url_overlap']
                    for row in exclusions),
    }
    evidence_list = _mapping(acquisition).get('evidence') or []
    package_evidence = [_mapping(item) for item in evidence_list
                        if _mapping(item).get('capture_id') == capture_id]
    checks['package_body_hash_matches'] = (
        len(package_evidence) == 1
        and hashlib.sha256(str(stability_article.get('body') or '').encode('utf-8')).hexdigest()
        == package_evidence[0].get('text_sha256'))
    if not all(checks.values()):
        raise ValueError(f'{delivery_id}: review handoff validation failed: {checks}')
    index = _load(delivery_root / 'index.json')
    index_row = next((_mapping(row) for row in index['deliveries']
                      if _mapping(row).get('event_id') == delivery_id), {})
    if index_row.get('review_status') != 'needs_review':
        raise ValueError(f'{delivery_id}: index is not needs_review')
    legacy_dir = evaluation_root / STABILITY_DIR / 'acquisition' / f'{event_id}__article_legacy'
    legacy_frames = [legacy_dir / f'frame-{number}.png' for number in range(3)]
    if not all(path.is_file() for path in legacy_frames):
        raise ValueError(f'{event_id}: legacy review frames are incomplete')
    preview = delivery_root / delivery_id / 'preview.html'
    if not preview.is_file():
        raise ValueError(f'{delivery_id}: preview is missing')
    review = _mapping(delivery.get('review'))
    source_paths = [
        delivery_path, preview, holdout_path, stability_path,
        evaluation_root / HOLDOUT_DIR / 'summary.json',
        evaluation_root / HOLDOUT_DIR / 'candidate-evaluation.json',
        evaluation_root / STABILITY_DIR / 'stability-summary.json',
        frozen_path, *(Path(row['path']) for row in exclusions),
        *legacy_frames,
    ]
    return {
        'delivery_id': delivery_id,
        'source_event_id': event_id,
        'title': card_event.get('title'),
        'source_url': source_url,
        'quote': quote,
        'current_page_version': page_version,
        'current_capture_id': capture_id,
        'holdout_page_version': holdout_article.get('page_version'),
        'observed_at': signal.get('observed_at'),
        'expected_review_hash': review.get('content_hash'),
        'review_status': review.get('status'),
        'review_mode': 'online_source_comparison_required',
        'offline_review_sufficient': False,
        'legacy_frames_evidentiary': False,
        'legacy_frames_note': '12帧为通用页头/宣传图/页脚，不含事件正文、标题或URL；仅作UI背景，不得用于证明作者原话。',
        'frozen_manifest': {'path': str(frozen_path), 'sha256': _sha(frozen_path),
                            'event': dict(frozen_event)},
        'independent_exclusion_checks': exclusions,
        'unknowns': signal.get('unknowns') or [],
        'checks': checks,
        'artifacts': {
            'delivery': str(delivery_path),
            'preview': str(preview),
            'holdout_observation': str(holdout_path),
            'stability_observation': str(stability_path),
            'legacy_frames': [str(path) for path in legacy_frames],
        },
        'source_sha256': {str(path): _sha(path) for path in source_paths},
        'human_decision': None,
        'reviewer': None,
        'reviewed_at': None,
    }


def _business_delivery_summary(delivery_root: Path) -> dict[str, Any]:
    index = _load(delivery_root / 'index.json')
    rows = [row for row in index['deliveries']
            if _mapping(row).get('kind') != 'signal_card'
            and not str(_mapping(row).get('event_id') or '').startswith('signal_')]
    complete = 0
    needs_review = 0
    approved = 0
    draft = 0
    for row in rows:
        delivery = _load(delivery_root / str(row['delivery']))
        if all(delivery.get(key) is not None
               for key in ('intelligence', 'material', 'growth_creative')):
            complete += 1
        needs_review += int(row.get('review_status') == 'needs_review')
        approved += int(row.get('review_status') == 'approved')
        draft += int(row.get('review_status') == 'draft')
    return {'indexed_business_packages': len(rows),
            'with_all_three_delivery_types': complete,
            'needs_review': needs_review,
            'approved': approved,
            'draft': draft}


def build_handoff(delivery_root: Path, evaluation_root: Path, public_root: Path,
                  official_reference: Path, system_evaluation: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    summary = _load(evaluation_root / HOLDOUT_DIR / 'summary.json')
    frozen_path = evaluation_root / 'v4-signal-card-holdout-20261125/events.json'
    frozen = _load(frozen_path)
    frozen_events = [_mapping(event) for event in frozen.get('events') or []]
    summary_events = [_mapping(event) for event in summary.get('events') or []]
    if len(frozen_events) != 4 or len(summary_events) != 4:
        raise ValueError('expected exactly four frozen holdout events')
    if [(event.get('event_id'), event.get('url'), event.get('title'))
            for event in frozen_events] != [
            (event.get('event_id'), event.get('url'), event.get('title'))
            for event in summary_events]:
        raise ValueError('frozen manifest and summary event order/metadata differ')
    excluded_paths = [Path(path) for path in frozen.get('excluded_manifests') or []]
    if len(excluded_paths) != 2:
        raise ValueError('expected development and previous-holdout exclusion manifests')
    exclusions = _independent_exclusions(frozen_path, excluded_paths)
    if any(row['id_overlap'] or row['canonical_url_overlap'] for row in exclusions):
        raise ValueError('frozen holdout overlaps an excluded dataset')
    frozen_by_id = {str(event['event_id']): event for event in frozen_events}
    cards = [_card_handoff(delivery_root, evaluation_root, event,
                           frozen_by_id[str(event['event_id'])], frozen_path, exclusions)
             for event in summary_events]
    business = _business_delivery_summary(delivery_root)
    public = _load(public_root / 'index.json')
    official = _load(official_reference)
    system = _load(system_evaluation)
    all_sources = {path: digest for card in cards for path, digest in card['source_sha256'].items()}
    all_sources.update({str(path): _sha(path) for path in
                        (official_reference, system_evaluation, delivery_root / 'index.json',
                         public_root / 'index.json')})
    packet = {
        'schema': PACKET_SCHEMA,
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'boundary': '只准备在线人工审核线索；legacy截图不是事件证据。不记录审核决定，不修改交付、索引、公开页或策略。',
        'review_readiness': 'prepared_for_online_review_not_offline_ready',
        'offline_review_sufficient': False,
        'frozen_dataset': HOLDOUT_DIR,
        'frozen_manifest': {'path': str(frozen_path), 'sha256': _sha(frozen_path)},
        'independent_exclusion_checks': exclusions,
        'cards': cards,
        'human_checklist': [{'id': item, 'decision': None} for item in CHECKLIST],
        'review_api': {
            'method': 'POST',
            'path': '/api/v4/deliveries/{delivery_id}/review',
            'required_role': 'reviewer or admin',
            'body_fields': ['status', 'note', 'expected_hash'],
            'expected_hash_field': 'expected_review_hash',
            'allowed_statuses': ['draft', 'needs_review', 'approved'],
            'rejection_convention': '不通过时使用 needs_review，并在 note 写明驳回理由；不支持 rejected 状态。',
        },
        'approval_scope': '仅确认作者首行逐字摘录与未知边界；不等于事实核验、公开许可或增长效果。',
        'source_sha256': all_sources,
    }
    matrix = [
        {'objective_clause': '真实动态取证', 'status': 'mechanically_verified',
         'evidence': [str(evaluation_root / HOLDOUT_DIR / 'summary.json'),
                      str(system_evaluation) + ':acquisition_rounds']},
        {'objective_clause': '证据/事件版本与事实更新', 'status': 'implemented_and_observed',
         'evidence': ['docs/V4_ARCHITECTURE.md',
                      str(evaluation_root / STABILITY_DIR / 'stability-comparison.json')]},
        {'objective_clause': '三类交付与人工审核展示', 'status': 'implemented_pending_human_decisions',
         'evidence': [str(delivery_root / 'index.json'), 'webapp/main.py:/api/v4/deliveries/{event_id}/review',
                      'spatial/src/V4Deliveries.tsx'],
         'business_deliveries': business},
        {'objective_clause': '官方参考库', 'status': 'pending_external_authorization',
         'sources': len(official.get('sources') or []), 'patterns': len(official.get('patterns') or [])},
        {'objective_clause': '事实更新', 'status': 'implemented_and_observed',
         'evidence': ['docs/V4_ARCHITECTURE.md 事实更新真实验收']},
        {'objective_clause': '系统评测与策略学习', 'status': 'completed_without_promotion',
         'evidence': [str(system_evaluation), 'docs/V4_STRATEGY_LEARNING.md']},
        {'objective_clause': '独立人工事实核验', 'status': 'pending_human_decision',
         'evidence': ['human-review-handoff.json']},
    ]
    status = {
        'schema': STATUS_SCHEMA,
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'overall': 'incomplete',
        'goal_should_complete': False,
        'reason': '官方参考库没有授权，4张留出信号卡没有独立人工审核决定。',
        'matrix': matrix,
        'boundary': {
            'local_deliveries': len(_load(delivery_root / 'index.json')['deliveries']),
            'public_index_deliveries': len(public['deliveries']),
            'public_signal_cards': sum(1 for row in public['deliveries']
                                       if _mapping(row).get('kind') == 'signal_card'
                                       or str(_mapping(row).get('event_id') or '').startswith('signal_')),
            'production_promotions': system['decision']['production_promotions'],
            'official_reference_status': official.get('status'),
        },
        'remaining_gates': [
            '权利方明确授权并完成独立签名登记、导入与人工复核官方来源/模式。',
            '独立人工逐字核对4张留出信号卡，并在共享前端记录批准或驳回。',
        ],
    }
    return packet, status


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--delivery-root', type=Path, default=Path('data/v4/deliveries'))
    parser.add_argument('--evaluation-root', type=Path, default=Path('docs_local/evaluations'))
    parser.add_argument('--public-root', type=Path, default=Path('spatial/public/v4-deliveries'))
    parser.add_argument('--official-reference', type=Path,
                        default=Path('data/v4/reference_libraries/official.pending.json'))
    parser.add_argument('--system-evaluation', type=Path,
                        default=Path('docs_local/evaluations/v4-system-evaluation-20261126/system-evaluation.json'))
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args(argv)
    packet, status = build_handoff(args.delivery_root, args.evaluation_root, args.public_root,
                                   args.official_reference, args.system_evaluation)
    args.out.mkdir(parents=True, exist_ok=True)
    atomic_write_json(args.out / 'human-review-handoff.json', packet)
    atomic_write_json(args.out / 'acceptance-status.json', status)
    print(json.dumps({
        'cards': len(packet['cards']),
        'human_decisions_recorded': sum(card['human_decision'] is not None for card in packet['cards']),
        'source_hashes': len(packet['source_sha256']),
        'business_deliveries': status['matrix'][2]['business_deliveries'],
        'overall': status['overall'],
    }, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
