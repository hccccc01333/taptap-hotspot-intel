"""V4 迁移轮：一条命令串起「V3 接管 → 研究包入库 → 裁判入库」。

每一步是独立子进程，失败只记录不阻断后续；报告写入 docs_local。
默认不跑 V3 接管（避免意外成本），用 ``--takeover --takeover-limit N`` 显式开启。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json  # noqa: E402

TZ = timezone(timedelta(hours=8))
Runner = Callable[[Sequence[str]], subprocess.CompletedProcess]


def _run(cmd: Sequence[str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), cwd=ROOT, capture_output=True, text=True,
                          encoding='utf-8', errors='replace')


def build_steps(args: argparse.Namespace) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    if args.takeover:
        steps.append({
            'name': 'takeover',
            'cmd': [sys.executable, '-X', 'utf8', 'scripts/v4_takeover.py',
                    '--db', args.v3_db, '--limit', str(args.takeover_limit),
                    '--budget-cny', str(args.budget),
                    '--state', args.takeover_state,
                    '--out', args.takeover_out,
                    '--delivery-dir', args.delivery_dir],
            'required': False,
        })
    if not args.skip_ingest:
        steps.append({
            'name': 'ingest_packs',
            'cmd': [sys.executable, '-X', 'utf8', 'scripts/v4_ingest_packs.py',
                    '--root', args.pack_root, '--db', args.context_db],
            'required': True,
        })
    if not args.skip_event_engine:
        steps.append({
            'name': 'event_engine',
            'cmd': [sys.executable, '-X', 'utf8', 'migration/v4_event_engine.py',
                    '--root', args.pack_root,
                    '--out', 'data/v4/context/event_engine'],
            'required': True,
        })
    if not args.skip_judges:
        steps.append({
            'name': 'ingest_judgments',
            'cmd': [sys.executable, '-X', 'utf8', 'scripts/v4_ingest_judgments.py',
                    '--judges', args.judges, '--store', args.ops_store],
            'required': True,
        })
    if not args.skip_eval:
        steps.append({
            'name': 'eval_from_store',
            'cmd': [sys.executable, '-X', 'utf8', 'scripts/v4_eval_from_store.py',
                    '--store', args.ops_store],
            'required': True,
        })
    if not args.skip_memory:
        steps.append({
            'name': 'write_memory',
            'cmd': [sys.executable, '-X', 'utf8', 'migration/v4_memory.py',
                    '--context-db', args.context_db, '--ops-store', args.ops_store,
                    '--memory', args.memory_db],
            'required': True,
        })
    if not args.skip_strategy:
        steps.append({
            'name': 'strategy_proposals',
            'cmd': [sys.executable, '-X', 'utf8', 'migration/v4_strategy.py',
                    '--store', args.ops_store],
            'required': True,
        })
    return steps


def run_steps(steps: Sequence[dict[str, Any]], *, runner: Runner = _run,
              dry_run: bool = False) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for step in steps:
        if dry_run:
            records.append({'name': step['name'], 'cmd': list(step['cmd']),
                            'status': 'planned'})
            continue
        try:
            result = runner(step['cmd'])
            records.append({
                'name': step['name'],
                'cmd': list(step['cmd']),
                'status': 'ok' if result.returncode == 0 else 'failed',
                'exit_code': result.returncode,
                'stdout_tail': (result.stdout or '')[-600:],
                'stderr_tail': (result.stderr or '')[-600:],
            })
        except Exception as error:  # 子进程自身异常也记录
            records.append({'name': step['name'], 'cmd': list(step['cmd']),
                            'status': 'failed',
                            'error': f'{type(error).__name__}: {error}'})
    return records


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='V4 迁移轮（接管→入库）')
    parser.add_argument('--takeover', action='store_true')
    parser.add_argument('--takeover-limit', type=int, default=1)
    parser.add_argument('--budget', type=float, default=0.1)
    parser.add_argument('--v3-db', default='data/v3/agent.sqlite3')
    parser.add_argument('--takeover-state',
                        default='docs_local/evaluations/v4.34-migration-round/state.json')
    parser.add_argument('--takeover-out', default='data/v4/takeover')
    parser.add_argument('--delivery-dir', default='data/v4/deliveries')
    parser.add_argument('--pack-root', default='data/v4')
    parser.add_argument('--context-db', default='data/v4/context/events.sqlite3')
    parser.add_argument('--judges', default='docs_local/evaluations/'
                                            'v4.24-real-judge-20261204/judges.json')
    parser.add_argument('--ops-store', default='data/ops_eval/opseval.sqlite')
    parser.add_argument('--skip-ingest', action='store_true')
    parser.add_argument('--skip-event-engine', action='store_true')
    parser.add_argument('--skip-judges', action='store_true')
    parser.add_argument('--skip-eval', action='store_true')
    parser.add_argument('--skip-memory', action='store_true')
    parser.add_argument('--skip-strategy', action='store_true')
    parser.add_argument('--memory-db', default='data/v4/memory/v4_memory.sqlite3')
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--out', default='docs_local/evaluations/v4.34-migration-round')
    args = parser.parse_args(argv)
    steps = build_steps(args)
    records = run_steps(steps, dry_run=args.dry_run)
    payload = {
        'schema': 'v4-migration-round-v0.1',
        'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'dry_run': args.dry_run,
        'steps': records,
        'ok': all(item['status'] in ('ok', 'planned') for item in records),
    }
    if not args.dry_run:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        atomic_write_json(out / ('report-' + datetime.now(TZ).strftime('%H%M%S') + '.json'),
                          payload)
    print(json.dumps({'ok': payload['ok'],
                      'steps': [{k: item[k] for k in ('name', 'status')
                                 if k in item} for item in records]},
                     ensure_ascii=False))
    return 0 if payload['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
