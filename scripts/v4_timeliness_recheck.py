"""V4 active re-check / replacement-evidence runner (deterministic, offline).

Reads a stored context observation and a new observation (already captured by
the acquisition layer), decides whether the page version changed and which
facts lost verbatim support, then — only with ``--confirm`` — ingests the new
business pack into the context store and invalidates any human approval on the
matching delivery. It never fetches pages, calls models, approves content or
publishes anything.

Usage::

    python -X utf8 scripts/v4_timeliness_recheck.py \
        --observed docs_local/evaluations/.../event-observation.json \
        --store data/v4/context.sqlite3 --out docs_local/evaluations/recheck \
        [--pack-dir <business pack>] [--delivery-root data/v4/deliveries] [--confirm]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context import engine  # noqa: E402
from context.file_io import atomic_write_json  # noqa: E402
from context.timeliness import canonical_url, recheck_event  # noqa: E402

SCHEMA = 'v4-timeliness-recheck-run-v0.1'


def load_observation(path: str | Path) -> dict[str, Any]:
    """Normalise a captured observation file into the recheck input contract."""
    raw = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(raw, dict):
        raise ValueError('observation 必须是 JSON 对象')
    event = raw.get('event') if isinstance(raw.get('event'), dict) else {}
    article = raw.get('article') if isinstance(raw.get('article'), dict) else {}
    facts = raw.get('facts') if isinstance(raw.get('facts'), list) else []
    if not facts and isinstance(raw.get('final'), dict):
        parsed = raw['final'].get('parsed') if isinstance(raw['final'].get('parsed'), dict) else {}
        values = parsed.get('facts')
        facts = values if isinstance(values, list) else []
    run = raw.get('run') if isinstance(raw.get('run'), dict) else {}
    if not run:
        runs = raw.get('runs') if isinstance(raw.get('runs'), dict) else {}
        article_run = runs.get('article_adaptive')
        chosen = article_run if isinstance(article_run, dict) else None
        if chosen is None and runs:
            chosen = next((value for value in runs.values() if isinstance(value, dict)), None)
        if chosen:
            run = {'executed': chosen.get('executed'),
                   'error': chosen.get('error'),
                   'failure_stage': chosen.get('failure_stage')}
        else:
            run = {'executed': None}
    captures = raw.get('article_captures')
    if not isinstance(captures, list):
        captures = raw.get('captures') if isinstance(raw.get('captures'), list) else []
    return {
        'event_id': event.get('event_id'),
        'source_url': event.get('url') or article.get('url'),
        'page_version': article.get('page_version'),
        'article': {'body': article.get('body'), 'url': article.get('url'),
                    'fetched_at': article.get('fetched_at')},
        'facts': [item for item in facts if isinstance(item, dict)],
        'captures': captures,
        'run': run,
        'observed_at': article.get('fetched_at') or raw.get('started_at'),
        'source_file': str(path),
    }


def stored_from_db(db_path: str | Path, event_id: str) -> dict[str, Any] | None:
    detail = engine.event_detail(event_id, db_path)
    if not detail or not detail.get('event'):
        return None
    # created_at has second precision; rowid breaks ties when two versions land
    # in the same second, otherwise a recheck would keep seeing the old version.
    conn = engine.connect(db_path)
    try:
        row = conn.execute('''SELECT page_version FROM event_version WHERE event_id=?
                              ORDER BY created_at DESC, rowid DESC LIMIT 1''',
                           (event_id,)).fetchone()
    finally:
        conn.close()
    return {
        'event_id': event_id,
        'source_url': detail['event'].get('source_url'),
        'page_version': row['page_version'] if row else '',
        'facts': detail.get('facts') or [],
    }


def pack_binding(pack_dir: str | Path, observed: dict[str, Any]) -> dict[str, Any]:
    """Validate that a business pack describes the same event/URL/version."""
    folder = Path(pack_dir)
    summary = json.loads((folder / 'summary.json').read_text(encoding='utf-8'))
    events = summary.get('events') if isinstance(summary, dict) else None
    if not isinstance(events, list) or not any(
            isinstance(item, dict) and item.get('event_id') == observed.get('event_id')
            for item in events):
        raise ValueError('pack summary 不含对应 event_id')
    evidence = json.loads((folder / str(observed['event_id']) / 'evidence.json')
                          .read_text(encoding='utf-8'))
    event = evidence.get('event') if isinstance(evidence.get('event'), dict) else {}
    article = evidence.get('article') if isinstance(evidence.get('article'), dict) else {}
    body = str(article.get('body') or '')
    acquisition = evidence.get('acquisition')
    version = (engine.browser_page_version(acquisition, body) if isinstance(acquisition, dict)
               else 'sha256:' + hashlib.sha256(engine.normalize(body).encode('utf-8')).hexdigest())
    return {
        'event_id_match': event.get('event_id') == observed.get('event_id'),
        'url_match': canonical_url(event.get('url') or article.get('url')) ==
                     canonical_url(observed.get('source_url')),
        'page_version_match': version == observed.get('page_version'),
        'page_version': version,
        'body_sha256': hashlib.sha256(body.encode('utf-8')).hexdigest(),
    }


def refresh_delivery_content(*, delivery_root: str | Path, delivery_id: str,
                             pack_dir: str | Path, observed: dict[str, Any],
                             report: dict[str, Any]) -> dict[str, Any]:
    """Bind a delivery to the new observation without asserting fact correctness.

    The new evidence/acquisition metadata is copied from the business pack. A
    quote that is no longer verbatim in the new body is cleared explicitly and
    marked, never replaced by a silent guess. The final review state is written
    through the existing record_review() path so history and preview stay in sync.
    """
    from context.delivery_review import record_review

    root = Path(delivery_root)
    folder = Path(pack_dir) / str(observed.get('event_id'))
    evidence_path = folder / 'evidence.json'
    if not evidence_path.is_file():
        raise ValueError(f'business pack 缺少 {evidence_path}')
    new_evidence = json.loads(evidence_path.read_text(encoding='utf-8'))
    article = new_evidence.get('article') if isinstance(new_evidence.get('article'), dict) else {}
    body = str(article.get('body') or '')
    path = root / delivery_id / 'delivery.json'
    package = json.loads(path.read_text(encoding='utf-8'))
    package['evidence'] = new_evidence
    if package.get('delivery_kind') == 'signal_card':
        card = package.get('signal_card') if isinstance(package.get('signal_card'), dict) else {}
        quote = str(card.get('quote') or '')
        if engine.normalize(quote) and engine.normalize(quote) in engine.normalize(body):
            card['quote_status'] = 'verbatim_in_current_version'
        else:
            card['quote'] = ''
            card['quote_status'] = 'missing_after_recheck'
        card['page_version'] = observed.get('page_version')
        card['observed_at'] = article.get('fetched_at') or card.get('observed_at')
        acquisition = new_evidence.get('acquisition')
        captures = (acquisition.get('captures') if isinstance(acquisition, dict) else None) or []
        if captures and isinstance(captures[0], dict) and captures[0].get('capture_id'):
            card['capture_id'] = captures[0]['capture_id']
        package['signal_card'] = card
    package['recheck'] = {
        'schema': report['schema'], 'status': report['status'],
        'page_version_old': report['binding'].get('page_version_old'),
        'page_version_new': report['binding'].get('page_version_new'),
        'checked_at': report['generated_at'],
        'requires_human_review': True,
        'note': '证据版本已按新观察刷新；引文与事实仍需人工逐字复核。',
    }
    atomic_write_json(path, package)
    old_version = report['binding'].get('page_version_old')
    new_version = report['binding'].get('page_version_new')
    review = record_review(root, delivery_id, 'needs_review', 'system',
                           f'主动补查证据版本 {old_version or "空"} → {new_version}；'
                           '需按当前页面逐字复核。')
    return {'delivery_id': delivery_id, 'review_status': review['status'],
            'quote_status': (package.get('signal_card') or {}).get('quote_status')}


def _matching_deliveries(root: Path, event_id: str, url: str) -> list[str]:
    found: list[str] = []
    if not root.is_dir():
        return found
    wanted_url = canonical_url(url)
    for folder in sorted(path for path in root.iterdir() if path.is_dir()):
        path = folder / 'delivery.json'
        if not path.is_file():
            continue
        try:
            package = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(package, dict):
            continue
        event = package.get('event') if isinstance(package.get('event'), dict) else {}
        signal = (package.get('signal_card') if isinstance(package.get('signal_card'), dict)
                  else {})
        urls = [event.get('url'), signal.get('source_url'),
                (package.get('evidence') or {}).get('source_url')]
        if (event.get('event_id') == event_id or event.get('source_event_id') == event_id
                or any(canonical_url(item) and canonical_url(item) == wanted_url
                       for item in urls)):
            found.append(folder.name)
    return found


def apply_recheck(*, report: dict[str, Any], observed: dict[str, Any],
                  db_path: str | Path | None, pack_dir: str | Path | None,
                  delivery_root: str | Path | None,
                  refresh_content: bool = False) -> dict[str, Any]:
    """Apply the decided action. Caller must pass --confirm explicitly."""
    applied: dict[str, Any] = {'ingested': False, 'deliveries_invalidated': [],
                               'deliveries_refreshed': [], 'deliveries_skipped': [],
                               'errors': []}
    action = report['decision']['action']
    if not action.startswith('ingest'):
        return applied
    if not pack_dir:
        applied['errors'].append('缺少 --pack-dir，未入库；报告仍可复核。')
        return applied
    binding = pack_binding(pack_dir, observed)
    report['pack_binding'] = binding
    if not (binding['event_id_match'] and binding['url_match']
            and binding['page_version_match']):
        applied['errors'].append('pack 与观察的事件/URL/页面版本绑定不一致，拒绝入库。')
        return applied
    if db_path:
        try:
            applied['ingest_result'] = engine.ingest_pack(pack_dir, db_path)
            applied['ingested'] = True
        except (OSError, ValueError) as exc:
            applied['errors'].append(f'入库失败: {exc}')
            return applied
    if delivery_root:
        from context.delivery_review import record_review
        root = Path(delivery_root)
        old_version = report['binding'].get('page_version_old')
        new_version = report['binding'].get('page_version_new')
        note = (f'主动补查触发证据版本更新：{old_version or "空"} → {new_version}；'
                '原审核失效，需按当前页面逐字复核。')
        for delivery_id in _matching_deliveries(root, str(observed.get('event_id') or ''),
                                                str(observed.get('source_url') or '')):
            try:
                if refresh_content:
                    applied['deliveries_refreshed'].append(
                        refresh_delivery_content(delivery_root=root, delivery_id=delivery_id,
                                                 pack_dir=pack_dir, observed=observed,
                                                 report=report))
                else:
                    package = json.loads((root / delivery_id / 'delivery.json')
                                         .read_text(encoding='utf-8'))
                    if (package.get('review') or {}).get('status') == 'approved':
                        record_review(root, delivery_id, 'needs_review', 'system', note)
                        applied['deliveries_invalidated'].append(delivery_id)
                    else:
                        applied['deliveries_skipped'].append(delivery_id)
            except (OSError, ValueError) as exc:
                applied['errors'].append(f'{delivery_id}: {exc}')
    return applied


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--observed', required=True, help='新观察 JSON（已落盘，不再联网）')
    parser.add_argument('--store', help='context SQLite 路径；提供时读取已存版本并可入库')
    parser.add_argument('--out', required=True, help='报告输出目录')
    parser.add_argument('--pack-dir', help='新业务事件包目录（evidence.json + final.json + summary.json）')
    parser.add_argument('--delivery-root', help='交付根目录；提供时作废旧的人工批准')
    parser.add_argument('--confirm', action='store_true',
                        help='实际入库并作废旧审核；缺省只写报告（dry-run）')
    parser.add_argument('--refresh-content', action='store_true',
                        help='配合 --confirm，把新证据版本写进匹配交付并清空失效引文')
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    observed = load_observation(args.observed)
    event_id = str(observed.get('event_id') or '')
    if not event_id:
        raise ValueError('observation 缺少 event.event_id')
    stored = stored_from_db(args.store, event_id) if args.store else None
    report = recheck_event(stored=stored, observed=observed)
    report['schema'] = SCHEMA
    report['observed_file'] = observed.get('source_file')
    report['dry_run'] = not args.confirm
    report['applied'] = ({'skipped': 'dry_run'}
                         if not args.confirm else
                         apply_recheck(report=report, observed=observed, db_path=args.store,
                                       pack_dir=args.pack_dir,
                                       delivery_root=args.delivery_root,
                                       refresh_content=args.refresh_content))
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    destination = out_dir / f'{event_id}-recheck.json'
    atomic_write_json(destination, report)
    print(json.dumps({'report': str(destination), 'status': report['status'],
                      'action': report['decision']['action'],
                      'dry_run': report['dry_run'],
                      'applied': report['applied']}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
