"""人工审批后的长期晋升：默认 dry-run，只有 ``--apply`` 才写库。

三重门禁，缺一不写：

1. 审批文件必须带有效签名（reviewer / signature / signed_at / items）；
2. 只有 ``approval.items`` 里明确 ``approve`` 且理由 ≥8 字的项才进入晋升；
3. 写之前 :func:`migration.promotion.apply_promotions` 重新验签并重新解释审批文件，
   计划被手改也不会绕过人工批准。

用法：

    # 1. 用真实提案生成空白审批模板（未签名 = 一条都不会晋升）
    python -X utf8 scripts/v4_approve.py \
        --template docs_local/evaluations/v4.35-live-strategy/proposals.json \
        --out docs_local/evaluations/v4.38-promotion/approval-blank.json

    # 2. dry-run：只读记忆库，打印并落盘晋升计划（不写长期）
    python -X utf8 scripts/v4_promote.py \
        --approval docs_local/evaluations/v4.38-promotion/approval-blank.json \
        --proposals docs_local/evaluations/v4.35-live-strategy/proposals.json \
        --memory data/v4/memory/v4_memory.sqlite3 --dry-run \
        --out docs_local/evaluations/v4.38-promotion

    # 3. 真人填写 reviewer / signed_at / signature / items 后 apply
    python -X utf8 scripts/v4_promote.py --approval approval-signed.json --apply

本脚本不联网、不改 prompt/权重/生产默认，也不生成或伪造签名。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402
from memory.store import MemoryStore  # noqa: E402
from migration.promotion import (  # noqa: E402
    PromotionError,
    apply_promotions,
    approval_signature_problem,
    plan_promotions,
)

DEFAULT_MEMORY = 'data/v4/memory/v4_memory.sqlite3'
DEFAULT_PROPOSALS = 'docs_local/evaluations/v4.35-live-strategy/proposals.json'
SHORT_KIND = 'active_trend'
RUN_SCHEMA = 'v4-promotion-run-v0.1'


def _resolve(value: str | Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


def _display(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding='utf-8'))


def _proposals(path: Path) -> list[dict[str, Any]]:
    payload = _read_json(path)
    if isinstance(payload, Mapping):
        rows = payload.get('proposals') or []
    elif isinstance(payload, Sequence) and not isinstance(payload, (str, bytes)):
        rows = payload
    else:
        raise PromotionError(f'提案文件格式不对（需要 {{proposals: [...]}} 或数组）：{path}')
    return [dict(row) for row in rows if isinstance(row, Mapping)]


def _short_items_readonly(db_path: Path,
                          kind: str) -> tuple[list[dict[str, Any]], str]:
    """dry-run 只读短期记忆：绝不打开 MemoryStore（那会初始化 schema 并写 meta）。"""
    if not db_path.exists():
        return [], 'missing'
    uri = 'file:' + db_path.resolve().as_posix() + '?mode=ro'
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return [], 'unreadable'
    try:
        now = datetime.now().astimezone().isoformat(timespec='seconds')
        rows = conn.execute(
            'SELECT memory_id, kind, payload FROM short_term_memory'
            ' WHERE kind=? AND expires_at > ? ORDER BY created_at DESC',
            (kind, now)).fetchall()
        source = 'ok'
    except sqlite3.Error:
        rows, source = [], 'unreadable'
    finally:
        conn.close()
    items: list[dict[str, Any]] = []
    for row in rows:
        payload = row['payload']
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {}
        if not isinstance(payload, Mapping):
            payload = {}
        items.append({'memory_id': row['memory_id'], 'kind': row['kind'],
                      'payload': dict(payload)})
    return items, source


def _read_counts_readonly(db_path: Path) -> dict[str, int] | None:
    if not db_path.exists():
        return None
    uri = 'file:' + db_path.resolve().as_posix() + '?mode=ro'
    try:
        conn = sqlite3.connect(uri, uri=True)
    except sqlite3.Error:
        return None
    try:
        return {table: int(conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])
                for table in ('knowledge_item', 'decision_memory', 'short_term_memory')}
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _cell(value: Any) -> str:
    return str(value if value is not None else '—').replace('|', '\\|').replace('\n', ' ')


def _render_markdown(plan: Mapping[str, Any], run: Mapping[str, Any],
                     report: Mapping[str, Any] | None) -> str:
    counts = plan.get('counts') or {}
    title = ('# V4.38 人工晋升执行报告' if run.get('mode') == 'apply'
             else '# V4.38 人工晋升计划（dry-run）')
    lines = [
        title, '',
        f"- 模式：`{run.get('mode')}`",
        f"- 审批文件：`{run.get('approval') or '（未提供）'}`",
        f"- 签名：{'有效' if plan.get('signed') else '无效/未签名'}"
        + (f"（{_cell(plan.get('signature_problem'))}）" if plan.get('signature_problem') else ''),
        f"- reviewer：{_cell(plan.get('reviewer') or '—')}",
        (f"- 候选：{counts.get('candidates', 0)}；批准：{counts.get('approved', 0)}；"
         f"待定：{counts.get('pending', 0)}；内容层拒绝：{counts.get('refused', 0)}；"
         f"审批记录拒绝：{counts.get('refusal_records', 0)}"),
        '',
        ('> 只有 `approval.items` 中 `approve`（签名有效、理由 ≥8 字）的项才写长期；'
         'dry-run 不打开写连接、不写库。'),
        '',
    ]
    promotions = plan.get('promotions') or []
    strategy = [entry for entry in promotions if entry.get('kind') == 'strategy']
    events = [entry for entry in promotions if entry.get('kind') == 'event']
    if strategy:
        lines += ['## 策略提案', '', '| item_id | 目标 | 状态 | 原因 |',
                  '| --- | --- | --- | --- |']
        for entry in strategy:
            lines.append(f"| {_cell(entry.get('item_id'))} | {_cell(entry.get('target'))} | "
                         f"{_cell(entry.get('status'))} | {_cell(entry.get('reason'))} |")
        lines.append('')
    if events:
        lines += ['## 事件短期记忆', '',
                  f'共 {len(events)} 条；下表仅列前 10 条，完整清单见 `promotion-plan.json`。', '',
                  '| item_id | 标题 | 状态 | 原因 |', '| --- | --- | --- | --- |']
        for entry in events[:10]:
            lines.append(f"| {_cell(entry.get('item_id'))} | {_cell(entry.get('title'))} | "
                         f"{_cell(entry.get('status'))} | {_cell(entry.get('reason'))} |")
        lines.append('')
    refusals = plan.get('refusals') or []
    if refusals:
        lines += ['## 被拒绝的审批记录', '', '| 范围 | item_id | 原因 |',
                  '| --- | --- | --- |']
        for refusal in refusals:
            lines.append(f"| {_cell(refusal.get('scope'))} | "
                         f"{_cell(refusal.get('item_id'))} | {_cell(refusal.get('reason'))} |")
        lines.append('')
    if report:
        report_counts = report.get('counts') or {}
        lines += ['## 写入结果', '',
                  f"- 策略决策写入：{report_counts.get('strategy_decisions_written', 0)}",
                  f"- 长期知识写入：{report_counts.get('knowledge_written', 0)}",
                  f"- 幂等跳过：{report_counts.get('skipped_idempotent', 0)}",
                  f"- PII 拒绝：{report_counts.get('pii_rejected', 0)}",
                  f"- 长期库计数：`{json.dumps(report.get('long_term') or {}, ensure_ascii=False)}`",
                  '']
    elif run.get('long_term_untouched') is not None:
        lines += ['## 只读校验', '',
                  f"- dry-run 前后长期计数一致：{run.get('long_term_untouched')}",
                  f"- 计数：`{json.dumps(run.get('long_term_counts_after'), ensure_ascii=False)}`",
                  '']
    return '\n'.join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='人工审批后的长期晋升（默认 dry-run）')
    parser.add_argument('--approval', help='审批文件；缺省 = 未签名，全部 pending')
    parser.add_argument('--proposals', default=DEFAULT_PROPOSALS,
                        help='策略提案 JSON（默认 v4.35 的 4 条真实提案）')
    parser.add_argument('--memory', default=DEFAULT_MEMORY)
    parser.add_argument('--short-kind', default=SHORT_KIND)
    parser.add_argument('--out', help='可选输出目录；计划与报告落盘')
    parser.add_argument('--apply', action='store_true', help='写库；默认只 dry-run')
    parser.add_argument('--dry-run', action='store_true', help='显式 dry-run（默认行为）')
    args = parser.parse_args(argv)
    if args.apply and args.dry_run:
        parser.error('--apply 与 --dry-run 只能二选一')
    mode = 'apply' if args.apply else 'dry-run'

    try:
        approval_path = _resolve(args.approval) if args.approval else None
        proposals_path = _resolve(args.proposals)
        memory_path = _resolve(args.memory)
        approval = _read_json(approval_path) if approval_path else None
        proposals = _proposals(proposals_path)

        report: dict[str, Any] | None = None
        out: Path | None = None
        counts_before: dict[str, int] | None = None
        counts_after: dict[str, int] | None = None

        if mode == 'apply':
            problem = approval_signature_problem(approval)
            if problem:
                raise PromotionError(f'拒绝写入长期：{problem}')
            if not memory_path.exists():
                raise PromotionError(f'记忆库不存在：{_display(memory_path)}')
            memory = MemoryStore(str(memory_path))
            try:
                short_items = [{'memory_id': row['memory_id'], 'kind': row['kind'],
                                'payload': row['payload']}
                               for row in memory.short_term(args.short_kind, limit=5000)]
                short_source = 'memory_store'
                plan = plan_promotions(short_items, proposals, approval)
                report = apply_promotions(memory, plan, approval)
            finally:
                memory.db.close()
        else:
            short_items, short_source = _short_items_readonly(memory_path, args.short_kind)
            counts_before = _read_counts_readonly(memory_path)
            plan = plan_promotions(short_items, proposals, approval)
            counts_after = _read_counts_readonly(memory_path)

        run: dict[str, Any] = {
            'schema': RUN_SCHEMA,
            'mode': mode,
            'generated_at': datetime.now().astimezone().isoformat(timespec='seconds'),
            'approval': _display(approval_path),
            'proposals': _display(proposals_path),
            'memory': _display(memory_path),
            'short_kind': args.short_kind,
            'short_items': {'count': len(short_items), 'source': short_source},
            'signed': plan['signed'],
            'signature_problem': plan['signature_problem'],
            'counts': plan['counts'],
        }
        if report is not None:
            run['apply_counts'] = report['counts']
            run['long_term_counts_after'] = report['long_term']
        else:
            run['long_term_counts_before'] = counts_before
            run['long_term_counts_after'] = counts_after
            run['long_term_untouched'] = counts_before == counts_after

        if args.out:
            out = _resolve(args.out)
            out.mkdir(parents=True, exist_ok=True)
            atomic_write_json(out / 'promotion-plan.json', plan.as_dict())
            atomic_write_json(out / 'run.json', run)
            atomic_write_text(out / 'report.md', _render_markdown(plan, run, report) + '\n')
            if report is not None:
                atomic_write_json(out / 'apply-report.json', report.as_dict())

        summary: dict[str, Any] = {
            'schema': RUN_SCHEMA,
            'mode': mode,
            'signed': plan['signed'],
            'signature_problem': plan['signature_problem'],
            'reviewer': plan['reviewer'],
            'counts': plan['counts'],
            'out': _display(out),
        }
        if report is not None:
            summary['apply'] = report['counts']
            summary['long_term'] = report['long_term']
        else:
            # dry-run 把计划本身打出来（不含大段 payload；完整计划落盘到 --out）。
            summary['promotions'] = [
                {'item_id': entry.get('item_id'), 'kind': entry.get('kind'),
                 'status': entry.get('status'), 'reason': entry.get('reason')}
                for entry in plan['promotions']
            ]
            summary['refusals'] = plan['refusals']
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except (OSError, ValueError) as exc:
        print(f'晋升失败：{exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
