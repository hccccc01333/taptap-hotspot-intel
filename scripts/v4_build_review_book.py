"""把 12 份人工抽检单合成一本可顺序阅读的 REVIEW-BOOK.md（只读）。

不代填、不判断；只做排版：索引表 + 每份案例原文 + 统一签名块。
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

from context.file_io import atomic_write_text  # noqa: E402

SCHEMA = 'v4-human-review-book-v0.1'


def build_book(index: dict[str, Any], cases: dict[str, str]) -> str:
    files = index.get('files')
    if not isinstance(files, list) or not files:
        raise ValueError('index.json 没有 files')
    rows: list[dict[str, Any]] = [item for item in files if isinstance(item, dict)]
    if not rows:
        raise ValueError('index.json 没有可读条目')
    lines = ['# G4 人工抽检阅读本（12 条）', '',
             f"- run：`{index.get('run_id')}`",
             f"- 条数：{len(rows)}；空白项：{', '.join(index.get('blank_fields') or [])}",
             '- 用途：顺序阅读每份案例，把结论填进 `review.json`；Agent 不代填、不代签。',
             '- 结论选项：`accept` / `reject` / `needs_changes`；每条理由至少 20 字。',
             '- 填完后运行 `scripts/v4_record_human_review.py --sheet review.json --reviewer <名字> --write`。',
             '', '## 索引', '',
             '| # | 交付 | 类型 | 裁判分 | 裁判结论 | 文件 |',
             '| --- | --- | --- | --- | --- | --- |']
    for item in rows:
        lines.append(f"| {item.get('case_no')} | `{item.get('delivery_id')}` | "
                     f"{item.get('kind')} | {item.get('judge_overall_score')} | "
                     f"{item.get('judge_decision')} | {item.get('file')} |")
    for item in rows:
        name = str(item.get('file') or '')
        text = cases.get(name)
        if text is None:
            lines.extend(['', f'## 案例 {item.get("case_no")}', '',
                          f'（缺少文件 {name}）'])
            continue
        lines.extend(['', '---', '', text.rstrip()])
    lines += ['', '---', '', '## 签名', '',
              '- 评审人：____________________',
              '- 日期：______________________',
              '- 结论：□ 全部接受  □ 部分需修订  □ 不接受',
              '- 签名：______________________', '',
              '> 签名后把 `review.json` 填好并运行登记脚本；未签名时 G4 不通过。']
    return '\n'.join(lines) + '\n'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='合成 G4 人工抽检阅读本')
    parser.add_argument('--dir', default='docs_local/evaluations/'
                                        'v4.24-real-judge-20261204/human-review')
    parser.add_argument('--out', default='')
    args = parser.parse_args(argv)
    directory = Path(args.dir)
    try:
        index = json.loads((directory / 'index.json').read_text(encoding='utf-8'))
        cases = {str(item.get('case_no')) and str(item.get('file')): (
                     directory / str(item.get('file'))).read_text(encoding='utf-8')
                 for item in index.get('files') or []}
        book = build_book(index, cases)
    except (OSError, ValueError) as exc:
        print(f'生成失败：{exc}', file=sys.stderr)
        return 2
    out = Path(args.out) if args.out else directory / 'REVIEW-BOOK.md'
    atomic_write_text(out, book)
    print(json.dumps({'out': str(out), 'cases': len(index.get('files') or [])},
                     ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
