"""Compare two real signal-card observation sets and refresh drifted local cards.

This is a temporal stability check, not a new holdout evaluation. It never calls a
model, creates facts, approves, publishes, exports, or promotes a strategy.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json, output_lock  # noqa: E402
from scripts.v4_signal_card import (  # noqa: E402
    _aggregate_exclusion_checks,
    _frozen_set_check,
    _holdout_check,
    _manifest_sha256,
    _mapping,
    _merge_local_cards,
    _trace,
    build_signal_card,
)

SCHEMA = 'v4-signal-card-stability-v0.1'
REQUIRED_MECHANICAL_CHECK_IDS = {
    'article_adaptive_succeeded',
    'article_legacy_succeeded',
    'article_body_evidence',
    'evidence_not_verified',
    'article_adaptive_egress_allowlist',
    'article_legacy_egress_allowlist',
}


def _load_reports(folder: str | Path) -> list[dict[str, Any]]:
    root = Path(folder)
    reports: list[dict[str, Any]] = []
    for path in sorted(root.glob('*-observation.json')):
        value = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(value, dict):
            raise ValueError(f'观察包不是对象: {path}')
        reports.append(value)
    if not reports:
        raise ValueError(f'观察目录为空: {root}')
    return reports


def _event_key(report: Mapping[str, Any]) -> tuple[str, str]:
    event = _mapping(report.get('event'))
    return str(event.get('event_id') or ''), str(event.get('url') or '')


def _body(report: Mapping[str, Any]) -> str:
    return str(_mapping(report.get('article')).get('body') or '')


def _quote(report: Mapping[str, Any]) -> str:
    lines = _body(report).splitlines()
    return lines[0] if lines else ''


def _cost(report: Mapping[str, Any], policy: str) -> int | None:
    run = _mapping(_mapping(report.get('runs')).get(policy))
    value = _mapping(_trace(run).get('cost')).get('units')
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _mechanical_ok(report: Mapping[str, Any]) -> bool:
    checks = report.get('mechanical_checks')
    if not isinstance(checks, list) or not checks:
        return False
    ids = [str(_mapping(item).get('id') or '') for item in checks]
    if len(ids) != len(set(ids)) or not REQUIRED_MECHANICAL_CHECK_IDS.issubset(ids):
        return False
    if not all(_mapping(item).get('passed') is True for item in checks):
        return False
    runs = _mapping(report.get('runs'))
    for run in runs.values():
        evidence = _trace(_mapping(run)).get('evidence')
        if isinstance(evidence, list) and any(_mapping(item).get('verified') is True
                                              for item in evidence):
            return False
    return True


def _baseline_ok(report: Mapping[str, Any]) -> bool:
    event = _mapping(report.get('event'))
    allowed_hosts = {str(item) for item in event.get('allowed_hosts') or []}
    run = _mapping(_mapping(report.get('runs')).get('article_legacy'))
    records = run.get('egress') if isinstance(run.get('egress'), list) else []
    allowed = [_mapping(item) for item in records if _mapping(item).get('decision') == 'allowed']
    return (_trace(run).get('status') == 'succeeded' and bool(records) and bool(allowed)
            and all(item.get('host') in allowed_hosts for item in allowed))


def compare_and_refresh(previous_dir: str | Path, current_dir: str | Path, out_dir: str | Path, *,
                        frozen_events: str | Path, development_events: str | Path,
                        delivery_root: str | Path | None = None) -> dict[str, Any]:
    previous = _load_reports(previous_dir)
    current = _load_reports(current_dir)
    frozen_doc = json.loads(Path(frozen_events).read_text(encoding='utf-8'))
    declared_manifests = frozen_doc.get('excluded_manifests')
    if not isinstance(declared_manifests, list) or len(declared_manifests) < 2:
        raise ValueError('冻结留出清单必须声明至少两个 excluded_manifests')
    frozen_set_check = _frozen_set_check(current, frozen_events, required=True)
    development_check = _holdout_check(current, development_events)
    exclusion_checks = _aggregate_exclusion_checks(
        current, required=True, declared_manifests=declared_manifests)
    previous_frozen_set_check = _frozen_set_check(previous, frozen_events, required=True)
    previous_development_check = _holdout_check(previous, development_events)
    previous_exclusion_checks = _aggregate_exclusion_checks(
        previous, required=False, declared_manifests=declared_manifests)
    previous_evaluation_check = {
        'available': False,
        'hash_binding': 'recomputed_from_frozen_declared_manifests',
    }
    previous_evaluation_path = Path(previous_dir) / 'candidate-evaluation.json'
    if previous_evaluation_path.is_file():
        previous_evaluation = json.loads(previous_evaluation_path.read_text(encoding='utf-8'))
        evaluation_frozen = _mapping(previous_evaluation.get('frozen_set_check'))
        if evaluation_frozen.get('sha256') != _manifest_sha256(frozen_events):
            raise ValueError('previous candidate-evaluation frozen SHA-256 不匹配')
        evaluation_exclusions = previous_evaluation.get('exclusion_checks')
        if not isinstance(evaluation_exclusions, list):
            raise ValueError('previous candidate-evaluation 缺少 exclusion_checks')
        actual_by_path = {str(Path(item['path']).resolve()): item.get('sha256')
                          for item in previous_exclusion_checks}
        recorded_by_path = {str(Path(str(_mapping(item).get('path') or '')).resolve()):
                            _mapping(item).get('sha256') for item in evaluation_exclusions}
        if recorded_by_path != actual_by_path:
            raise ValueError('previous candidate-evaluation 排除清单 SHA-256 不匹配')
        previous_evaluation_check = {
            'available': True,
            'path': str(previous_evaluation_path),
            'frozen_sha256': evaluation_frozen.get('sha256'),
            'exclusion_hashes_match': True,
            'hash_binding': 'candidate_evaluation_and_recomputed_manifests',
        }

    previous_by_id = {_event_key(item)[0]: item for item in previous}
    current_by_id = {_event_key(item)[0]: item for item in current}
    if len(previous_by_id) != len(previous) or len(current_by_id) != len(current):
        raise ValueError('观察包 event_id 必须唯一')
    if set(previous_by_id) != set(current_by_id):
        raise ValueError('两次复检的事件集合不一致')

    rows: list[dict[str, Any]] = []
    cards: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    for event_id in sorted(current_by_id):
        old = previous_by_id[event_id]
        new = current_by_id[event_id]
        if _event_key(old) != _event_key(new):
            raise ValueError(f'{event_id}: 两次复检 URL 不一致')
        old_body, new_body = _body(old), _body(new)
        old_quote, new_quote = _quote(old), _quote(new)
        old_version = str(_mapping(old.get('article')).get('page_version') or '')
        new_version = str(_mapping(new.get('article')).get('page_version') or '')
        body_changed = old_body != new_body
        version_changed = old_version != new_version
        quote_changed = old_quote != new_quote
        if (old.get('delivered') is not True or old.get('baseline_ready') is not True
                or not _mechanical_ok(old)):
            raise ValueError(f'{event_id}: previous 观察包状态或 mechanical_checks 矛盾')
        old_observed_at = _mapping(old.get('article')).get('fetched_at')
        new_observed_at = _mapping(new.get('article')).get('fetched_at')
        try:
            old_time = datetime.fromisoformat(str(old_observed_at))
            new_time = datetime.fromisoformat(str(new_observed_at))
        except (TypeError, ValueError) as exc:
            raise ValueError(f'{event_id}: fetched_at 无法解析') from exc
        old_costs = (_cost(old, 'article_adaptive'), _cost(old, 'article_legacy'))
        new_costs = (_cost(new, 'article_adaptive'), _cost(new, 'article_legacy'))
        if any(value is None for value in old_costs):
            raise ValueError(f'{event_id}: previous 成本缺失或非法')
        status_contradictions = []
        if new.get('delivered') is not True:
            status_contradictions.append('delivered_not_true')
        if new.get('baseline_ready') is not True:
            status_contradictions.append('baseline_ready_not_true')
        if not _mechanical_ok(new):
            status_contradictions.append('mechanical_checks_failed')
        try:
            if new_time <= old_time:
                status_contradictions.append('observed_at_not_after_previous')
        except TypeError as exc:
            raise ValueError(f'{event_id}: fetched_at 时区不可比较') from exc
        if any(value is None for value in new_costs):
            status_contradictions.append('cost_missing_or_invalid')
        if (new.get('errors') or new.get('baseline_errors') or status_contradictions
                or not _baseline_ok(new)):
            classification = 'failed'
        elif not body_changed and not version_changed and not quote_changed:
            classification = 'stable'
        elif quote_changed:
            classification = 'quote_changed'
        else:
            classification = 'content_drift'
        diff_lines = ''.join(difflib.unified_diff(
            old_body.splitlines(True), new_body.splitlines(True),
            fromfile='previous', tofile='current', n=1)).splitlines()
        diff_truncated = len(diff_lines) > 80
        diff = diff_lines[:80]
        if diff_truncated:
            diff.append(f'... diff truncated: {len(diff_lines)} total lines ...')
        rows.append({
            'event_id': event_id,
            'url': _event_key(new)[1],
            'classification': classification,
            'previous_observed_at': old_observed_at,
            'current_observed_at': new_observed_at,
            'previous_page_version': old_version,
            'current_page_version': new_version,
            'previous_body_sha256': hashlib.sha256(old_body.encode('utf-8')).hexdigest(),
            'current_body_sha256': hashlib.sha256(new_body.encode('utf-8')).hexdigest(),
            'previous_quote': old_quote,
            'current_quote': new_quote,
            'quote_changed': quote_changed,
            'body_diff': diff,
            'body_diff_truncated': diff_truncated,
            'previous_adaptive_units': old_costs[0],
            'current_adaptive_units': new_costs[0],
            'previous_legacy_units': old_costs[1],
            'current_legacy_units': new_costs[1],
            'current_errors': list(new.get('errors') or []),
            'current_baseline_errors': list(new.get('baseline_errors') or []),
            'current_status_contradictions': status_contradictions,
        })
        try:
            cards.append(build_signal_card(new, holdout_events=development_events))
        except (KeyError, ValueError) as exc:
            rows[-1]['classification'] = 'failed'
            failures.append({'event_id': event_id, 'error': str(exc)})

    can_merge = (not failures and len(cards) == len(current)
                 and not any(row['classification'] == 'failed' for row in rows)
                 and all(_baseline_ok(item) for item in current))
    refresh_cards = [card for card in cards
                     if next(row for row in rows
                             if row['event_id'] == card['event']['source_event_id'])[
                                 'classification'] != 'stable']
    merged = 0
    if can_merge and delivery_root is not None and refresh_cards:
        with output_lock(Path(delivery_root)):
            merged = _merge_local_cards(refresh_cards, Path(delivery_root))
    human_approvals = 0
    if delivery_root is not None:
        for card in cards:
            package_path = Path(delivery_root) / card['event']['event_id'] / 'delivery.json'
            if package_path.is_file():
                package = json.loads(package_path.read_text(encoding='utf-8'))
                human_approvals += int(_mapping(package.get('review')).get('status') == 'approved')
    status = ('failed_inactive' if failures or not can_merge else
              'stable' if all(row['classification'] == 'stable' for row in rows) else
              'completed_with_drift')
    result = {
        'schema': SCHEMA,
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'status': status,
        'frozen_events': len(current),
        'frozen_manifest_sha256': _manifest_sha256(frozen_events),
        'frozen_set_check': frozen_set_check,
        'development_check': development_check,
        'exclusion_checks': exclusion_checks,
        'previous_frozen_set_check': previous_frozen_set_check,
        'previous_development_check': previous_development_check,
        'previous_exclusion_checks': previous_exclusion_checks,
        'previous_evaluation_check': previous_evaluation_check,
        'stable_events': sum(row['classification'] == 'stable' for row in rows),
        'content_drift_events': sum(row['classification'] == 'content_drift' for row in rows),
        'quote_changed_events': sum(row['classification'] == 'quote_changed' for row in rows),
        'failed_events': sum(row['classification'] == 'failed' for row in rows),
        'quote_stable_rate': (sum(not row['quote_changed'] for row in rows) / len(rows)),
        'current_adaptive_units': sum(row['current_adaptive_units'] or 0 for row in rows),
        'current_legacy_units': sum(row['current_legacy_units'] or 0 for row in rows),
        'previous_adaptive_units': sum(row['previous_adaptive_units'] or 0 for row in rows),
        'previous_legacy_units': sum(row['previous_legacy_units'] or 0 for row in rows),
        'current_cost_complete': all(row['current_adaptive_units'] is not None
                                     and row['current_legacy_units'] is not None for row in rows),
        'signal_cards_built': len(cards),
        'local_cards_refreshed': merged,
        'model_calls': 0,
        'facts_generated': 0,
        'human_approvals': human_approvals,
        'public_deliveries': 0,
        'promoted_strategies': [],
        'events': rows,
        'failures': failures,
        'boundary': '时间稳定性复检，不是新的未见留出评测；只更新本地待审核信号卡，未批准、未发布、未晋升。',
    }
    out = Path(out_dir)
    atomic_write_json(out / 'stability-comparison.json', result)
    atomic_write_json(out / 'stability-summary.json', result)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--previous', required=True)
    parser.add_argument('--current', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--frozen-events', required=True)
    parser.add_argument('--development-events', required=True)
    parser.add_argument('--delivery-root')
    args = parser.parse_args(argv)
    try:
        result = compare_and_refresh(args.previous, args.current, args.out,
                                     frozen_events=args.frozen_events,
                                     development_events=args.development_events,
                                     delivery_root=args.delivery_root)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f'稳定性复检失败: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result['status'] != 'failed_inactive' else 1


if __name__ == '__main__':
    raise SystemExit(main())
