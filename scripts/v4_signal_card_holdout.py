"""Run a frozen holdout for the article-only short-post signal-card candidate.

The runner performs adaptive acquisition plus a legacy_v3 article baseline. It
never requests comments, calls a model, generates facts, approves, or publishes.
Every event keeps its receipts, egress decisions, failures and relative cost.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from acquisition import model  # noqa: E402
from context.file_io import atomic_write_json, atomic_write_text, output_lock  # noqa: E402
from scripts.v4_signal_card import _canonical_url  # noqa: E402
from scripts.v4_live_business_pilot import (  # noqa: E402
    DEFAULT_BUDGET,
    BusinessEvent,
    _driver_factory,
    _role_evidence,
    _run_one,
    build_goal,
    load_events,
)
from scripts.v4_short_post_pilot import _check, _egress_ok, _trace  # noqa: E402

SCHEMA = 'v4-short-post-observation-v0.1'


def check_exclusions(events: Sequence[BusinessEvent],
                     manifests: Sequence[str | Path]) -> list[dict[str, Any]]:
    """Prove event IDs and URLs are disjoint from every prior frozen manifest."""
    checks: list[dict[str, Any]] = []
    ids = {event.event_id for event in events}
    urls = {_canonical_url(event.url) for event in events}
    for raw in manifests:
        path = Path(raw)
        value = json.loads(path.read_text(encoding='utf-8'))
        rows = value.get('events') if isinstance(value, Mapping) else None
        if not isinstance(rows, list) or not rows:
            raise ValueError(f'exclusion manifest 必须含非空 events: {path}')
        excluded_ids = {str(item.get('event_id') or '') for item in rows
                        if isinstance(item, Mapping)}
        excluded_urls = {_canonical_url(item.get('url')) for item in rows
                         if isinstance(item, Mapping)}
        id_overlap = sorted(ids & excluded_ids)
        url_overlap = sorted(urls & excluded_urls)
        if id_overlap or url_overlap:
            raise ValueError(f'留出集与 {path} 重叠: ids={id_overlap} urls={url_overlap}')
        checks.append({'path': str(path), 'checked': True,
                       'sha256': hashlib.sha256(path.read_bytes()).hexdigest(),
                       'id_overlap': [], 'url_overlap': []})
    return checks


def check_manifest_exclusions(events_path: str | Path,
                              manifests: Sequence[str | Path]) -> None:
    """Bind CLI exclusions to the frozen manifest's declared prior datasets."""
    frozen = json.loads(Path(events_path).read_text(encoding='utf-8'))
    declared = frozen.get('excluded_manifests') if isinstance(frozen, Mapping) else None
    if not isinstance(declared, list) or len(declared) < 2:
        raise ValueError('冻结留出清单必须声明至少两个 excluded_manifests')
    declared_paths = {str(Path(item).resolve()) for item in declared}
    requested_paths = {str(Path(item).resolve()) for item in manifests}
    if declared_paths != requested_paths:
        raise ValueError('--exclude-events 与冻结清单 excluded_manifests 不一致')


def _mechanical_checks(event: BusinessEvent, runs: Mapping[str, Mapping[str, Any]],
                       article: Mapping[str, Any] | None,
                       article_captures: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    adaptive = runs.get('article_adaptive') or {}
    legacy = runs.get('article_legacy') or {}
    all_evidence = [item for run in runs.values()
                    for item in (_trace(run).get('evidence') or []) if isinstance(item, dict)]
    return [
        _check('article_adaptive_succeeded', _trace(adaptive).get('status') == 'succeeded',
               'article adaptive succeeded', str(_trace(adaptive).get('status'))),
        _check('article_legacy_succeeded', _trace(legacy).get('status') == 'succeeded',
               'article legacy_v3 succeeded', str(_trace(legacy).get('status'))),
        _check('article_body_evidence', bool(article_captures),
               'semantic article_body evidence', f'captures={len(article_captures)}'),
        _check('evidence_not_verified', bool(all_evidence) and all(
            item.get('verified') is False for item in all_evidence),
            'all evidence remains unverified',
            f"verified={sum(bool(item.get('verified')) for item in all_evidence)}"),
        *[_check(f'{name}_egress_allowlist', _egress_ok(run, event),
                 'allowed egress stays on frozen hosts', name)
          for name, run in runs.items()],
    ]


def _render_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        '# V4 信号卡冻结留出取证', '',
        f"- 事件：{report.get('event', {}).get('title')}",
        f"- 来源：{report.get('event', {}).get('url')}",
        f"- 信号卡可构建：{'是' if report.get('delivered') else '否'}",
        f"- 主帖字符：{len((report.get('article') or {}).get('body') or '')}", '',
        '只取主帖证据；评论未纳入。本报告不调用模型、不证明事实、不构成人工批准或发布许可。', '',
        '## 机械检查', '',
    ]
    for item in report.get('mechanical_checks') or []:
        lines.append(f"- {'通过' if item.get('passed') else '失败'} `{item['id']}`：{item['actual']}")
    lines.extend(['', '## 错误', ''])
    errors = report.get('errors') or []
    lines.extend([f'- {error}' for error in errors] or ['- 无'])
    lines.extend(['', '## 基线错误', ''])
    baseline_errors = report.get('baseline_errors') or []
    lines.extend([f'- {error}' for error in baseline_errors] or ['- 无'])
    return '\n'.join(lines) + '\n'


def run_signal_holdout(events: Sequence[BusinessEvent], out_dir: str | Path, *,
                       frozen_manifest: str | Path | None = None,
                       exclude_events: Sequence[str | Path] = (),
                       driver_factory: Callable[..., Any] = _driver_factory,
                       budgets: model.Budget = DEFAULT_BUDGET) -> dict[str, Any]:
    if not events:
        raise ValueError('events 不能为空')
    if frozen_manifest is None:
        raise ValueError('冻结留出运行必须提供原始 frozen_manifest')
    exclude_paths = tuple(Path(item) for item in exclude_events)
    check_manifest_exclusions(frozen_manifest, exclude_paths)
    if len(exclude_paths) < 2:
        raise ValueError('冻结留出运行必须同时提供开发集与旧留出集两个 --exclude-events 清单')
    if len({str(item.resolve()) for item in exclude_paths}) != len(exclude_paths):
        raise ValueError('--exclude-events 清单不能重复')
    events = tuple(BusinessEvent.from_dict(item.as_dict()) for item in events)
    frozen_events = tuple(load_events(frozen_manifest))
    if ({item.event_id for item in events} != {item.event_id for item in frozen_events}
            or {item.url for item in events} != {item.url for item in frozen_events}
            or len(events) != len(frozen_events)):
        raise ValueError('运行事件与 frozen_manifest 不完全一致')
    ids = [event.event_id for event in events]
    if len(ids) != len(set(ids)):
        raise ValueError('event_id 不能重复')
    exclusions = check_exclusions(events, exclude_paths)
    out_dir = Path(out_dir)
    started_at = time.strftime('%Y-%m-%dT%H:%M:%S%z')
    summaries: list[dict[str, Any]] = []
    with output_lock(out_dir):
        for event in events:
            runs = {
                'article_adaptive': _run_one(
                    event, 'adaptive', artifacts_root=out_dir / 'acquisition',
                    driver_factory=driver_factory, budgets=budgets,
                    goal=build_goal(event), run_label='article_adaptive'),
                'article_legacy': _run_one(
                    event, 'legacy_v3', artifacts_root=out_dir / 'acquisition',
                    driver_factory=driver_factory, budgets=budgets,
                    goal=build_goal(event), run_label='article_legacy'),
            }
            errors: list[str] = []
            baseline_errors: list[str] = []
            article = None
            article_captures: list[dict[str, Any]] = []
            try:
                article, article_captures = _role_evidence(
                    event, runs['article_adaptive'], 'article_body', min_chars=1)
            except Exception as exc:
                errors.append(f'article_body: {type(exc).__name__}: {exc}')
            for name, run in runs.items():
                target = baseline_errors if name == 'article_legacy' else errors
                if run.get('error'):
                    target.append(f'{name}: {run["error"]}')
                if _trace(run).get('status') != 'succeeded':
                    target.append(f'{name}: {_trace(run).get("status") or "no_trace"}')
            checks = _mechanical_checks(event, runs, article, article_captures)
            required_ids = {'article_adaptive_succeeded', 'article_body_evidence',
                            'evidence_not_verified', 'article_adaptive_egress_allowlist'}
            baseline_ids = {'article_legacy_succeeded', 'article_legacy_egress_allowlist'}
            delivered = bool(article and not errors and all(
                item['passed'] for item in checks if item['id'] in required_ids))
            baseline_ready = all(item['passed'] for item in checks
                                 if item['id'] in baseline_ids)
            adaptive_cost = dict(_trace(runs['article_adaptive']).get('cost') or {})
            legacy_cost = dict(_trace(runs['article_legacy']).get('cost') or {})
            report = {
                'schema': SCHEMA,
                'started_at': started_at,
                'event': event.as_dict(),
                'exclusion_checks': exclusions,
                'delivered': delivered,
                'baseline_ready': baseline_ready,
                'article': article,
                'comments': None,
                'article_captures': article_captures,
                'comment_captures': [],
                'runs': runs,
                'mechanical_checks': checks,
                'errors': errors,
                'baseline_errors': baseline_errors,
                'human_review': [
                    '核对主帖区域没有混入侧栏、推荐或评论',
                    '逐字核对首行确实来自作者主帖',
                    '确认信号卡不代表事实包或社区多数意见',
                    '确认引用与发布权限；未授权不发布',
                ],
                'boundary': '冻结留出取证；只取主帖，不调用模型、不证明事实、不构成人工批准或发布许可',
            }
            atomic_write_json(out_dir / f'{event.event_id}-observation.json', report)
            atomic_write_text(out_dir / f'{event.event_id}-observation.md', _render_markdown(report))
            summaries.append({
                'event_id': event.event_id, 'title': event.title, 'url': event.url,
                'delivered': delivered, 'baseline_ready': baseline_ready,
                'article_chars': len((article or {}).get('body') or ''),
                'page_version': (article or {}).get('page_version'),
                'article_adaptive': {'status': _trace(runs['article_adaptive']).get('status'),
                                     'cost': adaptive_cost},
                'article_legacy': {'status': _trace(runs['article_legacy']).get('status'),
                                   'cost': legacy_cost},
            })
        atomic_write_json(out_dir / 'summary.json', {
            'schema': SCHEMA, 'started_at': started_at, 'events': summaries,
            'exclusion_checks': exclusions,
            'boundary': '信号卡候选冻结留出集；未调用模型、未生成事实、未人工批准、未发布',
        })
    return {'schema': SCHEMA, 'events': len(summaries),
            'delivered': sum(item['delivered'] for item in summaries),
            'failures': [item['event_id'] for item in summaries if not item['delivered']],
            'baseline_failures': [item['event_id'] for item in summaries
                                  if not item['baseline_ready']],
            'out': str(out_dir)}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--events', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--exclude-events', action='append', default=[])
    args = parser.parse_args(argv)
    try:
        result = run_signal_holdout(load_events(args.events), args.out,
                                    frozen_manifest=args.events,
                                    exclude_events=args.exclude_events)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        print(f'配置或输出错误: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result['delivered'] == result['events'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
