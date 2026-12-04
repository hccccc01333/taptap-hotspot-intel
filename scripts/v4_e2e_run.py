"""V4.0 端到端运行：线索 → （可选搜索发现）→ 研究 → 事件包 → 三类交付。

一条命令串起已有能力，不重复实现研究循环：

1. 调用 ``research.cli --provider deepseek``；无 URL 时由它用 DeepSeek Search 发现来源，
   再由 ToolRouter Fetch 正文、ResearchRunner 组成事件包；
2. ``--json`` 取回研究结果（停止原因、覆盖率、事实核验、交付状态）；
3. 读取 provider-calls / research-state，汇总调用次数、耗时与成本估算；
4. 写出 ``e2e.json`` 运行清单，失败原样记录，不伪造交付。

用法::

    python -X utf8 scripts/v4_e2e_run.py --title "明日方舟 制作组通讯#70期" \
        --event-type patch --event-id e2e_ark_70 --out data/v4/e2e/20261204
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json  # noqa: E402

TZ = timezone(timedelta(hours=8))
SCHEMA = 'v4.0-e2e-run-v0.1'


def _json_from_stdout(text: str) -> dict[str, Any]:
    text = (text or '').strip()
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else {}
    except ValueError:
        start, end = text.find('{'), text.rfind('}')
        if start >= 0 and end > start:
            try:
                value = json.loads(text[start:end + 1])
                return value if isinstance(value, dict) else {}
            except ValueError:
                return {}
    return {}


def _provider_metrics(out_dir: Path, event_id: str) -> dict[str, Any]:
    base = out_dir / event_id
    calls: list[dict[str, Any]] = []
    try:
        payload = json.loads((base / 'provider-calls.json').read_text(encoding='utf-8'))
        if isinstance(payload, dict) and isinstance(payload.get('calls'), list):
            calls = [item for item in payload['calls'] if isinstance(item, dict)]
    except (OSError, ValueError):
        calls = []
    counts: dict[str, int] = {}
    pages = 0
    for call in calls:
        capability = str(call.get('capability') or 'unknown')
        counts[capability] = counts.get(capability, 0) + 1
        cost = call.get('cost') if isinstance(call.get('cost'), dict) else {}
        if capability == 'ocr':
            pages += int(cost.get('pages') or 0)
    estimated = (counts.get('search', 0) * 5 + counts.get('fetch', 0) * 5
                 + pages * 1.5) / 1000 if calls else None
    return {'calls': len(calls), 'by_capability': counts,
            'estimated_cost_cny': round(estimated, 4) if estimated is not None else None}


def summarize(out_dir: Path, event_id: str, delivery_dir: Path,
              research: dict[str, Any], elapsed: float) -> dict[str, Any]:
    pack_dir = out_dir / event_id / 'pack'
    delivery_file = delivery_dir / event_id / 'delivery.json'
    delivery: dict[str, Any] = {}
    if delivery_file.is_file():
        try:
            delivery = json.loads(delivery_file.read_text(encoding='utf-8'))
        except ValueError:
            delivery = {}
    provider = _provider_metrics(out_dir, event_id)
    facts = (research.get('facts_total') or 0)
    verified = (research.get('facts_verified') or 0)
    status = 'ok' if delivery.get('status') in ('needs_review', 'draft') else 'failed'
    return {
        'schema': SCHEMA,
        'at': datetime.now(TZ).isoformat(timespec='seconds'),
        'elapsed_seconds': round(elapsed, 2),
        'input': {'event_id': event_id},
        'research': {
            'status': 'ok' if research.get('ok') else 'failed',
            'stop_reason': research.get('stop_reason'),
            'coverage': research.get('coverage'),
            'facts_total': facts,
            'facts_verified': verified,
            'pack_dir': str(pack_dir) if pack_dir.is_dir() else None,
            'planner': research.get('planner'),
        },
        'delivery': {
            'status': delivery.get('status'),
            'checks_passed': (delivery.get('checks') or {}).get('passed'),
            'checks_total': len((delivery.get('checks') or {}).get('checks') or {}),
            'path': str(delivery_file) if delivery_file.is_file() else None,
        },
        'provider': provider,
        'status': status,
        'note': '端到端运行清单；不发布、不改生产默认，失败原样记录。',
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='V4.0 端到端运行（联网）')
    parser.add_argument('--title', required=True)
    parser.add_argument('--urls', default='')
    parser.add_argument('--event-type', default='event')
    parser.add_argument('--event-id', required=True)
    parser.add_argument('--out', default='data/v4/e2e/' + datetime.now(TZ).strftime('%Y%m%d'))
    parser.add_argument('--delivery-dir', default='data/v4/deliveries')
    parser.add_argument('--planner', default='template', choices=('template', 'auto', 'model'))
    parser.add_argument('--timeout', type=float, default=600.0)
    args = parser.parse_args(argv)

    cmd = [sys.executable, '-X', 'utf8', '-m', 'research.cli',
           '--title', args.title, '--event-type', args.event_type,
           '--provider', 'deepseek', '--planner', args.planner,
           '--event-id', args.event_id, '--out', args.out,
           '--delivery-dir', args.delivery_dir, '--json']
    if args.urls:
        cmd.extend(['--urls', args.urls])
    started = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                              encoding='utf-8', errors='replace',
                              timeout=args.timeout)
        elapsed = time.monotonic() - started
        research = _json_from_stdout(proc.stdout)
    except subprocess.TimeoutExpired:
        elapsed = time.monotonic() - started
        research = {'ok': False, 'error': 'timeout'}
        proc = None
    out_dir = Path(args.out)
    manifest = summarize(out_dir, args.event_id, Path(args.delivery_dir),
                         research, elapsed)
    manifest['input'].update({'title': args.title, 'urls': args.urls,
                              'event_type': args.event_type})
    if proc is not None and proc.returncode != 0:
        manifest['research']['exit_code'] = proc.returncode
        manifest['research']['stderr'] = (proc.stderr or '')[-1000:]
        manifest['status'] = 'failed'
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out_dir / args.event_id / 'e2e.json', manifest)
    print(json.dumps({'status': manifest['status'],
                      'event_id': args.event_id,
                      'delivery': manifest['delivery']['status'],
                      'facts': f"{manifest['research']['facts_verified']}/"
                               f"{manifest['research']['facts_total']}",
                      'provider': manifest['provider'],
                      'elapsed_s': manifest['elapsed_seconds'],
                      'manifest': str(out_dir / args.event_id / 'e2e.json')},
                     ensure_ascii=False))
    return 0 if manifest['status'] == 'ok' else 1


if __name__ == '__main__':
    raise SystemExit(main())
