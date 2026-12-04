"""上下文事实保留率实测：事件包 × 预算 × 基线 A / 改进 B（离线）。

回答一个问题：给定字符预算，事件包里的已验证事实留下了几条、丢了哪些。

- 数据来源只有既有事件包的 ``final.json`` / ``evidence.json``；
- 不联网、不调用模型、不改任何既有文件；
- 输出 ``recall.json`` + ``report.md``（结构见 :mod:`research.context_recall`）。

用法::

    # 显式给包目录
    python -X utf8 scripts/context_recall_eval.py \
        --packs data/v4/.../pack/ds_live_official_20261203 \
                data/v4/.../pack/ds_live_20261203 \
        --budgets 1000,2000,4000 \
        --out docs_local/evaluations/v4.09-context-recall-20261204

    # 按 glob 找包（只认含 final.json 的目录）
    python -X utf8 scripts/context_recall_eval.py \
        --glob "data/v4/research-pipeline/20261202/pack/*" \
        --budgets 200,400,800 --limit 6 \
        --out docs_local/evaluations/v4.09-context-recall-20261204/stress
"""
from __future__ import annotations

import argparse
import glob
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from research.context_recall import (  # noqa: E402
    DEFAULT_BUDGETS,
    FINAL_FILE,
    evaluate_packs,
    parse_budgets,
    write_evaluation,
)

TZ = timezone(timedelta(hours=8))


def _is_pack(path: Path) -> bool:
    return path.is_dir() and (path / FINAL_FILE).is_file()


def collect_packs(patterns: Sequence[str], explicit: Sequence[str]) -> list[Path]:
    """``--packs`` 与 ``--glob`` 的并集；只保留含 ``final.json`` 的目录。"""
    found: list[Path] = []
    seen: set[Path] = set()

    def add(candidate: Path) -> None:
        resolved = candidate.resolve()
        if resolved in seen or not _is_pack(candidate):
            return
        seen.add(resolved)
        found.append(candidate)

    for raw in explicit:
        add(Path(raw))
    for pattern in patterns:
        for match in sorted(glob.glob(pattern, recursive=True)):
            path = Path(match)
            if _is_pack(path):
                add(path)
            elif path.is_file() and path.name == FINAL_FILE:
                add(path.parent)
    return found


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='上下文事实保留率实测（离线）')
    parser.add_argument('--packs', nargs='+', default=[], metavar='DIR',
                        help='事件包目录（含 final.json）')
    parser.add_argument('--glob', nargs='+', default=[], dest='patterns',
                        metavar='PATTERN', help='按 glob 匹配事件包目录，如 "data/v4/**/pack/*"')
    parser.add_argument('--budgets', default=','.join(str(item) for item in DEFAULT_BUDGETS),
                        help='字符预算，逗号分隔（默认 1000,2000,4000）')
    parser.add_argument('--limit', type=int, default=0,
                        help='最多评测多少个包（0 = 不限，按路径排序后截断）')
    parser.add_argument('--out', required=True, help='输出目录')
    args = parser.parse_args(argv)

    try:
        budgets = parse_budgets(args.budgets)
    except ValueError as exc:
        print(f'预算参数无效: {exc}', file=sys.stderr)
        return 2

    packs = collect_packs(args.patterns, args.packs)
    if not packs:
        print('没有找到含 final.json 的事件包', file=sys.stderr)
        return 2
    packs = sorted(packs, key=lambda item: str(item))
    if args.limit and args.limit > 0 and len(packs) > args.limit:
        print(f'按 --limit {args.limit} 截断：{len(packs)} → {args.limit} 个包',
              file=sys.stderr)
        packs = packs[:args.limit]

    result = evaluate_packs(packs, budgets=budgets)
    command = 'python -X utf8 scripts/context_recall_eval.py ' + ' '.join(
        argv if argv is not None else sys.argv[1:])
    run = {
        'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'command': command,
        'pack_dirs': [str(path) for path in packs],
        'budgets': list(budgets),
        'network_calls': 0,
        'model_calls': 0,
    }
    json_path, markdown_path = write_evaluation(result, args.out, run=run)

    summary = result['summary']
    print(f"事件包 {summary['packs_total']} 个（跳过 {len(result['skipped'])}），"
          f"事实合计 {summary['facts_total']}（实质 {summary['substantive_total']} / "
          f"模板噪声 {summary['low_value_total']}），"
          f"单包上限 {summary['max_pack_facts_chars']} 字符")
    for block in summary['by_budget']:
        print(f"  预算 {block['budget_chars']:>5}："
              f"A {block['A']['retained_facts']} 条 / 实质 "
              f"{block['A']['substantive_retained']}"
              f"（{block['A']['substantive_macro_retention']:.3f}）；"
              f"B {block['B']['retained_facts']} 条 / 实质 "
              f"{block['B']['substantive_retained']}"
              f"（{block['B']['substantive_macro_retention']:.3f}）；"
              f"Δ条数 {block['delta_retained']:+d}，"
              f"Δ实质 {block['delta_substantive_macro_retention']:+.3f}")
    print(f'报告：{markdown_path}')
    print(f'数据：{json_path}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
