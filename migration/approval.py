"""人工审批门禁：策略提案只有真人签名后才能写入决策记忆。

不是自动晋升：没有 approval 文件时一律拒绝；approve/reject 都只记录决定，
不改 prompt、不改权重、不改知识库。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA = 'v4-human-approval-v0.1'
DECISIONS = ('approve', 'reject')


class ApprovalError(ValueError):
    """审批文件不合法。"""


def load_approval(path: str | Path) -> dict[str, Any]:
    payload = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(payload, dict) or payload.get('schema') != SCHEMA:
        raise ApprovalError(f'审批文件 schema 需为 {SCHEMA}')
    reviewer = str(payload.get('reviewer') or '').strip()
    if len(reviewer) < 2:
        raise ApprovalError('reviewer 至少 2 个字符')
    if len(str(payload.get('signature') or '').strip()) < 8:
        raise ApprovalError('缺少签名')
    try:
        datetime.fromisoformat(str(payload.get('signed_at') or ''))
    except ValueError as error:
        raise ApprovalError('signed_at 必须是 ISO 时间') from error
    items = payload.get('items')
    if not isinstance(items, list) or not items:
        raise ApprovalError('items 不能为空')
    return payload


def apply_approvals(memory: Any, approval: dict[str, Any]) -> dict[str, Any]:
    summary = {'approved': 0, 'rejected': 0, 'skipped': 0}
    reviewer = str(approval['reviewer']).strip()
    digest = hashlib.sha256(
        json.dumps(approval, ensure_ascii=False, sort_keys=True).encode('utf-8')
    ).hexdigest()
    for item in approval['items']:
        if not isinstance(item, dict):
            summary['skipped'] += 1
            continue
        item_id = str(item.get('item_id') or '').strip()
        decision = str(item.get('decision') or '').strip()
        reason = str(item.get('reason') or '').strip()
        if not item_id or decision not in DECISIONS or len(reason) < 8:
            summary['skipped'] += 1
            continue
        memory.record_decision('strategy', item_id, decision,
                               reason_text=reason,
                               reviewer_role=reviewer,
                               source_ref='approval:' + digest[:16])
        summary['approved' if decision == 'approve' else 'rejected'] += 1
    memory.db.commit()
    return {**summary, 'signature_sha256': digest, 'reviewer': reviewer}


__all__ = ['ApprovalError', 'DECISIONS', 'SCHEMA', 'apply_approvals',
           'load_approval']
