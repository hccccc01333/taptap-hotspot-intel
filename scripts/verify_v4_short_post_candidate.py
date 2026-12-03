"""Rebuild the short-post candidate evaluation from retained observation receipts."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json  # noqa: E402

SCHEMA = 'v4-short-post-candidate-evaluation-v0.1'
OBSERVATION_SCHEMA = 'v4-short-post-observation-v0.1'


def _trace(run: Mapping[str, Any]) -> Mapping[str, Any]:
    value = run.get('trace')
    return value if isinstance(value, Mapping) else {}


def evaluate_directory(observations: str | Path, *,
                       holdout_events: str | Path | None = None,
                       long_post_probe: str | Path | None = None) -> dict[str, Any]:
    root = Path(observations)
    paths = sorted(root.glob('*-observation.json'))
    if not paths:
        raise ValueError('没有找到 *-observation.json')
    reports = [json.loads(path.read_text(encoding='utf-8')) for path in paths]
    ids = [str(item.get('event', {}).get('event_id') or '') for item in reports]
    urls = [str(item.get('event', {}).get('url') or '') for item in reports]
    if any(not item for item in ids) or len(ids) != len(set(ids)):
        raise ValueError('观察包缺少 event_id 或 event_id 重复')
    if any(not item for item in urls):
        raise ValueError('观察包缺少 url')
    if any(item.get('schema') != OBSERVATION_SCHEMA for item in reports):
        raise ValueError('观察包 schema 不符合候选契约')
    holdout_check: dict[str, Any] = {'checked': False}
    if holdout_events is not None:
        frozen = json.loads(Path(holdout_events).read_text(encoding='utf-8'))
        holdout = frozen.get('events') if isinstance(frozen, Mapping) else None
        if not isinstance(holdout, list) or not holdout:
            raise ValueError('holdout events 必须是非空数组')
        holdout_ids = {str(item.get('event_id') or '') for item in holdout if isinstance(item, Mapping)}
        holdout_urls = {str(item.get('url') or '') for item in holdout if isinstance(item, Mapping)}
        id_overlap = sorted(set(ids) & holdout_ids)
        url_overlap = sorted(set(urls) & holdout_urls)
        if id_overlap or url_overlap:
            raise ValueError(f'开发集与冻结留出集重叠: ids={id_overlap} urls={url_overlap}')
        holdout_check = {'checked': True, 'path': str(holdout_events),
                         'id_overlap': [], 'url_overlap': []}

    rows: list[dict[str, Any]] = []
    for report in reports:
        runs = report.get('runs') or {}
        article = report.get('article') or {}
        comments = report.get('comments') or {}
        article_run = runs.get('article_adaptive') or {}
        legacy_run = runs.get('article_legacy') or {}
        comments_run = runs.get('comments_adaptive') or {}
        rows.append({
            'event_id': report['event']['event_id'],
            'article_chars': len(article.get('body') or ''),
            'comments_chars': len(comments.get('body') or ''),
            'page_version': article.get('page_version'),
            'article_adaptive_status': _trace(article_run).get('status'),
            'article_legacy_status': _trace(legacy_run).get('status'),
            'comments_adaptive_status': _trace(comments_run).get('status'),
            'comments_gap': _trace(comments_run).get('gap'),
            'article_adaptive_units': (_trace(article_run).get('cost') or {}).get('units', 0),
            'article_legacy_units': (_trace(legacy_run).get('cost') or {}).get('units', 0),
            'comments_adaptive_units': (_trace(comments_run).get('cost') or {}).get('units', 0),
            'delivered': bool(report.get('delivered')),
        })

    probe_result: dict[str, Any] | None = None
    if long_post_probe is not None:
        probe = json.loads(Path(long_post_probe).read_text(encoding='utf-8'))
        outcome = probe.get('outcome') or {}
        probe_result = {
            'event_id': (probe.get('run') or {}).get('event_id'),
            'comments_captured': outcome.get('status') == 'captured',
            'source': str(long_post_probe),
        }

    return {
        'schema': SCHEMA,
        'candidate': 'short_post_comment_evidence_v1',
        'status': ('passed_inactive' if all(row['delivered'] for row in rows)
                   else 'failed_inactive'),
        'frozen_development_events': len(rows),
        'holdout_check': holdout_check,
        'holdout_events_used': 0 if holdout_check['checked'] else None,
        'baseline_business_qualified': sum(row['article_chars'] >= 200 for row in rows),
        'candidate_observations_delivered': sum(row['delivered'] for row in rows),
        'article_adaptive_successes': sum(
            row['article_adaptive_status'] == 'succeeded' for row in rows),
        'article_legacy_successes': sum(
            row['article_legacy_status'] == 'succeeded' for row in rows),
        'comments_adaptive_successes': sum(
            row['comments_adaptive_status'] == 'succeeded' for row in rows),
        'cost_units': {
            'article_adaptive': sum(row['article_adaptive_units'] for row in rows),
            'article_legacy': sum(row['article_legacy_units'] for row in rows),
            'comments_adaptive': sum(row['comments_adaptive_units'] for row in rows),
        },
        'events': rows,
        'long_post_probe': probe_result,
        'model_calls': 0,
        'facts_generated': 0,
        'public_deliveries': 0,
        'human_approvals': 0,
        'promoted_strategies': [],
        'boundary': ('主帖 200 字门槛未放宽；评论没有进入主帖引文；失败候选保持未激活。'
                     if holdout_check['checked'] else
                     '未提供留出集清单，不能声称留出集不重叠；候选保持未激活。'),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--observations', required=True)
    parser.add_argument('--holdout-events')
    parser.add_argument('--long-post-probe')
    parser.add_argument('--out', required=True)
    args = parser.parse_args(argv)
    try:
        result = evaluate_directory(args.observations, holdout_events=args.holdout_events,
                                    long_post_probe=args.long_post_probe)
        atomic_write_json(args.out, result)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f'评测验证失败: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
