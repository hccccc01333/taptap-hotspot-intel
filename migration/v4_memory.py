"""把 V4 事件与评测结果写入记忆（仅短期/候选，不冒充长期知识）。

- 事件 → ``active_trend`` 短期记忆（TTL 由 governance 管）；
- 评测验收 → ``agent_insight`` 短期记忆（agent_generated，不自动进长期）；
- 不写 ``human_decision``、不晋升 playbook：那需要真人，不能由迁移脚本代签。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from memory.store import MemoryStore  # noqa: E402

DEFAULT_MEMORY = 'data/v4/memory/v4_memory.sqlite3'


def write_events(memory: MemoryStore, rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    summary = {'events': 0, 'skipped': 0, 'rejected': 0}
    for row in rows:
        event_id = str(row.get('event_id') or '')
        if not event_id:
            summary['skipped'] += 1
            continue
        payload = {
            'source': 'v4_context_event',
            'event_id': event_id,
            'title': str(row.get('title') or ''),
            'url': str(row.get('source_url') or ''),
            'published_at': row.get('published_at'),
            'facts': int(row.get('facts') or 0),
            'verified': False,
            'note': 'V4 事件库迁移；短期待核对，不是已验证事实。',
        }
        try:
            memory.put_short_term('active_trend', payload,
                                  memory_id=f'stm_v4_event_{event_id}')
        except ValueError:
            summary['rejected'] += 1
            continue
        summary['events'] += 1
    return summary


def write_evaluations(memory: MemoryStore,
                      rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    summary = {'evaluations': 0, 'skipped': 0, 'rejected': 0}
    for row in rows:
        artifact_id = str(row.get('artifact_id') or '')
        if not artifact_id:
            summary['skipped'] += 1
            continue
        try:
            body = row.get('body') or {}
            if isinstance(body, str):
                import json
                body = json.loads(body)
        except ValueError:
            summary['rejected'] += 1
            continue
        payload = {
            'source': 'v4_acceptance_result',
            'delivery_id': artifact_id,
            'status': row.get('status'),
            'arbitration': body.get('arbitration') if isinstance(body, dict) else None,
            'human_verified': False,
            'note': '机器仲裁结果，不是人工验收；仅作短期洞察。',
        }
        try:
            memory.put_short_term('agent_insight', payload,
                                  memory_id=f'stm_v4_eval_{artifact_id}')
        except ValueError:
            summary['rejected'] += 1
            continue
        summary['evaluations'] += 1
    return summary


def _context_events(db_path: str | Path) -> list[dict[str, Any]]:
    conn = sqlite3.connect(f'file:{Path(db_path)}?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            'SELECT e.event_id, e.title, e.source_url, e.published_at,'
            ' (SELECT COUNT(*) FROM fact f WHERE f.event_id=e.event_id) AS facts'
            ' FROM event e'
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='V4 事件/评测 → 短期记忆')
    parser.add_argument('--context-db', default='data/v4/context/events.sqlite3')
    parser.add_argument('--ops-store', default='data/ops_eval/opseval.sqlite')
    parser.add_argument('--memory', default=DEFAULT_MEMORY)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    try:
        events = _context_events(args.context_db)
        from ops_eval.store import OpsEvalStore
        ops = OpsEvalStore(ROOT / args.ops_store)
        evaluations = ops.rows('acceptance_results')
        if args.dry_run:
            print({'events': len(events), 'evaluations': len(evaluations),
                   'memory': args.memory})
            return 0
        memory = MemoryStore(ROOT / args.memory)
        result = {'events': write_events(memory, events),
                  'evaluations': write_evaluations(memory, evaluations)}
        print(result)
        return 0
    except (OSError, ValueError) as exc:
        print(f'写入记忆失败：{exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
