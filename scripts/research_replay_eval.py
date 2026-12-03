"""回放评测：在真实取证产物上跑研究循环，输出可复查的覆盖与引文报告。

这不是「真实站点采集成功率」：所有正文都来自既有 `evidence.json`（真实页面快照），
本脚本不重新访问站点、不调用模型、不发布。它回答的问题是：

1. 给定一份真实正文，模板问题能覆盖多少、哪些问题确实答不了；
2. 逐字引文抽取在真实文本上是否可用（引文是否可回到原文）；
3. 不同事件类型模板在同一份真实正文上的覆盖差异。

用法::

    python -X utf8 scripts/research_replay_eval.py \
        --replay-dir docs_local/evaluations/v4-holdout-20261125 \
        --out docs_local/evaluations/research-replay-20261202
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from acquisition.model import Budget  # noqa: E402
from acquisition.store import AcquisitionStore  # noqa: E402
from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402
from research.loop import ResearchRunner  # noqa: E402
from research.model import ResearchLead, normalize_text  # noqa: E402
from research.planner import plan_with_template  # noqa: E402
from research.replay import ReplayDriver, ReplayError, load_replay_event  # noqa: E402

TZ = timezone(timedelta(hours=8))
EVENT_TYPES = ('event', 'patch', 'collab', 'controversy')
SCHEMA = 'research-replay-eval-v0.1'
#: 低于该长度的正文无法被 ``ingest_pack`` 接受，回放评测里直接跳过并记录。
MIN_BODY_CHARS = 200


def find_evidence(replay_dirs: Sequence[Path]) -> list[Path]:
    paths: list[Path] = []
    for replay_dir in replay_dirs:
        paths.extend(sorted(replay_dir.rglob('*/evidence.json')))
    return paths


def collect_events(paths: Sequence[Path]) -> tuple[list[tuple[Any, Path]], list[dict[str, str]],
                                                   list[dict[str, str]]]:
    """按 event_id 去重：同一事件的多份快照取正文最长的一份，并保留来源路径。

    返回 ``(events, errors, skipped)``；正文不足 200 字属于「跳过」而不是错误。
    """
    best: dict[str, tuple[int, Any, Path]] = {}
    errors: list[dict[str, str]] = []
    skipped: list[dict[str, str]] = []
    for path in paths:
        try:
            event = load_replay_event(path)
        except ReplayError as exc:
            errors.append({'path': str(path), 'error': str(exc)})
            continue
        if len(event.body) < MIN_BODY_CHARS:
            skipped.append({'path': str(path),
                            'reason': f'article.body 不足 {MIN_BODY_CHARS} 字'})
            continue
        current = best.get(event.event_id)
        if current is None or len(event.body) > current[0]:
            best[event.event_id] = (len(event.body), event, path)
    return ([(event, path) for _, event, path in best.values()], errors, skipped)


def run_one(event: Any, path: Path, event_type: str, *,
            trim: bool = True, expand: bool = True) -> dict[str, Any]:
    lead = ResearchLead(lead_id=f'lead_{event.event_id}', title=event.title,
                        event_type=event_type, source_urls=(event.url,),
                        observed_at=event.published_at)
    plan = plan_with_template(lead, trim=trim, expand=expand)
    with tempfile.TemporaryDirectory() as tmp:
        store = AcquisitionStore(Path(tmp) / 'store.sqlite3')
        try:
            runner = ResearchRunner(
                driver_factory=lambda source: ReplayDriver(event), store=store,
                budgets=Budget(max_units=24, max_captures=8, max_ocr_calls=8,
                               max_vlm_calls=0, max_steps=30))
            outcome = runner.run(plan, state_path=Path(tmp) / 'state.json')
        finally:
            store.close()
    covered, required = outcome.coverage()
    required_raw = len([item for item in plan.questions if item.required])
    body_normalized = normalize_text(event.body)
    quotes_ok = sum(1 for item in outcome.facts
                    if normalize_text(item.quote) in body_normalized)
    return {
        'event_id': event.event_id,
        'event_type': event_type,
        'evidence_path': str(path),
        'trimmed': trim,
        'body_chars': len(event.body),
        'page_version': event.page_version,
        'stop_reason': outcome.stop_reason,
        'required_raw': required_raw,
        'required_applicable': required,
        'not_applicable': list(outcome.not_applicable),
        'trimmed_questions': [item['question_id'] for item in plan.trimmed],
        'coverage': {'covered': covered, 'required': required,
                     'ratio': round(covered / required, 3) if required else 0.0},
        'coverage_raw_ratio': round(covered / required_raw, 3) if required_raw else 0.0,
        'unknowns': list(outcome.unknowns),
        'facts_total': len(outcome.facts),
        'facts_verified': len(outcome.verified_facts),
        'quotes_in_body': quotes_ok,
        'cost': dict(outcome.cost),
        'question_status': {item.question_id: item.status for item in outcome.questions},
    }


def summarize(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    total = len(rows)
    covered = sum(1 for item in rows if item['coverage']['ratio'] >= 1.0)
    ratios = [item['coverage']['ratio'] for item in rows]
    raw_ratios = [item['coverage_raw_ratio'] for item in rows]
    return {
        'runs': total,
        'full_coverage_runs': covered,
        'full_coverage_ratio': round(covered / total, 3) if total else 0.0,
        'mean_coverage_ratio': round(sum(ratios) / total, 3) if total else 0.0,
        'mean_raw_coverage_ratio': round(sum(raw_ratios) / total, 3) if total else 0.0,
        'trimmed_questions': sum(len(item['trimmed_questions']) for item in rows),
        'runs_with_not_applicable': sum(1 for item in rows if item['not_applicable']),
        'facts_total': sum(item['facts_total'] for item in rows),
        'facts_verified': sum(item['facts_verified'] for item in rows),
        'quotes_in_body': sum(item['quotes_in_body'] for item in rows),
        'units_total': sum(int(item['cost'].get('units') or 0) for item in rows),
        'failures': sorted({item['stop_reason'] for item in rows
                            if item['stop_reason'] != 'questions_covered'}),
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines = ['# 研究循环回放评测（真实正文，离线）', '',
             f"- 生成时间：{report['generated_at']}",
             f"- 回放目录：{', '.join(f'`{item}`' for item in report['replay_dirs'])}",
             f"- 去重后事件：{report['unique_events']} 个；运行数：{report['summary']['runs']}"
             f"（{len(report['event_types'])} 种事件类型 × 事件）",
             '- 数据来源：既有 `evidence.json`（真实页面快照）；**未重新访问站点、未调用模型、未发布**。',
             '', '## 汇总', '',
             f"| 指标 | 值 |", '| --- | --- |',
             f"| 全量覆盖运行 | {report['summary']['full_coverage_runs']} / {report['summary']['runs']} |",
             f"| 平均必答覆盖率（裁剪后） | {report['summary']['mean_coverage_ratio']} |",
             f"| 平均必答覆盖率（原始模板分母） | {report['summary']['mean_raw_coverage_ratio']} |",
             f"| 被裁剪问题数 / 含 N/A 的运行 | {report['summary']['trimmed_questions']}"
             f" / {report['summary']['runs_with_not_applicable']} |",
             f"| 候选事实 / 通过核验 / 引文可回原文 | {report['summary']['facts_total']}"
             f" / {report['summary']['facts_verified']} / {report['summary']['quotes_in_body']} |",
             f"| 成本单位合计 | {report['summary']['units_total']} |",
             f"| 非全量覆盖的停止原因 | {', '.join(report['summary']['failures']) or '无'} |",
             f"| 跳过（正文不足 200 字） | {len(report.get('skipped') or [])} |",
             '', '## 逐事件结果', '',
             '| 事件 | 类型 | 正文 | 未解决 | 事实 | 停止原因 |',
             '| --- | --- | --- | --- | --- | --- |']
    for run in report['runs']:
        lines.append(
            f"| {run['event_id']} | {run['event_type']} | {run['body_chars']} | "
            f"{', '.join(run['unknowns']) or '—'} | {run['facts_verified']} | {run['stop_reason']} |")
    lines += ['', '## 口径', '',
              '- 覆盖是召回级：`covered` 只表示拿到候选证据，不是事实成立；',
              '- 引文核验是确定性检查（逐字、版本、形态），不是语义事实核验；',
              '- 正文来自既有真实取证快照，不能代表重新采集的成功率；',
              '- 本报告没有对照组，不比较策略优劣，也不声明业务可用性。']
    return '\n'.join(lines) + '\n'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='研究循环回放评测（离线、无模型）')
    parser.add_argument('--replay-dir', nargs='+', required=True,
                        help='包含 <event_id>/evidence.json 的一个或多个目录')
    parser.add_argument('--out', required=True, help='报告输出目录')
    parser.add_argument('--event-types', default=','.join(EVENT_TYPES),
                        help='逗号分隔的事件类型模板')
    parser.add_argument('--no-trim', action='store_true',
                        help='关闭内容驱动的问题裁剪（用于对照原始模板分母）')
    parser.add_argument('--no-expand', action='store_true',
                        help='关闭受控召回扩展（用于对照原始关键词召回）')
    args = parser.parse_args(argv)

    replay_dirs = [Path(item) for item in args.replay_dir]
    paths = find_evidence(replay_dirs)
    if not paths:
        print(f'没有找到 evidence.json：{", ".join(map(str, replay_dirs))}', file=sys.stderr)
        return 2
    events, errors, skipped = collect_events(paths)
    if not events:
        print('没有可回放的事件（正文均不足 200 字）', file=sys.stderr)
        return 2
    event_types = [item.strip() for item in args.event_types.split(',') if item.strip()]
    rows: list[dict[str, Any]] = []
    for event, path in events:
        for event_type in event_types:
            try:
                rows.append(run_one(event, path, event_type,
                                    trim=not args.no_trim,
                                    expand=not args.no_expand))
            except ValueError as exc:
                errors.append({'path': str(path), 'event_type': event_type,
                               'error': f'{type(exc).__name__}: {exc}'})

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    report = {
        'schema': SCHEMA,
        'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'replay_dirs': [str(item) for item in replay_dirs],
        'event_types': event_types,
        'trim': not args.no_trim,
        'expand': not args.no_expand,
        'unique_events': len(events),
        'summary': summarize(rows),
        'runs': rows,
        'errors': errors,
        'skipped': skipped,
        'note': '真实正文回放；未重新访问站点、未调用模型、无对照组；'
                '覆盖为召回级，引文核验为确定性代理',
    }
    atomic_write_json(out_dir / 'report.json', report)
    atomic_write_text(out_dir / 'README.md', render_markdown(report))
    print(f"去重事件 {len(events)} 个，运行 {len(rows)} 次；"
          f"错误 {len(errors)}，跳过 {len(skipped)}；报告：{out_dir}")
    print(f"全量覆盖 {report['summary']['full_coverage_runs']}/{report['summary']['runs']}，"
          f"平均覆盖率 {report['summary']['mean_coverage_ratio']}")
    return 0 if not errors else 1


if __name__ == '__main__':
    raise SystemExit(main())
