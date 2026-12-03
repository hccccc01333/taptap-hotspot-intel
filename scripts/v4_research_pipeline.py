"""自动研究 → 自动交付 的离线流水线（V4.01×V4.02×V4.06 串联）。

这是对用户指出的核心缺口的直接回应：每日交付此前只从**已有研究包**组装，
没有自动研究。本流水线把「真实取证快照 → 研究循环 → 事件包 → 三类交付」
串起来，用回放驱动离线运行（不重新访问站点、不调用模型）。

用法::

    python -X utf8 scripts/v4_research_pipeline.py \
        --evidence-dir docs_local/evaluations \
        --out data/v4/research-pipeline/20261202 \
        --delivery-dir data/v4/research-deliveries \
        --limit 5

幂等：`state.json` 记录已处理事件的 `page_version`；同一版本重复运行直接跳过。
失败隔离：单事件异常写入账本并继续，不中断整批。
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
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from acquisition.model import Budget  # noqa: E402
from acquisition.store import AcquisitionStore  # noqa: E402
from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402
from research.loop import ResearchRunner  # noqa: E402
from research.model import ResearchLead  # noqa: E402
from research.pack import (  # noqa: E402
    MIN_INGEST_BODY_CHARS,
    PackError,
    build_event_pack,
    select_primary_evidence,
    write_event_pack,
)
from research.planner import infer_event_type, plan_with_template  # noqa: E402
from research.replay import ReplayDriver, ReplayError, load_replay_event  # noqa: E402

TZ = timezone(timedelta(hours=8))
SCHEMA = 'v4-research-pipeline-v0.1'
STATE_SCHEMA = 'v4-research-pipeline-state-v0.1'


def find_evidence(evidence_dir: Path) -> list[Path]:
    return sorted(evidence_dir.rglob('*/evidence.json'))


def collect_events(paths: Sequence[Path]) -> tuple[list[tuple[Any, Path]], list[dict[str, str]]]:
    """按 event_id 去重：同一事件多份快照取正文最长的一份。"""
    best: dict[str, tuple[int, Any, Path]] = {}
    skipped: list[dict[str, str]] = []
    for path in paths:
        try:
            event = load_replay_event(path)
        except ReplayError as exc:
            skipped.append({'path': str(path), 'reason': f'无效证据: {exc}'})
            continue
        if len(event.body) < MIN_INGEST_BODY_CHARS:
            skipped.append({'path': str(path),
                            'reason': f'正文不足 {MIN_INGEST_BODY_CHARS} 字'})
            continue
        current = best.get(event.event_id)
        if current is None or len(event.body) > current[0]:
            best[event.event_id] = (len(event.body), event, path)
    return [(event, path) for _, event, path in best.values()], skipped


def load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {'schema': STATE_SCHEMA, 'runs': {}}
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {'schema': STATE_SCHEMA, 'runs': {}}
    if not isinstance(payload, dict):
        return {'schema': STATE_SCHEMA, 'runs': {}}
    payload.setdefault('runs', {})
    return payload


def run_one(event: Any, source_path: Path, *, pack_root: Path,
            budgets: Budget) -> dict[str, Any]:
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
                budgets=budgets)
            outcome = runner.run(plan, state_path=Path(tmp) / 'state.json')
            primary = select_primary_evidence(outcome, store.evidence_by_capture)
            if primary is None:
                raise PackError('没有可用的主来源证据')
            captures = [{'capture_id': primary.capture_id,
                         'page_version': primary.page_version,
                         'region': primary.region, 'extraction': primary.extraction,
                         'source_url': primary.source_url, 'verified': False,
                         'bbox': list(primary.bbox) if primary.bbox else None}]
            pack = build_event_pack(
                outcome, event_id=event.event_id, body=primary.text,
                page_version=primary.page_version, captures=captures,
                title=event.title, url=primary.source_url,
                published_at=event.published_at,
                fetched_at=event.fetched_at or primary.at,
                source='V4 research pipeline 回放既有真实取证产物')
            folder = write_event_pack(pack, pack_root)
        finally:
            store.close()
    return {
        'event_id': event.event_id,
        'event_type': event_type,
        'source_path': str(source_path),
        'page_version': event.page_version,
        'body_chars': len(primary.text),
        'stop_reason': outcome.stop_reason,
        'coverage': outcome.coverage(),
        'unknowns': list(outcome.unknowns),
        'not_applicable': list(outcome.not_applicable),
        'facts_verified': len(outcome.verified_facts),
        'facts_delivered': len(pack['final']['parsed']['facts']),
        'cross_source_facts': len(pack['final']['parsed'].get('cross_source_facts') or []),
        'cost': dict(outcome.cost),
        'pack_dir': str(folder),
    }


def render_markdown(report: dict[str, Any]) -> str:
    summary = report['summary']
    lines = ['# 自动研究 → 自动交付 流水线（离线回放）', '',
             f"- 生成时间：{report['generated_at']}",
             f"- 取证目录：`{report['evidence_dir']}`",
             f"- 运行事件：{summary['processed']} / 发现 {summary['discovered']}",
             f"- 跳过（已处理同版本 / 正文不足）：{summary['skipped_done']} / {summary['skipped_short']}",
             f"- 失败：{summary['failed']}",
             '- 数据来源：既有真实取证快照；**未重新访问站点、未调用模型、未发布**。',
             '', '## 汇总', '',
             '| 指标 | 值 |', '| --- | --- |',
             f"| 事件包写出 | {summary['packs_written']} |",
             f"| 通过确定性核验的事实 | {summary['facts_verified']} |",
             f"| 进入交付的事实 | {summary['facts_delivered']} |",
             f"| 未解决问题（unknowns）合计 | {summary['unknowns_total']} |",
             f"| 不适用问题（N/A）合计 | {summary['not_applicable_total']} |",
             f"| 成本单位合计 | {summary['units_total']} |",
             '', '## 逐事件', '',
             '| 事件 | 类型 | 覆盖 | 事实 | 停止原因 |', '| --- | --- | --- | --- | --- |']
    for row in report['runs']:
        lines.append(f"| {row['event_id']} | {row['event_type']} | "
                     f"{row['coverage'][0]}/{row['coverage'][1]} | "
                     f"{row['facts_delivered']} | {row['stop_reason']} |")
    if report['failures']:
        lines += ['', '## 失败', '']
        for row in report['failures']:
            lines.append(f"- {row['event_id']}: {row['error']}")
    lines += ['', '## 口径', '',
              '- 覆盖是召回级，事实核验是确定性代理，均不代表运营可用；',
              '- 交付状态由自动检查决定（needs_review / draft），不是审核结论；',
              '- 本流水线没有对照组，不声明「优于 V3」或任何增长效果；',
              '- 生产默认仍是 V3。']
    return '\n'.join(lines) + '\n'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='自动研究 → 自动交付（离线回放）')
    parser.add_argument('--evidence-dir', required=True, help='取证快照根目录')
    parser.add_argument('--out', required=True, help='流水线输出目录（研究包 + 报告）')
    parser.add_argument('--delivery-dir', default='', help='交付包输出目录（可选）')
    parser.add_argument('--limit', type=int, default=0, help='最多处理多少个事件（0=全部）')
    parser.add_argument('--budget-units', type=int, default=24)
    parser.add_argument('--max-steps', type=int, default=30)
    args = parser.parse_args(argv)

    evidence_dir = Path(args.evidence_dir)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    pack_root = out_dir / 'pack'
    pack_root.mkdir(parents=True, exist_ok=True)
    state_path = out_dir / 'state.json'
    state = load_state(state_path)

    paths = find_evidence(evidence_dir)
    events, skipped = collect_events(paths)
    if args.limit and args.limit > 0:
        events = events[:args.limit]

    budgets = Budget(max_units=args.budget_units, max_captures=8,
                     max_ocr_calls=8, max_vlm_calls=0, max_steps=args.max_steps)
    runs: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    skipped_done = 0
    for event, path in events:
        previous = state['runs'].get(event.event_id) or {}
        pack_dir = pack_root / event.event_id
        if (previous.get('page_version') == event.page_version
                and (pack_dir / 'evidence.json').is_file()):
            skipped_done += 1
            runs.append({**previous, 'skipped': True})
            continue
        try:
            row = run_one(event, path, pack_root=pack_root, budgets=budgets)
        except (PackError, ValueError, OSError) as exc:
            message = f'{type(exc).__name__}: {exc}'
            failures.append({'event_id': event.event_id, 'error': message})
            state['runs'][event.event_id] = {
                'event_id': event.event_id, 'page_version': event.page_version,
                'status': 'failed', 'error': message,
                'at': datetime.now(TZ).isoformat(timespec='seconds')}
            continue
        row['status'] = 'written'
        row['at'] = datetime.now(TZ).isoformat(timespec='seconds')
        state['runs'][event.event_id] = row
        runs.append(row)

    state['updated_at'] = datetime.now(TZ).isoformat(timespec='seconds')
    atomic_write_json(state_path, state)

    delivery_result: dict[str, Any] = {}
    if args.delivery_dir:
        if (pack_root / 'summary.json').is_file():
            import v4_delivery_pack  # noqa: PLC0415 - 复用现有交付组装

            delivery_result = v4_delivery_pack.build_pack(pack_root, args.delivery_dir)
        else:
            # 全部事件失败时没有 summary.json；交付层无法组装，如实记录而不是崩溃。
            delivery_result = {'skipped': '没有成功写出的事件包（缺少 summary.json）'}

    processed = [row for row in runs if not row.get('skipped')]
    written = [row for row in state['runs'].values() if row.get('status') == 'written']
    summary = {
        'discovered': len(paths),
        'unique_events': len(events),
        'processed': len(processed),
        'skipped_done': skipped_done,
        'skipped_short': len(skipped),
        'failed': len(failures),
        'packs_written': sum(1 for row in processed if row.get('status') == 'written'),
        'facts_verified': sum(int(row.get('facts_verified') or 0) for row in processed),
        'facts_delivered': sum(int(row.get('facts_delivered') or 0) for row in processed),
        'unknowns_total': sum(len(row.get('unknowns') or []) for row in processed),
        'not_applicable_total': sum(len(row.get('not_applicable') or []) for row in processed),
        'units_total': sum(int((row.get('cost') or {}).get('units') or 0)
                           for row in processed),
        # 幂等重跑时本次 processed 为 0；累计值来自账本，便于看总量。
        'cumulative': {
            'events': len(written),
            'facts_verified': sum(int(row.get('facts_verified') or 0) for row in written),
            'facts_delivered': sum(int(row.get('facts_delivered') or 0) for row in written),
            'unknowns_total': sum(len(row.get('unknowns') or []) for row in written),
            'not_applicable_total': sum(len(row.get('not_applicable') or []) for row in written),
        },
    }
    report = {
        'schema': SCHEMA,
        'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'evidence_dir': str(evidence_dir),
        'out': str(out_dir),
        'delivery_dir': args.delivery_dir,
        'summary': summary,
        'runs': runs,
        'failures': failures,
        'skipped': skipped,
        'delivery_events': len(delivery_result.get('events') or []),
        'note': '离线回放：真实取证快照 → 研究循环 → 事件包 → 三类交付；'
                '未重新访问站点、未调用模型、未发布，生产默认仍是 V3',
    }
    atomic_write_json(out_dir / 'pipeline-report.json', report)
    atomic_write_text(out_dir / 'README.md', render_markdown(report))
    print(f"处理 {summary['processed']} 个事件（跳过已处理 {skipped_done}、"
          f"正文不足 {len(skipped)}、失败 {len(failures)}）；"
          f"事实 {summary['facts_delivered']}/{summary['facts_verified']} 进入交付")
    print(f"报告：{out_dir / 'pipeline-report.json'}")
    return 0 if not failures else 1


if __name__ == '__main__':
    raise SystemExit(main())
