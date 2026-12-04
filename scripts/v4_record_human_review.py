"""生成/登记 G4 人工评审表（不自动评审）。

用法::

    python -X utf8 scripts/v4_record_human_review.py --template \
        docs_local/evaluations/v4.24-real-judge-20261204/human-review/index.json \
        --out docs_local/.../review.json

    # 真人填写 review.json 的 reviewer/signed_at/cases 后：
    python -X utf8 scripts/v4_record_human_review.py --sheet review.json \
        --reviewer "张三" --write
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402
from release.human_review import (  # noqa: E402
    ReviewError,
    apply_evidence,
    build_template,
    render_report,
    validate_sheet,
)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='G4 人工评审表模板/登记')
    parser.add_argument('--template', help='human-review/index.json')
    parser.add_argument('--out', help='输出评审模板 JSON')
    parser.add_argument('--reviewer', default='')
    parser.add_argument('--sheet', help='真人填写后的评审 JSON')
    parser.add_argument('--evidence', default='release/evidence.json')
    parser.add_argument('--write', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.template:
            if not args.out:
                parser.error('--template 需要 --out')
            template = build_template(args.template, reviewer=args.reviewer)
            atomic_write_json(Path(args.out), template)
            print(json.dumps({'template': args.out, 'cases': len(template['cases'])},
                             ensure_ascii=False))
            return 0
        if not args.sheet:
            parser.error('需要 --template 或 --sheet')
        sheet = json.loads(Path(args.sheet).read_text(encoding='utf-8'))
        rows = validate_sheet(sheet)
        if not args.reviewer:
            parser.error('--sheet 需要 --reviewer')
        evidence_path = Path(args.evidence)
        evidence = json.loads(evidence_path.read_text(encoding='utf-8-sig'))
        updated = apply_evidence(evidence, sheet, reviewer=args.reviewer)
        report = render_report(rows, reviewer=args.reviewer)
        if args.write:
            atomic_write_json(evidence_path, updated)
            Path(args.sheet).with_suffix('.report.md').write_text(report + '\n',
                                                                 encoding='utf-8')
            print(json.dumps({'registered': len(rows), 'reviewer': args.reviewer,
                              'evidence': str(evidence_path)}, ensure_ascii=False))
        else:
            print(report)
            print('\n(dry-run；加 --write 才会登记到证据文件)')
        return 0
    except (OSError, ValueError, ReviewError) as exc:
        print(f'评审表无效：{exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
