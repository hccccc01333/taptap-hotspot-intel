"""从评测记录生成 Adaptive Learning 提案（P2-1，离线、只读、不自动改）。

用法::

    python -X utf8 scripts/adaptive_learning_report.py \
        --runs docs_local/evaluations/v4.10-abcd20-20261204/runs.json \
        --out docs_local/evaluations/v4.12-adaptive-20261204

输出 `proposals.json`（每条提案都带 guardrails）与 `report.md`。
本脚本不联网、不调模型、不修改任何 prompt / 知识库 / 生产配置。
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
from research.adaptive_learning import (  # noqa: E402
    SCHEMA,
    AdaptiveError,
    render_report,
    run,
)

TZ = timezone(timedelta(hours=8))
DEFAULT_RUNS = 'docs_local/evaluations/v4.10-abcd20-20261204/runs.json'
DEFAULT_UNITS = 'business_knowledge/seeds/taptap-v4.05.1.jsonl'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Adaptive Learning 提案（离线）')
    parser.add_argument('--runs', default=DEFAULT_RUNS)
    parser.add_argument('--units', default=DEFAULT_UNITS)
    parser.add_argument('--out', default='docs_local/evaluations/v4.12-adaptive-'
                                        + datetime.now(TZ).strftime('%Y%m%d'))
    parser.add_argument('--max-proposals', type=int, default=6)
    args = parser.parse_args(argv)

    try:
        proposals, failures = run(args.runs, args.units,
                                  max_proposals=args.max_proposals)
    except (OSError, ValueError, AdaptiveError) as exc:
        print(f'生成失败：{exc}', file=sys.stderr)
        return 2
    payload: dict[str, Any] = {
        'schema': SCHEMA,
        'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'runs': args.runs,
        'units': args.units,
        'failures': failures,
        'proposals': [proposal.as_dict() for proposal in proposals],
        'guardrails': {
            'auto_apply': False,
            'requires_human_approval': True,
            'requires_frozen_comparison': True,
            'note': '本文件只是提案；没有修改任何 prompt、知识库或生产配置。',
        },
    }
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out / 'proposals.json', payload)
    atomic_write_text(out / 'report.md',
                      render_report(proposals, runs_path=args.runs,
                                    failures=failures))
    print(json.dumps({'proposals': len(proposals),
                      'failures': failures['counts'],
                      'out': str(out)}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
