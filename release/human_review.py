"""G4 人工评审登记：模板生成与签名校验（只读交付、只写证据）。

这不是「自动评审」：脚本只生成空白模板、校验真人填写的评审表、把结果登记到
``release/evidence.json``。没有真人填写与签名时，任何字段都不会被写成通过。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

SCHEMA = 'v4-human-review-sheet-v0.1'
DECISIONS = ('accept', 'reject', 'needs_changes')
MIN_CASES = 10


class ReviewError(ValueError):
    """评审表不合法。"""


def build_template(index_path: str | Path, *, reviewer: str = '') -> dict[str, Any]:
    payload = json.loads(Path(index_path).read_text(encoding='utf-8'))
    cases = payload.get('cases')
    if not isinstance(cases, list):
        cases = payload.get('files') or payload.get('deliveries') or []
    if not isinstance(cases, list) or not cases:
        raise ReviewError('index.json 没有可评审条目')
    rows = []
    for item in cases:
        if not isinstance(item, dict):
            continue
        delivery_id = str(item.get('delivery_id') or item.get('id') or '').strip()
        if not delivery_id:
            continue
        rows.append({'delivery_id': delivery_id,
                     'decision': '',
                     'rationale': '',
                     'reviewed_at': ''})
    if len(rows) < MIN_CASES:
        raise ReviewError(f'可评审条目不足 {MIN_CASES} 条（{len(rows)}）')
    return {'schema': SCHEMA, 'reviewer': reviewer, 'signed_at': '',
            'cases': rows}


def validate_sheet(sheet: dict[str, Any]) -> list[dict[str, str]]:
    if not isinstance(sheet, dict) or sheet.get('schema') != SCHEMA:
        raise ReviewError(f'评审表 schema 需为 {SCHEMA}')
    reviewer = str(sheet.get('reviewer') or '').strip()
    if len(reviewer) < 2:
        raise ReviewError('reviewer 至少 2 个字符')
    signed_at = str(sheet.get('signed_at') or '').strip()
    try:
        datetime.fromisoformat(signed_at)
    except ValueError as error:
        raise ReviewError('signed_at 必须是 ISO 时间') from error
    cases = sheet.get('cases')
    if not isinstance(cases, list) or len(cases) < MIN_CASES:
        raise ReviewError(f'至少需要 {MIN_CASES} 条评审')
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            raise ReviewError(f'第 {index + 1} 条不是对象')
        delivery_id = str(case.get('delivery_id') or '').strip()
        if not delivery_id or delivery_id in seen:
            raise ReviewError(f'第 {index + 1} 条 delivery_id 缺失或重复')
        seen.add(delivery_id)
        decision = str(case.get('decision') or '').strip()
        if decision not in DECISIONS:
            raise ReviewError(f'{delivery_id} 的 decision 需为 {DECISIONS}')
        rationale = str(case.get('rationale') or '').strip()
        if len(rationale) < 20:
            raise ReviewError(f'{delivery_id} 的理由至少 20 字')
        reviewed_at = str(case.get('reviewed_at') or '').strip()
        try:
            datetime.fromisoformat(reviewed_at)
        except ValueError as error:
            raise ReviewError(f'{delivery_id} 的 reviewed_at 必须是 ISO 时间') from error
        rows.append({'delivery_id': delivery_id, 'decision': decision,
                     'rationale': rationale, 'reviewed_at': reviewed_at})
    return rows


def apply_evidence(evidence: dict[str, Any], sheet: dict[str, Any],
                   *, reviewer: str) -> dict[str, Any]:
    rows = validate_sheet(sheet)
    if str(sheet['reviewer']).strip() != reviewer.strip():
        raise ReviewError('reviewer 与评审表签名不一致')
    signed_at = str(sheet['signed_at'])
    digest = hashlib.sha256(json.dumps(sheet, ensure_ascii=False,
                                       sort_keys=True).encode('utf-8')).hexdigest()
    updated = json.loads(json.dumps(evidence))
    updated['review'] = {
        'human_reviewed_deliveries': len(rows),
        'reviewer': reviewer,
        'signed_at': signed_at,
        'sheet_sha256': digest,
        'decisions': {row['delivery_id']: row['decision'] for row in rows},
        'note': '人工评审表由真人填写并签名；脚本只校验与登记。',
    }
    return updated


def render_report(rows: list[dict[str, str]], *, reviewer: str) -> str:
    counts: dict[str, int] = {}
    for row in rows:
        counts[row['decision']] = counts.get(row['decision'], 0) + 1
    lines = ['# G4 人工评审登记', '', f'- 评审人：{reviewer}',
             f'- 条数：{len(rows)}', f"- 结论分布：{counts}", '',
             '| 交付 | 结论 | 理由 |', '| --- | --- | --- |']
    for row in rows:
        lines.append(f"| {row['delivery_id']} | {row['decision']} | {row['rationale']} |")
    return '\n'.join(lines)


__all__ = ['DECISIONS', 'MIN_CASES', 'ReviewError', 'SCHEMA', 'apply_evidence',
           'build_template', 'render_report', 'validate_sheet']
