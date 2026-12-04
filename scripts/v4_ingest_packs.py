"""把 V4 研究包接入统一事件/上下文库（context/events.sqlite3）。

之前研究包只落盘、不进事件库，导致「事件库 1 条 vs 交付 52 条」的断层。
本脚本只做一件可审计的事：发现 pack → 调用 ``context.engine.ingest_pack`` →
记录新增/跳过/失败。幂等由 ingest_pack 自身保证。

默认排除 shadow / benchmark / fixture 包，避免测试事件污染业务事件库；
需要对照数据时用 ``--include-shadow``。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.engine import ingest_pack  # noqa: E402
from context.file_io import atomic_write_json  # noqa: E402

TZ = timezone(timedelta(hours=8))
EXCLUDED_PARTS = ('shadow', 'bench', 'fixture', 'demo')


def discover_packs(root: str | Path, *, include_shadow: bool = False) -> list[Path]:
    """返回含 summary.json 的 pack 目录；默认排除测试/对照包。"""
    base = Path(root)
    if not base.exists():
        return []
    packs: list[Path] = []
    for summary in sorted(base.rglob('summary.json')):
        pack = summary.parent
        if not (pack / 'summary.json').is_file():
            continue
        # 只收真正的 pack：summary 下至少有一个带 evidence.json 的事件目录。
        if not any(child.is_dir() and (child / 'evidence.json').is_file()
                   for child in pack.iterdir()):
            continue
        lowered = str(pack).lower()
        if not include_shadow and any(part in lowered for part in EXCLUDED_PARTS):
            continue
        packs.append(pack)
    return packs


def ingest_all(packs: Sequence[Path], db_path: str | Path, *,
               ingest: Callable[[Path, str | Path], dict[str, Any]] = ingest_pack,
               ) -> dict[str, Any]:
    total = {'packs': 0, 'events': 0, 'versions': 0, 'facts': 0, 'cards': 0,
             'skipped': 0, 'failed': 0}
    rows: list[dict[str, Any]] = []
    for pack in packs:
        total['packs'] += 1
        try:
            created = ingest(pack, db_path)
        except Exception as error:  # 单个坏包不阻断其余
            total['failed'] += 1
            rows.append({'pack': str(pack), 'status': 'failed',
                         'error': f'{type(error).__name__}: {error}'})
            continue
        if not any(int(created.get(key) or 0) for key in
                   ('events', 'versions', 'facts', 'cards')):
            total['skipped'] += 1
            rows.append({'pack': str(pack), 'status': 'unchanged',
                         'created': created})
            continue
        for key in ('events', 'versions', 'facts', 'cards'):
            total[key] += int(created.get(key) or 0)
        rows.append({'pack': str(pack), 'status': 'ingested', 'created': created})
    return {'summary': total, 'packs': rows}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='V4 研究包 → 统一事件库')
    parser.add_argument('--root', default='data/v4')
    parser.add_argument('--db', default='data/v4/context/events.sqlite3')
    parser.add_argument('--include-shadow', action='store_true')
    parser.add_argument('--out', default='docs_local/evaluations/v4.33-pack-ingest')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)

    packs = discover_packs(args.root, include_shadow=args.include_shadow)
    if args.dry_run:
        print(json.dumps({'packs': [str(p) for p in packs], 'count': len(packs)},
                         ensure_ascii=False))
        return 0
    report = ingest_all(packs, args.db)
    report['generated_at'] = datetime.now(TZ).isoformat(timespec='seconds')
    report['db'] = str(args.db)
    report['include_shadow'] = args.include_shadow
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out / 'report.json', report)
    print(json.dumps(report['summary'], ensure_ascii=False))
    return 0 if report['summary']['failed'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
