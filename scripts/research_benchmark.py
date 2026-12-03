"""V4.07 评测基准：冻结样本清单、校验版本、可复现运行。

用法::

    # 1) 冻结：扫描取证目录，记录 page_version 与正文哈希
    python -X utf8 scripts/research_benchmark.py --freeze \
        --evidence-dir docs_local/evaluations \
        --out docs_local/evaluations/research-benchmark/manifest.json

    # 2) 运行：按清单跑全部样本 × 事件类型
    python -X utf8 scripts/research_benchmark.py --run \
        --manifest docs_local/evaluations/research-benchmark/manifest.json \
        --out docs_local/evaluations/research-benchmark/run-20261202

冻结清单是本地产物（引用 docs_local 路径，不随公开仓库发布）。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402
from research.benchmark import (  # noqa: E402
    BenchmarkError,
    build_manifest,
    load_manifest,
    run_manifest,
    write_manifest,
)

DEFAULT_EVENT_TYPES = 'event,patch,collab,controversy'


def render_markdown(report: dict[str, Any]) -> str:
    s = report['summary']
    lines = ['# 研究循环基准运行（冻结清单，离线）', '',
             f"- 生成时间：{report['generated_at']}",
             f"- 清单摘要：`{report['manifest_digest']}`",
             f"- 清单创建时间：{report['manifest_created_at']}",
             f"- 取证目录：`{report['source_dir']}`",
             f"- 样本数：{report['cases']}；事件类型：{', '.join(report['event_types'])}",
             f"- 裁剪 / 召回扩展：{'开' if report['trim'] else '关'} / "
             f"{'开' if report['expand'] else '关'}",
             '- 数据来源：既有取证快照；**未重新访问站点、未调用模型、未发布**。',
             '', '## 汇总', '',
             '| 指标 | 值 |', '| --- | --- |',
             f"| 运行数 | {s['runs']} |",
             f"| 失败 | {s['failures']} |",
             f"| 平均覆盖率 | {s['mean_coverage_ratio']} |",
             f"| 全量覆盖运行 | {s['full_coverage_runs']} / {s['runs']} |",
             f"| 事实 / 通过核验 / 引文可回原文 | {s['facts_total']} / "
             f"{s['facts_verified']} / {s['quotes_in_body']} |",
             f"| 成本单位合计 | {s['units_total']} |",
             '', '## 逐样本', '',
             '| 事件 | 类型 | 覆盖 | 事实 |', '| --- | --- | --- | --- |']
    for row in report['runs']:
        lines.append(f"| {row['case_id']} | {row['event_type']} | "
                     f"{row['covered']}/{row['required']} | {row['facts_verified']} |")
    if report['failures']:
        lines += ['', '## 失败', '']
        for item in report['failures']:
            lines.append(f"- {item['case_id']} [{item['event_type']}]: {item['error']}")
    lines += ['', '## 复现', '',
              '清单 + 参数固定后，同一命令应得到同一 `manifest_digest` 与同一汇总；',
              '样本文件变化会被 `verify_case` 拒绝，不会静默重算。', '',
              '## 口径', '',
              '- 覆盖是召回级，引文核验是确定性代理；不声明事实正确率或业务效果；',
              '- 没有对照其它系统，不写「优于」；生产默认仍是 V3。']
    return '\n'.join(lines) + '\n'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='评测基准：冻结与运行（离线）')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--freeze', action='store_true', help='冻结基准清单')
    mode.add_argument('--run', action='store_true', help='按清单运行')
    parser.add_argument('--evidence-dir', help='冻结时的取证目录')
    parser.add_argument('--manifest', help='基准清单路径')
    parser.add_argument('--out', required=True, help='输出文件或目录')
    parser.add_argument('--event-types', default=DEFAULT_EVENT_TYPES)
    parser.add_argument('--no-trim', action='store_true')
    parser.add_argument('--no-expand', action='store_true')
    args = parser.parse_args(argv)
    types = tuple(item.strip() for item in args.event_types.split(',') if item.strip())

    if args.freeze:
        if not args.evidence_dir:
            print('--freeze 需要 --evidence-dir', file=sys.stderr)
            return 2
        try:
            manifest = build_manifest(args.evidence_dir, event_types=types)
        except BenchmarkError as exc:
            print(f'冻结失败: {exc}', file=sys.stderr)
            return 2
        path = write_manifest(manifest, args.out)
        print(f"冻结 {len(manifest.cases)} 个样本（跳过 {len(manifest.skipped)}）；"
              f"digest {manifest.digest[:16]}…；清单：{path}")
        return 0

    if not args.manifest:
        print('--run 需要 --manifest', file=sys.stderr)
        return 2
    try:
        manifest = load_manifest(args.manifest)
    except BenchmarkError as exc:
        print(f'清单无效: {exc}', file=sys.stderr)
        return 2
    report = run_manifest(manifest, trim=not args.no_trim,
                          expand=not args.no_expand, event_types=types)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out_dir / 'report.json', report)
    atomic_write_text(out_dir / 'README.md', render_markdown(report))
    s = report['summary']
    print(f"运行 {s['runs']} 次，失败 {s['failures']}；平均覆盖率 "
          f"{s['mean_coverage_ratio']}，全量覆盖 {s['full_coverage_runs']}/{s['runs']}；"
          f"报告：{out_dir}")
    return 0 if not s['failures'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
