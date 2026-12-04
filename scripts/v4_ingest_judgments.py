"""把真实裁判结果写进 ops_eval append-only 库（U7）。

之前 12 次 DeepSeek 裁判只存在 docs_local 的 judges.json，ops_eval 里
raw_judgments=0；本脚本把每条判决与仲裁结果登记为不可变行，重复运行幂等。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ops_eval.store import OpsEvalStore  # noqa: E402

DEFAULT_JUDGES = 'docs_local/evaluations/v4.24-real-judge-20261204/judges.json'
DEFAULT_STORE = 'data/ops_eval/opseval.sqlite'


def _digest(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:24]


def build_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """从 judges.json 生成 raw_judgments / arbitration_records 待写行。"""
    rows: list[dict[str, Any]] = []
    for run in payload.get('runs') or []:
        if not isinstance(run, dict):
            continue
        delivery_id = str(run.get('delivery_id') or '').strip()
        judge = run.get('judge')
        if not delivery_id or not isinstance(judge, dict):
            continue
        judgment = {
            'delivery_id': delivery_id,
            'kind': run.get('kind'),
            'title': run.get('title'),
            'judge': judge,
            'material_sha256': run.get('material_sha256'),
            'verdict_count': run.get('verdict_count'),
        }
        rows.append({'table': 'raw_judgments',
                     'judgment_id': 'jdg_' + _digest(judgment),
                     'request_id': delivery_id,
                     'body': judgment})
        arbitration = run.get('arbitration')
        if isinstance(arbitration, dict) and arbitration:
            record = {'delivery_id': delivery_id, 'arbitration': arbitration}
            rows.append({'table': 'arbitration_records',
                         'record_id': 'arb_' + _digest(record),
                         'request_id': delivery_id,
                         'body': record})
    return rows


def ingest_rows(store: OpsEvalStore, rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    summary = {'raw_judgments': 0, 'arbitration_records': 0, 'skipped': 0}
    existing: dict[str, set[str]] = {'raw_judgments': set(), 'arbitration_records': set()}
    for table in existing:
        existing[table] = {str(row[('judgment_id' if table == 'raw_judgments'
                                    else 'record_id')])
                           for row in store.rows(table)}
    for row in rows:
        table = row['table']
        key = 'judgment_id' if table == 'raw_judgments' else 'record_id'
        if row[key] in existing[table]:
            summary['skipped'] += 1
            continue
        store.append(table, **{key: row[key], 'request_id': row['request_id'],
                               'body': row['body']})
        existing[table].add(row[key])
        summary[table] += 1
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='真实裁判结果 → ops_eval 库')
    parser.add_argument('--judges', default=DEFAULT_JUDGES)
    parser.add_argument('--store', default=DEFAULT_STORE)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    try:
        payload = json.loads((ROOT / args.judges).read_text(encoding='utf-8'))
        rows = build_rows(payload)
        if args.dry_run:
            print(json.dumps({'rows': len(rows),
                              'raw_judgments': sum(1 for r in rows
                                                   if r['table'] == 'raw_judgments'),
                              'arbitration_records': sum(1 for r in rows
                                                         if r['table'] == 'arbitration_records')},
                             ensure_ascii=False))
            return 0
        store = OpsEvalStore(ROOT / args.store)
        summary = ingest_rows(store, rows)
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except (OSError, ValueError) as exc:
        print(f'入库失败：{exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
