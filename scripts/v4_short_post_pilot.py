"""Evaluate a short-post observation candidate with separate article/comment evidence.

This is an offline-evaluation runner, not a production collector. It never calls a
model, never merges comments into the article body, and never publishes. A valid
observation requires semantic ``article_body`` and ``comments`` evidence from the
same page version, plus an article-only legacy baseline for cost comparison.
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
import time
import unicodedata
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from acquisition import model  # noqa: E402
from context.file_io import atomic_write_json, atomic_write_text, output_lock  # noqa: E402
from scripts.v4_live_business_pilot import (  # noqa: E402
    DEFAULT_BUDGET,
    BusinessEvent,
    _driver_factory,
    _role_evidence,
    _run_one,
    build_goal,
    load_events,
)

SCHEMA = 'v4-short-post-observation-v0.1'


def build_comments_goal(event: BusinessEvent) -> model.ResearchGoal:
    objective = model.Objective(
        objective_id='public_comments',
        question='提取该公开帖子的评论区文本；评论只作为评论证据，不替代主帖正文或事实核验。',
        answer_kind='text',
        region_hints=('comments',),
        required=True,
    )
    return model.ResearchGoal(
        task_id=f'short_post::{event.event_id}::comments',
        question=objective.question,
        objectives=(objective,),
        allowed_hosts=event.allowed_hosts,
        policy_note='短帖候选评测；主帖与评论分角色取证，不合并、不发布',
    )


def _check(check_id: str, passed: bool, expected: str, actual: str) -> dict[str, Any]:
    return {'id': check_id, 'passed': bool(passed), 'expected': expected, 'actual': actual}


def _normalized_text(value: Any) -> str:
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(value or '')))


def _payloads_separate(article: Mapping[str, Any] | None,
                       comments: Mapping[str, Any] | None) -> bool:
    if not article or not comments:
        return False
    article_text = _normalized_text(article.get('body'))
    comment_text = _normalized_text(comments.get('body'))
    if not article_text or not comment_text or article_text == comment_text:
        return False
    if article_text in comment_text or comment_text in article_text:
        return False
    article_lines = {_normalized_text(line) for line in str(article.get('body') or '').splitlines()
                     if _normalized_text(line)}
    comment_lines = {_normalized_text(line) for line in str(comments.get('body') or '').splitlines()
                     if _normalized_text(line)}
    if article_lines & comment_lines:
        return False
    longest = difflib.SequenceMatcher(None, article_text, comment_text,
                                      autojunk=False).find_longest_match()
    return longest.size < 4


def _egress_ok(run: Mapping[str, Any], event: BusinessEvent) -> bool:
    records = run.get('egress') if isinstance(run.get('egress'), list) else []
    allowed = [item for item in records if item.get('decision') == 'allowed']
    return bool(records) and bool(allowed) and all(
        item.get('host') in event.allowed_hosts for item in allowed)


def _trace(run: Mapping[str, Any]) -> Mapping[str, Any]:
    value = run.get('trace')
    return value if isinstance(value, Mapping) else {}


def _mechanical_checks(event: BusinessEvent, runs: Mapping[str, Mapping[str, Any]],
                       article: Mapping[str, Any] | None,
                       comments: Mapping[str, Any] | None,
                       article_captures: Sequence[Mapping[str, Any]],
                       comment_captures: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    article_run = runs.get('article_adaptive') or {}
    baseline_run = runs.get('article_legacy') or {}
    comment_run = runs.get('comments_adaptive') or {}
    article_version = (article or {}).get('page_version')
    comment_version = (comments or {}).get('page_version')
    all_evidence = [item for run in runs.values()
                    for item in (_trace(run).get('evidence') or []) if isinstance(item, dict)]
    return [
        _check('article_adaptive_succeeded', _trace(article_run).get('status') == 'succeeded',
               'article adaptive succeeded', str(_trace(article_run).get('status'))),
        _check('article_legacy_succeeded', _trace(baseline_run).get('status') == 'succeeded',
               'article legacy_v3 succeeded', str(_trace(baseline_run).get('status'))),
        _check('comments_adaptive_succeeded', _trace(comment_run).get('status') == 'succeeded',
               'comments adaptive succeeded', str(_trace(comment_run).get('status'))),
        _check('article_body_evidence', bool(article_captures),
               'semantic article_body evidence', f'captures={len(article_captures)}'),
        _check('comments_evidence', bool(comment_captures),
               'semantic comments evidence', f'captures={len(comment_captures)}'),
        _check('same_page_version', bool(article_version and comment_version
                                         and article_version == comment_version),
               'article and comments share one page_version',
               f'article={article_version} comments={comment_version}'),
        _check('roles_not_merged', _payloads_separate(article, comments),
               'article and comments have no normalized containment, shared lines, or shared 4-char clause',
               'separate' if _payloads_separate(article, comments) else 'overlap_or_missing'),
        _check('evidence_not_verified', bool(all_evidence) and all(
            item.get('verified') is False for item in all_evidence),
            'all evidence remains unverified', f"verified={sum(bool(i.get('verified')) for i in all_evidence)}"),
        *[_check(f'{name}_egress_allowlist', _egress_ok(run, event),
                 'allowed egress stays on frozen hosts', name)
          for name, run in runs.items()],
    ]


def _summary(event: BusinessEvent, runs: Mapping[str, Mapping[str, Any]],
             article: Mapping[str, Any] | None, comments: Mapping[str, Any] | None,
             delivered: bool) -> dict[str, Any]:
    def cost(name: str) -> dict[str, Any]:
        return dict(_trace(runs.get(name) or {}).get('cost') or {})

    return {
        'event_id': event.event_id,
        'title': event.title,
        'url': event.url,
        'delivered': delivered,
        'article_chars': len((article or {}).get('body') or ''),
        'comments_chars': len((comments or {}).get('body') or ''),
        'page_version': (article or {}).get('page_version'),
        'article_adaptive': {'status': _trace(runs.get('article_adaptive') or {}).get('status'),
                             'cost': cost('article_adaptive')},
        'article_legacy': {'status': _trace(runs.get('article_legacy') or {}).get('status'),
                           'cost': cost('article_legacy')},
        'comments_adaptive': {'status': _trace(runs.get('comments_adaptive') or {}).get('status'),
                              'cost': cost('comments_adaptive')},
    }


def _render_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        '# V4 短帖观察候选评测', '',
        f"- 事件：{report.get('event', {}).get('title')}",
        f"- 来源：{report.get('event', {}).get('url')}",
        f"- 观察完整：{'是' if report.get('delivered') else '否'}",
        f"- 主帖字符：{len((report.get('article') or {}).get('body') or '')}",
        f"- 评论字符：{len((report.get('comments') or {}).get('body') or '')}", '',
        '主帖与评论是独立证据角色；评论不替代主帖正文。本报告不调用模型、不证明事实、不发布。', '',
        '## 机械检查', '',
    ]
    for item in report.get('mechanical_checks') or []:
        lines.append(f"- {'通过' if item.get('passed') else '失败'} `{item['id']}`：{item['actual']}")
    lines.extend(['', '## 错误', ''])
    errors = report.get('errors') or []
    lines.extend([f'- {error}' for error in errors] or ['- 无'])
    return '\n'.join(lines) + '\n'


def _check_holdout_disjoint(events: Sequence[BusinessEvent],
                            holdout_events: str | Path) -> dict[str, Any]:
    frozen = json.loads(Path(holdout_events).read_text(encoding='utf-8'))
    holdout = frozen.get('events') if isinstance(frozen, Mapping) else None
    if not isinstance(holdout, list) or not holdout:
        raise ValueError('holdout events 必须是非空数组')
    holdout_ids = {str(item.get('event_id') or '') for item in holdout if isinstance(item, Mapping)}
    holdout_urls = {str(item.get('url') or '') for item in holdout if isinstance(item, Mapping)}
    id_overlap = sorted({event.event_id for event in events} & holdout_ids)
    url_overlap = sorted({event.url for event in events} & holdout_urls)
    if id_overlap or url_overlap:
        raise ValueError(f'开发集与冻结留出集重叠: ids={id_overlap} urls={url_overlap}')
    return {'checked': True, 'path': str(holdout_events), 'id_overlap': [], 'url_overlap': []}


def run_short_pilot(events: Sequence[BusinessEvent], out_dir: str | Path, *,
                    driver_factory: Callable[..., Any] = _driver_factory,
                    budgets: model.Budget = DEFAULT_BUDGET,
                    holdout_events: str | Path | None = None) -> dict[str, Any]:
    if not events:
        raise ValueError('events 不能为空')
    events = tuple(BusinessEvent.from_dict(item.as_dict()) for item in events)
    ids = [item.event_id for item in events]
    if len(ids) != len(set(ids)):
        raise ValueError('event_id 不能重复')
    holdout_check = (_check_holdout_disjoint(events, holdout_events)
                     if holdout_events is not None else {'checked': False})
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
                'comments_adaptive': _run_one(
                    event, 'adaptive', artifacts_root=out_dir / 'acquisition',
                    driver_factory=driver_factory, budgets=budgets,
                    goal=build_comments_goal(event), run_label='comments_adaptive'),
            }
            errors: list[str] = []
            article = comments = None
            article_captures: list[dict[str, Any]] = []
            comment_captures: list[dict[str, Any]] = []
            for key, role, target in (
                    ('article_adaptive', 'article_body', 'article'),
                    ('comments_adaptive', 'comments', 'comments')):
                try:
                    payload, captures = _role_evidence(event, runs[key], role, min_chars=1)
                    if target == 'article':
                        article, article_captures = payload, captures
                    else:
                        comments, comment_captures = payload, captures
                except Exception as exc:
                    errors.append(f'{role}: {type(exc).__name__}: {exc}')
            for name, run in runs.items():
                if run.get('error'):
                    errors.append(f'{name}: {run["error"]}')
                if _trace(run).get('status') != 'succeeded':
                    errors.append(f'{name}: {_trace(run).get("status") or "no_trace"}')
            checks = _mechanical_checks(event, runs, article, comments,
                                        article_captures, comment_captures)
            delivered = bool(article and comments and not errors
                             and all(item['passed'] for item in checks))
            summary = _summary(event, runs, article, comments, delivered)
            report = {
                'schema': SCHEMA,
                'started_at': started_at,
                'event': event.as_dict(),
                'holdout_check': holdout_check,
                'delivered': delivered,
                'article': article,
                'comments': comments,
                'article_captures': article_captures,
                'comment_captures': comment_captures,
                'runs': runs,
                'mechanical_checks': checks,
                'errors': errors,
                'human_review': [
                    '核对主帖区域没有混入侧栏或评论',
                    '核对评论区域没有混入推荐内容或登录墙',
                    '逐条区分作者自述、玩家评论和未知事实',
                    '确认评论使用与发布权限；未授权不发布',
                ],
                'boundary': '候选观察包，不调用模型、不证明事实、不构成人工批准或发布许可',
            }
            atomic_write_json(out_dir / f'{event.event_id}-observation.json', report)
            atomic_write_text(out_dir / f'{event.event_id}-observation.md', _render_markdown(report))
            summaries.append(summary)
        atomic_write_json(out_dir / 'summary.json', {
            'schema': SCHEMA,
            'started_at': started_at,
            'events': summaries,
            'holdout_check': holdout_check,
            'boundary': ('短帖候选开发集评测；已校验与冻结留出集不重叠'
                         if holdout_check['checked'] else
                         '短帖候选评测；未提供留出集清单，不得声称留出集不重叠'),
        })
    return {'schema': SCHEMA, 'events': len(summaries),
            'delivered': sum(item['delivered'] for item in summaries),
            'failures': [item['event_id'] for item in summaries if not item['delivered']],
            'out': str(out_dir)}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--events', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--holdout-events')
    args = parser.parse_args(argv)
    try:
        result = run_short_pilot(load_events(args.events), args.out,
                                 holdout_events=args.holdout_events)
    except (OSError, ValueError) as exc:
        print(f'配置或输出错误: {exc}', file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result['delivered'] == result['events'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
