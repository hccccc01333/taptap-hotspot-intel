"""生成/应用策略提案的人工审批文件。

    # 1. 生成空白审批模板
    python -X utf8 scripts/v4_approve.py --template docs_local/evaluations/v4.35-live-strategy/proposals.json --out approval.json

    # 2. 真人填写 reviewer/signature/signed_at/items 后应用
    python -X utf8 scripts/v4_approve.py --approval approval.json --apply --memory data/v4/memory/v4_memory.sqlite3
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

from memory.store import MemoryStore  # noqa: E402
from migration.approval import (  # noqa: E402
    SCHEMA,
    ApprovalError,
    apply_approvals,
    load_approval,
)

TZ = timezone(timedelta(hours=8))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='策略提案人工审批')
    parser.add_argument('--template')
    parser.add_argument('--out', default='approval.json')
    parser.add_argument('--approval')
    parser.add_argument('--memory', default='data/v4/memory/v4_memory.sqlite3')
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.template:
            data = json.loads(Path(args.template).read_text(encoding='utf-8'))
            items = [{'item_id': p.get('proposal_id'), 'decision': '',
                      'reason': ''} for p in data.get('proposals') or []]
            template = {'schema': SCHEMA, 'reviewer': '', 'signed_at': '',
                        'signature': '', 'items': items}
            Path(args.out).write_text(
                json.dumps(template, ensure_ascii=False, indent=2) + '\n',
                encoding='utf-8')
            print(json.dumps({'template': args.out, 'items': len(items)},
                             ensure_ascii=False))
            return 0
        if not args.approval:
            parser.error('需要 --template 或 --approval')
        approval = load_approval(args.approval)
        if not args.apply:
            print(json.dumps({'reviewer': approval['reviewer'],
                              'items': len(approval['items'])}, ensure_ascii=False))
            return 0
        memory = MemoryStore(ROOT / args.memory)
        summary = apply_approvals(memory, approval)
        memory.db.close()
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except (OSError, ValueError, ApprovalError) as exc:
        print(f'审批失败：{exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
