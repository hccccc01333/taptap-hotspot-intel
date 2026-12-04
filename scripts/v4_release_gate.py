"""V4 发布门禁检查（只读证据，不联网）。

用法::

    python -X utf8 scripts/v4_release_gate.py --evidence release/evidence.json

退出码：0 = 全部门禁通过（可发布候选）；1 = 有阻断门禁（当前状态）；2 = 证据无效。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402
from release.gate import GateError, evaluate, render_report  # noqa: E402

TZ = timezone(timedelta(hours=8))
DEFAULT_EVIDENCE = 'release/evidence.json'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='V4 发布门禁检查（只读）')
    parser.add_argument('--evidence', default=DEFAULT_EVIDENCE)
    parser.add_argument('--profile', default='', choices=('', 'production', 'personal'))
    parser.add_argument('--out', default='docs_local/evaluations/v4.14-release-gate-'
                                        + datetime.now(TZ).strftime('%Y%m%d'))
    args = parser.parse_args(argv)

    path = ROOT / args.evidence if not Path(args.evidence).is_absolute() else Path(args.evidence)
    try:
        evidence = json.loads(path.read_text(encoding='utf-8'))
        result = evaluate(evidence, profile=args.profile or None)
    except (OSError, ValueError, GateError) as exc:
        print(f'证据无效：{exc}', file=sys.stderr)
        return 2

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    payload = {'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
               'evidence': str(path), **result}
    atomic_write_json(out / 'gate.json', payload)
    atomic_write_text(out / 'report.md', render_report(result))
    print(json.dumps({'ready_for_release': result['ready_for_release'],
                      'blocking_gates': result['blocking_gates'],
                      'out': str(out)}, ensure_ascii=False))
    return 0 if result['ready_for_release'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
