"""Zen 模型冒烟：一次真实调用，验证 CLI 封装（会联网，手动运行）。

用法::

    python -X utf8 scripts/research_model_smoke.py --out docs_local/evaluations/model-smoke.json
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json  # noqa: E402
from research.model_client import DEFAULT_MODEL, ZenCliClient, ZenClientError  # noqa: E402

TZ = timezone(timedelta(hours=8))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='Zen 模型冒烟（联网）')
    parser.add_argument('--model', default=DEFAULT_MODEL)
    parser.add_argument('--out', default='')
    parser.add_argument('--timeout', type=float, default=120.0)
    args = parser.parse_args(argv)

    client = ZenCliClient(model=args.model, timeout=args.timeout)
    available, reason = client.available()
    record = {'schema': 'research-model-smoke-v0.1',
              'at': datetime.now(TZ).isoformat(timespec='seconds'),
              'model': args.model, 'available': available, 'reason': reason}
    if not available:
        print(f'不可用：{reason}', file=sys.stderr)
        return 3
    prompt = ('只回复一行 JSON，不要解释：'
              '{"ok": true, "role": "smoke", "echo": "海风灯塔"}')
    started = time.monotonic()
    try:
        text = client.complete(prompt, timeout=args.timeout)
    except ZenClientError as exc:
        record.update({'ok': False, 'error': str(exc),
                       'elapsed_ms': int((time.monotonic() - started) * 1000)})
        if args.out:
            atomic_write_json(Path(args.out), record)
        print(f'调用失败：{exc}', file=sys.stderr)
        return 4
    elapsed_ms = int((time.monotonic() - started) * 1000)
    parsed = None
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError):
        parsed = None
    ok = bool(isinstance(parsed, dict) and parsed.get('ok') is True)
    record.update({'ok': ok, 'raw': text[:2000], 'parsed': parsed,
                   'elapsed_ms': elapsed_ms})
    if args.out:
        atomic_write_json(Path(args.out), record)
    print(f"{'OK' if ok else 'INVALID'} | {elapsed_ms}ms | {text[:120]}")
    return 0 if ok else 5


if __name__ == '__main__':
    raise SystemExit(main())
