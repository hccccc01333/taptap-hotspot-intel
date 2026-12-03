"""上下文选择对照：全量正文 vs 预算内检索片段（离线、真实正文）。

回答一个问题：在有限上下文预算下，按问题检索能覆盖多少必答问题、压缩到什么比例。
不调用模型，不重新访问站点。

用法::

    python -X utf8 scripts/research_context_eval.py \
        --replay-dir docs_local/evaluations \
        --out docs_local/evaluations/research-context-20261202 \
        --budget-chars 4000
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
from research.context_engineering import build_context_card  # noqa: E402
from research.loop import ResearchRunner  # noqa: E402
from research.model import ResearchLead  # noqa: E402
from research.planner import infer_event_type, plan_with_template  # noqa: E402
from research.replay import ReplayDriver, ReplayError, load_replay_event  # noqa: E402

TZ = timezone(timedelta(hours=8))
SCHEMA = 'research-context-eval-v0.1'
MIN_BODY_CHARS = 200


def find_evidence(replay_dir: Path) -> list[Path]:
    return sorted(replay_dir.rglob('*/evidence.json'))


def collect_events(paths: Sequence[Path]) -> tuple[list[tuple[Any, Path]], list[dict[str, str]]]:
    best: dict[str, tuple[int, Any, Path]] = {}
    skipped: list[dict[str, str]] = []
    for path in paths:
        try:
            event = load_replay_event(path)
        except ReplayError as exc:
            skipped.append({'path': str(path), 'reason': f'无效证据: {exc}'})
            continue
        if len(event.body) < MIN_BODY_CHARS:
            skipped.append({'path': str(path), 'reason': f'正文不足 {MIN_BODY_CHARS} 字'})
            continue
        current = best.get(event.event_id)
        if current is None or len(event.body) > current[0]:
            best[event.event_id] = (len(event.body), event, path)
    return [(event, path) for _, event, path in best.values()], skipped


def run_one(event: Any, path: Path, *, budget_chars: int) -> dict[str, Any]:
    event_type = infer_event_type(event.title, event.event_id)
    lead = ResearchLead(lead_id=f'lead_{event.event_id}', title=event.title,
                        event_type=event_type, source_urls=(event.url,),
                        observed_at=event.published_at)
    plan = plan_with_template(lead)
    with tempfile.TemporaryDirectory() as tmp:
        store = AcquisitionStore(Path(tmp) / 'store.sqlite3')
        try:
            runner = ResearchRunner(
                driver_factory=lambda source: ReplayDriver(event), store=store,
                budgets=Budget(max_units=24, max_captures=8, max_ocr_calls=8,
                               max_vlm_calls=0, max_steps=30))
            outcome = runner.run(plan, state_path=Path(tmp) / 'state.json')
            card = build_context_card(outcome, store.evidence_by_capture,
                                      budget_chars=budget_chars)
        finally:
            store.close()
    return {
        'event_id': event.event_id,
        'event_type': event_type,
        'source_path': str(path),
        'body_chars': len(event.body),
        'required': len(outcome.plan.required_questions),
        'covered_questions': len(card.covered_questions),
        'uncovered_questions': list(card.uncovered_questions),
        'selected_slices': len(card.selected),
        'selected_chars': card.total_chars,
        'full_chars': card.full_chars,
        'compression_ratio': card.compression_ratio,
        'dropped': len(card.dropped),
        'over_budget': '超预算' in card.note,
        'research_stop_reason': outcome.stop_reason,
    }


def summarize(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    total = len(rows)
    ratios = [row['compression_ratio'] for row in rows]
    covered = [row['covered_questions'] for row in rows]
    required = [row['required'] for row in rows]
    fully = sum(1 for row in rows if row['required'] and
                row['covered_questions'] >= row['required'])
    return {
        'runs': total,
        'fully_covered_runs': fully,
        'mean_compression_ratio': round(sum(ratios) / total, 3) if total else 0.0,
        'mean_question_coverage': round(
            sum(c / r for c, r in zip(covered, required) if r) / total, 3) if total else 0.0,
        'selected_chars_total': sum(row['selected_chars'] for row in rows),
        'full_chars_total': sum(row['full_chars'] for row in rows),
        'dropped_total': sum(row['dropped'] for row in rows),
        'over_budget_runs': sum(1 for row in rows if row['over_budget']),
    }


def render_markdown(report: dict[str, Any]) -> str:
    s = report['summary']
    lines = ['# 上下文选择对照（真实正文，离线）', '',
             f"- 生成时间：{report['generated_at']}",
             f"- 回放目录：`{report['replay_dir']}`",
             f"- 预算（字符）：{report['budget_chars']}",
             f"- 去重事件：{report['unique_events']}；运行：{s['runs']}",
             '- 数据来源：既有 `evidence.json`；**未重新访问站点、未调用模型**。',
             '', '## 汇总', '',
             '| 指标 | 值 |', '| --- | --- |',
             f"| 全量正文字符合计 | {s['full_chars_total']} |",
             f"| 选中片段字符合计 | {s['selected_chars_total']} |",
             f"| 平均压缩率 | {s['mean_compression_ratio']} |",
             f"| 平均问题覆盖率 | {s['mean_question_coverage']} |",
             f"| 必答问题全部有上下文的运行 | {s['fully_covered_runs']} / {s['runs']} |",
             f"| 因预算未选片段 | {s['dropped_total']} |",
             f"| 超预算运行（保底优先） | {s['over_budget_runs']} |",
             '', '## 逐事件', '',
             '| 事件 | 类型 | 正文 | 选中 | 压缩率 | 覆盖 | 未覆盖问题 |',
             '| --- | --- | --- | --- | --- | --- | --- |']
    for row in report['runs']:
        lines.append(f"| {row['event_id']} | {row['event_type']} | {row['body_chars']} | "
                     f"{row['selected_chars']} | {row['compression_ratio']} | "
                     f"{row['covered_questions']}/{row['required']} | "
                     f"{', '.join(row['uncovered_questions']) or '—'} |")
    lines += ['', '## 口径', '',
              '- 片段逐字来自证据，不拼接、不改写；',
              '- 选中不等于相关，未选中也不等于不相关；只表示预算内选择；',
              '- 这是字符预算，不是模型 token 预算，也没有语义重排；',
              '- 没有对照「不选择」的质量差异，不声明上下文工程带来业务提升。']
    return '\n'.join(lines) + '\n'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='上下文选择对照（离线）')
    parser.add_argument('--replay-dir', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--budget-chars', type=int, default=4000)
    args = parser.parse_args(argv)

    replay_dir = Path(args.replay_dir)
    events, skipped = collect_events(find_evidence(replay_dir))
    if not events:
        print('没有可回放的事件', file=sys.stderr)
        return 2
    rows = [run_one(event, path, budget_chars=args.budget_chars)
            for event, path in events]
    summary = summarize(rows)
    report = {
        'schema': SCHEMA,
        'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'replay_dir': str(replay_dir),
        'budget_chars': args.budget_chars,
        'unique_events': len(events),
        'summary': summary,
        'runs': rows,
        'skipped': skipped,
        'note': '上下文选择对照：真实正文回放；未重新访问站点、未调用模型、无对照组；'
                '字符预算不是 token 预算，不声明业务提升',
    }
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out_dir / 'report.json', report)
    atomic_write_text(out_dir / 'README.md', render_markdown(report))
    print(f"运行 {summary['runs']} 次；平均压缩率 {summary['mean_compression_ratio']}，"
          f"平均问题覆盖 {summary['mean_question_coverage']}；报告：{out_dir}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
