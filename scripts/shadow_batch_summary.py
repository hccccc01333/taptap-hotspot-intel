"""汇总多对 V3/V4 影子对照（离线）。

用法::

    python -X utf8 scripts/shadow_batch_summary.py \
        --root docs_local/evaluations/v4.13-shadow6-20261204 \
        --out docs_local/evaluations/v4.13-shadow6-20261204

只读取每个子目录里的 `compare.json`；`mode!=real` 或事件不匹配的记录会被跳过并列出，
不进入统计。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402
from research.shadow_batch import (  # noqa: E402
    SCHEMA,
    ShadowBatchError,
    parse_compare,
    render_report,
    summarize,
)

TZ = timezone(timedelta(hours=8))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='多对 V3/V4 影子对照汇总')
    parser.add_argument('--root', required=True, help='包含 */compare.json 的目录')
    parser.add_argument('--out', default='', help='输出目录（默认同 root）')
    args = parser.parse_args(argv)

    root = Path(args.root)
    if not root.is_dir():
        print(f'目录不存在：{root}', file=sys.stderr)
        return 2
    rows: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for path in sorted(root.glob('*/compare.json')):
        try:
            compare = json.loads(path.read_text(encoding='utf-8'))
            rows.append(parse_compare(compare, label=path.parent.name))
        except (OSError, ValueError, ShadowBatchError) as exc:
            skipped.append({'path': str(path), 'reason': str(exc)})
    summary = summarize(rows)
    out = Path(args.out) if args.out else root
    out.mkdir(parents=True, exist_ok=True)
    payload = {'schema': SCHEMA,
               'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
               'root': str(root), 'summary': summary, 'rows': rows,
               'skipped': skipped,
               'note': '只做字段级描述统计；不是质量结论，也不是规模化影子运行。'}
    atomic_write_json(out / 'summary.json', payload)
    atomic_write_text(out / 'report.md', render_report(rows, summary))
    print(json.dumps({'pairs': summary['total'], 'skipped': len(skipped),
                      'avg_facts_v3': summary['avg_facts_v3'],
                      'avg_facts_v4': summary['avg_facts_v4'],
                      'out': str(out)}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
