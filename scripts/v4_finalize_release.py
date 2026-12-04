"""门禁 8/8 后生成 v4.0.0 发布清单（不自动打标签）。

用法::

    python -X utf8 scripts/v4_finalize_release.py --check
    python -X utf8 scripts/v4_finalize_release.py --version v4.0.0 \
        --commit $(git rev-parse --short HEAD) --write
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json  # noqa: E402
from release.finalize import FinalizeError, build_manifest  # noqa: E402
from release.gate import GateError, evaluate  # noqa: E402

TZ = timezone(timedelta(hours=8))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='V4.0.0 发布清单（门禁 8/8）')
    parser.add_argument('--version', default='v4.0.0')
    parser.add_argument('--commit', default='')
    parser.add_argument('--evidence', default='release/evidence.json')
    parser.add_argument('--out', default='release/v4.0.0-manifest.json')
    parser.add_argument('--write', action='store_true')
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args(argv)
    try:
        evidence = json.loads((ROOT / args.evidence).read_text(encoding='utf-8-sig'))
        result = evaluate(evidence)
        if args.check:
            print(json.dumps({'ready_for_release': result['ready_for_release'],
                              'blocking_gates': result['blocking_gates']},
                             ensure_ascii=False))
            return 0 if result['ready_for_release'] else 1
        commit = args.commit or subprocess.run(
            ['git', 'rev-parse', '--short=40', 'HEAD'], cwd=ROOT,
            capture_output=True, text=True, check=True).stdout.strip()
        manifest = build_manifest(version=args.version, commit=commit,
                                  gate_result=result, evidence=evidence,
                                  generated_at=datetime.now(TZ).isoformat(timespec='seconds'))
        if args.write:
            atomic_write_json(ROOT / args.out, manifest)
            print(json.dumps({'manifest': args.out, 'version': manifest['version'],
                              'commit': manifest['commit']}, ensure_ascii=False))
        else:
            print(json.dumps(manifest, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, GateError, FinalizeError,
            subprocess.CalledProcessError) as exc:
        print(f'不能生成发布清单：{exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
