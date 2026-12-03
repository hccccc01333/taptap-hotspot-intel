"""Build conservative short-post signal cards from verified acquisition receipts.

A signal card is not an event fact pack. It keeps one exact first-line author quote,
the source URL, page version and unknowns. It never calls a model, invents facts,
uses comments, creates material/growth creative, publishes, or exports publicly.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlparse, urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.delivery import DELIVERY_SCHEMA, SIGNAL_CARD_SCHEMA, render_html  # noqa: E402
from context.delivery_review import is_safe_event_id, review_package  # noqa: E402
from context.file_io import atomic_write_json, atomic_write_text, output_lock  # noqa: E402

OBSERVATION_SCHEMA = 'v4-short-post-observation-v0.1'
EVALUATION_SCHEMA = 'v4-signal-card-candidate-evaluation-v0.1'
CANDIDATE = 'short_post_signal_only_v1'
PAGE_VERSION = re.compile(r'^sha256:[0-9a-f]{64}$')
ACCEPTANCE_THRESHOLDS = {
    'signal_cards_built_rate': 1.0,
    'quote_supported_rate': 1.0,
    'unsupported_numeric_count': 0,
    'human_approvals': 0,
    'public_deliveries': 0,
    'promoted_strategies': 0,
}
UNKNOWNS = (
    '只保留主帖首行逐字摘录，不能代表完整事件、上下文或社区多数意见。',
    '评论未纳入本卡；没有评论证据，不推断玩家态度。',
    '首行来自启发式 article_body 区域，仍需人工对照页面确认确为作者原话。',
    '作者身份、原文事实准确性和页面外上下文未独立核验。',
    '页面可能继续变化；使用前需按来源 URL 与页面版本复核。',
)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _trace(run: Mapping[str, Any]) -> Mapping[str, Any]:
    return _mapping(run.get('trace'))


def _canonical_url(value: Any) -> str:
    text = str(value or '').strip()
    try:
        parsed = urlsplit(text)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or '').lower()
        if not host:
            return text
        port = parsed.port
        if ':' in host:
            host = f'[{host}]'
        netloc = host + (f':{port}' if port and not (
            (scheme == 'https' and port == 443) or (scheme == 'http' and port == 80)) else '')
        path = parsed.path.rstrip('/') or '/'
        query = '&'.join(sorted(item for item in parsed.query.split('&') if item))
        return urlunsplit((scheme, netloc, path, query, ''))
    except ValueError:
        return text


def _manifest_sha256(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _holdout_check(reports: Sequence[Mapping[str, Any]],
                   holdout_events: str | Path | None) -> dict[str, Any]:
    if holdout_events is None:
        return {'checked': False}
    frozen = json.loads(Path(holdout_events).read_text(encoding='utf-8'))
    holdout = frozen.get('events') if isinstance(frozen, Mapping) else None
    if not isinstance(holdout, list) or not holdout:
        raise ValueError('holdout events 必须是非空数组')
    ids = {str((_mapping(item.get('event'))).get('event_id') or '') for item in reports}
    urls = {_canonical_url(_mapping(item.get('event')).get('url')) for item in reports}
    holdout_ids = {str(_mapping(item).get('event_id') or '') for item in holdout}
    holdout_urls = {_canonical_url(_mapping(item).get('url')) for item in holdout}
    id_overlap = sorted(ids & holdout_ids)
    url_overlap = sorted(urls & holdout_urls)
    if id_overlap or url_overlap:
        raise ValueError(f'信号卡开发集与冻结留出集重叠: ids={id_overlap} urls={url_overlap}')
    return {'checked': True, 'path': str(holdout_events),
            'sha256': _manifest_sha256(holdout_events),
            'id_overlap': [], 'url_overlap': []}


def _frozen_set_check(reports: Sequence[Mapping[str, Any]],
                      frozen_events: str | Path | None, *, required: bool) -> dict[str, Any]:
    if frozen_events is None:
        if required:
            raise ValueError('holdout 评测必须提供 --frozen-events 冻结清单')
        return {'checked': False}
    frozen = json.loads(Path(frozen_events).read_text(encoding='utf-8'))
    rows = frozen.get('events') if isinstance(frozen, Mapping) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError('冻结事件清单必须含非空 events')
    report_by_id = {str(_mapping(item.get('event')).get('event_id') or ''): _mapping(item.get('event'))
                    for item in reports}
    frozen_by_id = {str(_mapping(item).get('event_id') or ''): _mapping(item) for item in rows}
    matched = (len(rows) == len(reports) and len(report_by_id) == len(reports)
               and len(frozen_by_id) == len(rows) and set(report_by_id) == set(frozen_by_id)
               and '' not in report_by_id)
    if not matched:
        raise ValueError('观察包事件集合与 --frozen-events 冻结清单不完全一致')
    for event_id, expected in frozen_by_id.items():
        actual = report_by_id[event_id]
        for key in ('url', 'title', 'source', 'published_at'):
            if key not in expected:
                continue
            left = _canonical_url(actual.get(key)) if key == 'url' else str(actual.get(key) or '')
            right = _canonical_url(expected.get(key)) if key == 'url' else str(expected.get(key) or '')
            if left != right:
                raise ValueError(f'{event_id}: 冻结元数据 {key} 不一致')
        if 'allowed_hosts' in expected:
            actual_hosts = sorted(str(item) for item in actual.get('allowed_hosts') or [])
            expected_hosts = sorted(str(item) for item in expected.get('allowed_hosts') or [])
            if actual_hosts != expected_hosts:
                raise ValueError(f'{event_id}: 冻结元数据 allowed_hosts 不一致')
    return {'checked': True, 'path': str(frozen_events),
            'sha256': _manifest_sha256(frozen_events), 'events': len(rows),
            'id_match': True, 'url_match': True, 'metadata_match': True}


def _aggregate_exclusion_checks(reports: Sequence[Mapping[str, Any]], *,
                                required: bool,
                                declared_manifests: Sequence[str | Path] | None = None
                                ) -> list[dict[str, Any]]:
    first = reports[0].get('exclusion_checks') or []
    if not isinstance(first, list) or not first:
        if required:
            raise ValueError('留出观察包必须包含至少两个排除清单检查')
        return []

    def resolved(raw: Any) -> str:
        return str(Path(str(raw)).resolve())

    observed_paths: dict[str, str] = {}
    for item in first:
        if not isinstance(item, Mapping) or not item.get('path'):
            raise ValueError('排除清单检查格式错误')
        observed_paths[resolved(item['path'])] = str(item['path'])
    declared_paths = ({resolved(item): str(item) for item in declared_manifests}
                      if declared_manifests is not None else {})
    expected_paths = declared_paths if declared_manifests is not None else observed_paths
    if set(observed_paths) != set(expected_paths):
        raise ValueError('观察包排除清单与冻结清单 excluded_manifests 不一致')
    if required and len(expected_paths) < 2:
        raise ValueError('留出观察包必须同时记录开发集与旧留出集两个排除清单')

    ids = {str(_mapping(item.get('event')).get('event_id') or '') for item in reports}
    urls = {_canonical_url(_mapping(item.get('event')).get('url')) for item in reports}
    hashes: dict[str, str] = {}
    verified: list[dict[str, Any]] = []
    for key, raw in expected_paths.items():
        frozen = json.loads(Path(raw).read_text(encoding='utf-8'))
        rows = frozen.get('events') if isinstance(frozen, Mapping) else None
        if not isinstance(rows, list) or not rows:
            raise ValueError(f'排除清单必须含非空 events: {raw}')
        excluded_ids = {str(_mapping(item).get('event_id') or '') for item in rows}
        excluded_urls = {_canonical_url(_mapping(item).get('url')) for item in rows}
        id_overlap = sorted(ids & excluded_ids)
        url_overlap = sorted(urls & excluded_urls)
        if id_overlap or url_overlap:
            raise ValueError(f'留出事件与 {raw} 重叠: ids={id_overlap} urls={url_overlap}')
        digest = _manifest_sha256(raw)
        hashes[key] = digest
        verified.append({'path': observed_paths.get(key, raw), 'checked': True,
                         'sha256': digest, 'id_overlap': [], 'url_overlap': []})

    def signature(value: Any) -> tuple:
        if not isinstance(value, list):
            return ()
        return tuple(sorted((
            resolved(_mapping(item).get('path') or ''),
            _mapping(item).get('checked') is True,
            str(_mapping(item).get('sha256') or ''),
            tuple(sorted(_mapping(item).get('id_overlap') or [])),
            tuple(sorted(_mapping(item).get('url_overlap') or [])),
        ) for item in value))

    expected = signature(first)
    for index, report in enumerate(reports, start=1):
        recorded = report.get('exclusion_checks')
        if signature(recorded) != expected:
            raise ValueError(f'第 {index} 个观察包的排除清单检查与其他包不一致')
        for item in recorded:
            mapped = _mapping(item)
            if (mapped.get('checked') is not True or mapped.get('id_overlap')
                    or mapped.get('url_overlap')):
                raise ValueError(f'第 {index} 个观察包的排除清单检查结果无效')
            key = resolved(mapped.get('path') or '')
            recorded_hash = mapped.get('sha256')
            if (required or recorded_hash is not None) and recorded_hash != hashes[key]:
                raise ValueError(f'第 {index} 个观察包的排除清单 SHA-256 不匹配')
    return verified


def build_signal_card(report: Mapping[str, Any], *,
                      holdout_events: str | Path | None = None) -> dict[str, Any]:
    """Return one reviewable local package or raise before writing anything."""
    holdout_check = _holdout_check([report], holdout_events)
    event = _mapping(report.get('event'))
    article = _mapping(report.get('article'))
    run = _mapping(_mapping(report.get('runs')).get('article_adaptive'))
    trace = _trace(run)
    source_id = str(event.get('event_id') or '')
    source_url = str(event.get('url') or '')
    body = str(article.get('body') or '')
    quote = body.splitlines()[0] if body.splitlines() else ''
    page_version = str(article.get('page_version') or '')
    captures = [_mapping(item) for item in report.get('article_captures') or []]
    capture = next((item for item in captures
                    if item.get('page_version') == page_version
                    and item.get('source_url') == source_url), {})
    trace_evidence = [_mapping(item) for item in trace.get('evidence') or []]
    bound_evidence = next((item for item in trace_evidence
                           if item.get('capture_id') == capture.get('capture_id')
                           and item.get('page_version') == page_version
                           and item.get('source_url') == source_url), {})
    egress = run.get('egress') if isinstance(run.get('egress'), list) else []
    allowed_hosts = {str(item) for item in event.get('allowed_hosts') or []}
    allowed = [_mapping(item) for item in egress
               if _mapping(item).get('decision') == 'allowed']
    parsed_url = urlparse(source_url)
    evidence_lines = str(bound_evidence.get('text') or '').splitlines()
    evidence_first_line = evidence_lines[0] if evidence_lines else ''
    delivery_id = f'signal_{source_id}'
    checks = {
        'observation_schema': report.get('schema') == OBSERVATION_SCHEMA,
        'safe_delivery_id': is_safe_event_id(delivery_id),
        'source_event_bound': bool(source_id and source_url and article.get('url') == source_url),
        'public_https_source': parsed_url.scheme == 'https'
                               and parsed_url.hostname in allowed_hosts
                               and parsed_url.username is None and parsed_url.password is None,
        'run_executed': run.get('executed') is True,
        'acquisition_succeeded': trace.get('status') == 'succeeded',
        'trace_evidence_bound': bool(bound_evidence)
                                 and bound_evidence.get('text') == body,
        'trace_evidence_unverified': bool(bound_evidence)
                                     and bound_evidence.get('verified') is False,
        'first_line_quote_exact': bool(quote) and body.splitlines()[0] == quote
                                  and bool(bound_evidence)
                                  and quote == evidence_first_line,
        'quote_has_visible_text': bool(quote.strip()),
        'quote_length_le_1000': 0 < len(quote) <= 1000,
        'page_version_bound': bool(PAGE_VERSION.fullmatch(page_version))
                              and page_version in (trace.get('page_versions') or []),
        'capture_bound': bool(capture) and capture.get('page_version') == page_version
                         and capture.get('source_url') == source_url,
        'capture_id_present': bool(capture.get('capture_id')),
        'evidence_unverified': bool(capture) and capture.get('verified') is False,
        'comments_not_used': report.get('comments') is None,
        'egress_allowlisted': bool(allowed) and all(
            _mapping(item).get('host') in allowed_hosts for item in allowed),
        'holdout_disjoint': holdout_check.get('checked') is True,
    }
    failed = [name for name, passed in checks.items() if not passed]
    if failed:
        raise ValueError(f'{source_id or "unknown"}: signal card checks failed: {failed}')
    acquisition = {key: trace.get(key) for key in
                   ('schema', 'policy', 'page_versions', 'cost', 'steps', 'stop_reason', 'gap')}
    acquisition['captures'] = captures
    bound_evidence_ref = {key: value for key, value in bound_evidence.items() if key != 'text'}
    bound_evidence_ref['text_sha256'] = hashlib.sha256(body.encode('utf-8')).hexdigest()
    acquisition['evidence'] = [bound_evidence_ref]
    package = {
        'schema': DELIVERY_SCHEMA,
        'delivery_kind': 'signal_card',
        'candidate': CANDIDATE,
        'event': {
            'event_id': delivery_id,
            'source_event_id': source_id,
            'title': quote,
            'url': source_url,
            'source': event.get('source'),
            'published_at': event.get('published_at'),
        },
        'signal_card': {
            'schema': SIGNAL_CARD_SCHEMA,
            'status': 'signal_only_not_fact_pack',
            'quote': quote,
            'source_url': source_url,
            'published_at': event.get('published_at'),
            'observed_at': article.get('fetched_at'),
            'page_version': page_version,
            'capture_id': capture.get('capture_id'),
            'unknowns': list(UNKNOWNS),
        },
        'intelligence': None,
        'material': None,
        'growth_creative': None,
        'evidence': {
            'source_url': source_url,
            'article_title': article.get('title'),
            'fetched_at': article.get('fetched_at'),
            'acquisition': acquisition,
        },
        'checks': {
            'checks': checks,
            'passed': all(checks.values()),
            'quote_supported': 1,
            'quote_total': 1,
            'unsupported_numeric_count': 0,
        },
        'holdout_check': holdout_check,
        'status': 'draft',
        'note': '本地人工审核候选：仅作者原话信号，不是事件事实包；未发布、未导出公开静态页。',
    }
    reviewed = review_package(package)
    for risk in ('signal_only_not_fact_pack', 'publication_not_authorized'):
        if risk not in reviewed['review']['risks']:
            reviewed['review']['risks'].append(risk)
    return reviewed


def _merge_local_cards(cards: Sequence[Mapping[str, Any]], delivery_root: Path) -> int:
    index_path = delivery_root / 'index.json'
    index = json.loads(index_path.read_text(encoding='utf-8')) if index_path.is_file() else {
        'schema': 'v4-delivery-index-v0.1', 'deliveries': []}
    if not isinstance(index, dict):
        raise ValueError('local delivery index 不是对象')
    rows = [row for row in index.get('deliveries') or [] if isinstance(row, dict)]
    previous_by_id: dict[str, dict[str, Any]] = {}
    for card in cards:
        event_id = card['event']['event_id']
        existing = next((row for row in rows if row.get('event_id') == event_id), None)
        delivery_path = delivery_root / event_id
        previous_path = delivery_path / 'delivery.json'
        if previous_path.is_file():
            previous = json.loads(previous_path.read_text(encoding='utf-8'))
            if not isinstance(previous, dict) or previous.get('delivery_kind') != 'signal_card':
                raise ValueError(f'delivery id collision: {event_id}')
            previous_by_id[event_id] = previous
        elif existing is not None or delivery_path.exists():
            raise ValueError(f'existing delivery path blocks signal card: {event_id}')

    packages: list[tuple[str, dict[str, Any]]] = []
    replacement_ids = {str(card['event']['event_id']) for card in cards}
    for card in cards:
        event_id = str(card['event']['event_id'])
        package = review_package(dict(card), previous_by_id.get(event_id))
        for risk in ('signal_only_not_fact_pack', 'publication_not_authorized'):
            if risk not in package['review']['risks']:
                package['review']['risks'].append(risk)
        packages.append((event_id, package))
    new_rows = [row for row in rows if row.get('event_id') not in replacement_ids]
    for event_id, package in packages:
        new_rows.append({
            'event_id': event_id,
            'title': package['event'].get('title'),
            'kind': 'signal_card',
            'status': package['status'],
            'checks_passed': package['checks']['passed'],
            'delivery': f'{event_id}/delivery.json',
            'preview': f'{event_id}/preview.html',
            'review_status': package.get('review', {}).get('status'),
            'review_risks': package.get('review', {}).get('risks') or [],
            'published_at': package['event'].get('published_at'),
        })
    index['schema'] = 'v4-delivery-index-v0.1'
    index['generated_at'] = datetime.now(timezone.utc).isoformat()
    index['deliveries'] = new_rows
    index['note'] = '共享前端本地索引：三类型交付与短帖信号卡；自动检查不等于人工审核或发布。'

    paths = [index_path]
    for event_id, _ in packages:
        paths.extend([delivery_root / event_id / 'delivery.json',
                      delivery_root / event_id / 'preview.html'])
    backups = {path: path.read_bytes() if path.is_file() else None for path in paths}
    try:
        for event_id, package in packages:
            target = delivery_root / event_id
            target.mkdir(parents=True, exist_ok=True)
            atomic_write_json(target / 'delivery.json', package)
            atomic_write_text(target / 'preview.html', render_html(package))
        atomic_write_json(index_path, index)
    except Exception:
        for path, content in reversed(list(backups.items())):
            if content is None:
                path.unlink(missing_ok=True)
            else:
                path.write_bytes(content)
        raise
    return len(cards)


def evaluate_directory(observations: str | Path, out_dir: str | Path, *,
                       holdout_events: str | Path | None = None,
                       delivery_root: str | Path | None = None,
                       dataset_role: str = 'development',
                       frozen_events: str | Path | None = None) -> dict[str, Any]:
    if dataset_role not in ('development', 'holdout'):
        raise ValueError('dataset_role 必须是 development 或 holdout')
    root = Path(observations)
    paths = sorted(root.glob('*-observation.json'))
    if not paths:
        raise ValueError('没有找到 *-observation.json')
    reports = [json.loads(path.read_text(encoding='utf-8')) for path in paths]
    ids = [str(_mapping(item.get('event')).get('event_id') or '') for item in reports]
    if any(not item for item in ids) or len(ids) != len(set(ids)):
        raise ValueError('观察包缺少 event_id 或 event_id 重复')
    holdout_check = _holdout_check(reports, holdout_events)
    frozen_set_check = _frozen_set_check(
        reports, frozen_events, required=dataset_role == 'holdout')
    declared_manifests = None
    if dataset_role == 'holdout':
        frozen_doc = json.loads(Path(frozen_events).read_text(encoding='utf-8'))
        declared_manifests = frozen_doc.get('excluded_manifests')
        if not isinstance(declared_manifests, list) or len(declared_manifests) < 2:
            raise ValueError('冻结留出清单必须声明至少两个 excluded_manifests')
    exclusion_checks = _aggregate_exclusion_checks(
        reports, required=dataset_role == 'holdout', declared_manifests=declared_manifests)
    out_dir = Path(out_dir)
    cards: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    rows: list[dict[str, Any]] = []
    cost_rows: list[dict[str, Any]] = []
    baseline_failures: list[str] = []
    with output_lock(out_dir):
        for report in reports:
            source_id = str(_mapping(report.get('event')).get('event_id') or '')
            run = _mapping(_mapping(report.get('runs')).get('article_adaptive'))
            legacy_run = _mapping(_mapping(report.get('runs')).get('article_legacy'))
            cost = _mapping(_trace(run).get('cost'))
            legacy_cost = _mapping(_trace(legacy_run).get('cost'))
            cost_rows.append({
                'source_event_id': source_id,
                'article_adaptive_units': cost.get('units', 0),
                'article_legacy_units': legacy_cost.get('units', 0),
            })
            event_meta = _mapping(report.get('event'))
            allowed_hosts = {str(item) for item in event_meta.get('allowed_hosts') or []}
            egress_records = legacy_run.get('egress') if isinstance(
                legacy_run.get('egress'), list) else []
            allowed_records = [item for item in egress_records
                               if _mapping(item).get('decision') == 'allowed']
            legacy_egress_ok = (bool(egress_records) and bool(allowed_records)
                                and all(_mapping(item).get('host') in allowed_hosts
                                        for item in allowed_records))
            baseline_ready = (_trace(legacy_run).get('status') == 'succeeded'
                              and legacy_egress_ok)
            if ('baseline_ready' in report
                    and report.get('baseline_ready') is not baseline_ready):
                raise ValueError(f'{source_id}: baseline_ready 与 legacy trace/egress 不一致')
            if not baseline_ready:
                baseline_failures.append(source_id)
            try:
                card = build_signal_card(report, holdout_events=holdout_events)
            except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
                failures.append({'event_id': source_id, 'error': str(exc)})
                continue
            cards.append(card)
            event = card['event']
            rows.append({
                'event_id': event['event_id'], 'source_event_id': source_id,
                'title': event.get('title'), 'quote_chars': len(card['signal_card']['quote']),
                'article_adaptive_units': cost.get('units', 0),
                'article_legacy_units': legacy_cost.get('units', 0),
                'checks_passed': card['checks']['passed'],
                'review_status': card['review']['status'],
            })
            target = out_dir / 'cards' / event['event_id']
            target.mkdir(parents=True, exist_ok=True)
            atomic_write_json(target / 'delivery.json', card)
            atomic_write_text(target / 'preview.html', render_html(card))
        baseline_ok = not baseline_failures
        baseline_required_ok = baseline_ok or dataset_role != 'holdout'
        passed = not failures and len(cards) == len(reports) and baseline_required_ok
        merged = 0
        if passed and delivery_root is not None:
            with output_lock(Path(delivery_root)):
                merged = _merge_local_cards(cards, Path(delivery_root))
        human_approvals = 0
        merged_status_by_id: dict[str, str] = {}
        if merged:
            for card in cards:
                package = json.loads((Path(delivery_root) / card['event']['event_id'] /
                                      'delivery.json').read_text(encoding='utf-8'))
                merged_card_dir = out_dir / 'cards' / card['event']['event_id']
                atomic_write_json(merged_card_dir / 'delivery.json', package)
                atomic_write_text(merged_card_dir / 'preview.html', render_html(package))
                status = str(package.get('review', {}).get('status') or '')
                merged_status_by_id[card['event']['event_id']] = status
                human_approvals += int(status == 'approved')
            for row in rows:
                row['review_status'] = merged_status_by_id.get(row['event_id'],
                                                               row['review_status'])
        adaptive_units = sum(row['article_adaptive_units'] for row in cost_rows)
        legacy_units = sum(row['article_legacy_units'] for row in cost_rows)
        result = {
            'schema': EVALUATION_SCHEMA,
            'candidate': CANDIDATE,
            'dataset_role': dataset_role,
            'status': ('passed_local_review_only' if passed and merged else
                       'passed_inactive' if passed else 'failed_inactive'),
            'frozen_events': len(reports),
            'frozen_development_events': len(reports) if dataset_role == 'development' else None,
            'frozen_holdout_events': len(reports) if dataset_role == 'holdout' else None,
            'frozen_set_check': frozen_set_check,
            'holdout_check': holdout_check,
            'exclusion_checks': exclusion_checks,
            'acceptance_thresholds': dict(ACCEPTANCE_THRESHOLDS),
            'signal_cards_built': len(cards),
            'signal_cards_built_rate': len(cards) / len(reports),
            'signal_cards_merged_local': merged,
            'business_fact_packs': 0,
            'quote_supported': len(cards),
            'quote_total': len(reports),
            'unsupported_numeric_count': 0,
            'article_adaptive_units': adaptive_units,
            'article_legacy_units': legacy_units,
            'adaptive_to_legacy_ratio': (adaptive_units / legacy_units
                                         if legacy_units else None),
            'model_calls': 0,
            'facts_generated': 0,
            'public_deliveries': 0,
            'human_approvals': human_approvals,
            'promoted_strategies': [],
            'cost_rows': cost_rows,
            'baseline_failures': baseline_failures,
            'baseline_ok': baseline_ok,
            'baseline_required_ok': baseline_required_ok,
            'events': rows,
            'failures': failures,
            'boundary': ('信号卡只保留作者原话与未知项，不是事件事实包；仅本地人工审核，未发布、未公开导出。'
                         if holdout_check['checked'] else
                         '未提供留出集清单，不能声称留出集不重叠；信号卡不是事实包，未发布。'),
        }
        atomic_write_json(out_dir / 'candidate-evaluation.json', result)
        atomic_write_json(out_dir / 'candidate-summary.json', result)
    return result


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--observations', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--holdout-events')
    parser.add_argument('--frozen-events')
    parser.add_argument('--delivery-root')
    parser.add_argument('--dataset-role', choices=('development', 'holdout'),
                        default='development')
    args = parser.parse_args(argv)
    try:
        result = evaluate_directory(args.observations, args.out,
                                    holdout_events=args.holdout_events,
                                    delivery_root=args.delivery_root,
                                    dataset_role=args.dataset_role,
                                    frozen_events=args.frozen_events)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f'信号卡评测失败: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return (0 if result['signal_cards_built'] == result['frozen_events']
            and result['baseline_required_ok'] else 1)


if __name__ == '__main__':
    raise SystemExit(main())
