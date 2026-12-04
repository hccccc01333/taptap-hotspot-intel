"""人工审批之后的长期晋升：只有真人签名并批准，才把短期/提案写进长期记忆。

职责边界（三层分离，任何一层都不许越权）：

- ``plan_promotions``：**只读**。把「短期记忆 + 策略提案」按审批文件排成晋升计划；
  未签名 / 未 approve / 理由不足 / 未知 item / PII —— 一律 ``pending`` 或 ``refused``，
  绝不因为「看起来合理」就进入计划。
- ``apply_promotions``：**唯一写路径**。策略提案 → ``decision_memory``；
  事件短期记忆 → ``knowledge_item``（business / P2 / human_verified / verified_by=reviewer）。
  重复应用幂等：同一份签名审批不会产生第二版长期知识。
- 本模块不改 prompt、不改权重、不碰生产默认；没有审批文件时所有项都是 pending。

字段口径与既有门禁保持一致：
- 审批 schema / reviewer / signature / signed_at / items 的规则复用
  :mod:`migration.approval`（这里只把 ``load_approval`` 的抛错换成可报告的原因）；
- 写的来源标记统一为 ``source='v4_migration'``、``authority='P2'``；
- 决策来源 ``source_ref='approval:<sha256 前 16 位>'``，与 ``migration.approval`` 完全一致，
  所以 ``v4_approve`` 与 ``v4_promote`` 对同一条提案不会写两条决策。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from memory import governance as G
from memory.store import WriteRejected
from migration.approval import DECISIONS, SCHEMA

PLAN_SCHEMA = 'v4-promotion-plan-v0.1'
REPORT_SCHEMA = 'v4-promotion-report-v0.1'
MIN_REASON_CHARS = 8
AUTHORITY = 'P2'
MEMORY_SOURCE = 'v4_migration'
SOURCE_REF_PREFIX = 'approval:'
STATUSES = ('approved', 'pending', 'refused')


class PromotionError(ValueError):
    """晋升门禁拒绝：未签名 / 理由为空 / 未知 item / 计划与审批不一致。"""


class PromotionPlan(dict):
    """晋升计划。dict 子类，``as_dict()`` 返回可直接 json.dumps 的普通副本。"""

    def as_dict(self) -> dict[str, Any]:
        return json.loads(json.dumps(self, ensure_ascii=False))


class PromotionReport(dict):
    """晋升执行报告。``as_dict()`` 同上。"""

    def as_dict(self) -> dict[str, Any]:
        return json.loads(json.dumps(self, ensure_ascii=False))


# ---------------------------------------------------------------- 审批门禁（只判不写）
def _text(value: Any) -> str:
    return str(value or '').strip()


def approval_signature_problem(approval: Any) -> str | None:
    """返回审批文件不合法/未签名的原因；``None`` 表示可以进入审批解释。

    与 :func:`migration.approval.load_approval` 同规则，但不抛错 ——
    空白模板也要能生成「全部 pending」的计划，而不是让脚本崩掉。
    """
    if not isinstance(approval, Mapping):
        return '缺少审批文件'
    if _text(approval.get('schema')) != SCHEMA:
        return f'审批文件 schema 需为 {SCHEMA}'
    if len(_text(approval.get('signature'))) < 8:
        return '缺少签名（signature 至少 8 个字符）'
    if len(_text(approval.get('reviewer'))) < 2:
        return 'reviewer 至少 2 个字符'
    try:
        datetime.fromisoformat(_text(approval.get('signed_at')))
    except ValueError:
        return 'signed_at 必须是 ISO 时间'
    items = approval.get('items')
    if (not isinstance(items, Sequence) or isinstance(items, (str, bytes))
            or len(items) == 0):
        return 'items 不能为空'
    return None


def approval_signed(approval: Any) -> bool:
    """审批文件是否带有效签名（不含对单条 approve 的判断）。"""
    return approval_signature_problem(approval) is None


def approval_digest(approval: Any) -> str:
    """审批文件全文摘要；与 migration.approval 的算法一致。"""
    if not isinstance(approval, Mapping):
        return ''
    body = json.dumps(approval, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(body.encode('utf-8')).hexdigest()


# ---------------------------------------------------------------- 候选（提案 + 短期记忆）
def _payload_of(raw: Mapping[str, Any]) -> dict[str, Any]:
    payload = raw.get('payload')
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            payload = {}
    if not isinstance(payload, Mapping):
        payload = {}
    return dict(payload)


def _candidate_entries(short_items: Any,
                       proposals: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """提案在前、短期事件在后；重复 item_id 只保留第一条并记录。"""
    if isinstance(proposals, Mapping):
        proposals = proposals.get('proposals') or []
    entries: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    seen: set[str] = set()

    for proposal in proposals or []:
        if not isinstance(proposal, Mapping):
            continue
        item_id = _text(proposal.get('proposal_id') or proposal.get('item_id'))
        if not item_id:
            continue
        if item_id in seen:
            duplicates.append({'item_id': item_id, 'kind': 'strategy'})
            continue
        seen.add(item_id)
        entries.append({
            'kind': 'strategy',
            'item_id': item_id,
            'title': _text(proposal.get('target') or proposal.get('title')) or item_id,
            'target': _text(proposal.get('target')),
            'payload': dict(proposal),
        })

    for raw in short_items or []:
        if not isinstance(raw, Mapping):
            continue
        payload = _payload_of(raw)
        event_id = _text(payload.get('event_id') or raw.get('event_id')
                         or raw.get('memory_id'))
        if not event_id:
            continue
        if event_id in seen:
            duplicates.append({'item_id': event_id, 'kind': 'event'})
            continue
        seen.add(event_id)
        entries.append({
            'kind': 'event',
            'item_id': event_id,
            'title': _text(payload.get('title') or raw.get('title')) or event_id,
            'memory_id': _text(raw.get('memory_id')),
            'short_kind': _text(raw.get('kind')),
            'payload': payload,
        })
    return entries, duplicates


def _pii_problem(entry: Mapping[str, Any]) -> str:
    """与 ``upsert_knowledge`` 同口径扫描（subject + payload）。"""
    bad = G.scan_pii({'subject': entry.get('item_id'),
                      'payload': entry.get('payload') or {}})
    return '、'.join(str(item) for item in bad)


# ---------------------------------------------------------------- 审批解释
def _approval_decisions(approval: Any, candidate_ids: set[str]
                        ) -> tuple[dict[str, dict[str, str]], list[dict[str, Any]]]:
    """把审批项解释成 {item_id: {decision, reason}}，非法项进 refusals。"""
    decisions: dict[str, dict[str, str]] = {}
    refusals: list[dict[str, Any]] = []
    if not isinstance(approval, Mapping):
        return decisions, refusals
    seen: set[str] = set()
    items = approval.get('items')
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        return decisions, refusals
    for position, item in enumerate(items):
        if not isinstance(item, Mapping):
            refusals.append({'scope': 'approval', 'item_id': '',
                             'position': position, 'reason': '审批项不是对象'})
            continue
        item_id = _text(item.get('item_id'))
        decision = _text(item.get('decision'))
        reason = _text(item.get('reason'))
        if not item_id:
            refusals.append({'scope': 'approval', 'item_id': '',
                             'position': position, 'reason': '缺少 item_id'})
            continue
        if item_id in seen:
            refusals.append({'scope': 'approval', 'item_id': item_id, 'position': position,
                             'reason': '重复审批项，保留第一条'})
            continue
        seen.add(item_id)
        if decision not in DECISIONS:
            refusals.append({'scope': 'approval', 'item_id': item_id, 'position': position,
                             'reason': 'decision 必须是 approve|reject'})
            continue
        if len(reason) < MIN_REASON_CHARS:
            refusals.append({'scope': 'approval', 'item_id': item_id, 'position': position,
                             'reason': f'理由为空或不足 {MIN_REASON_CHARS} 字'})
            continue
        if item_id not in candidate_ids:
            refusals.append({'scope': 'approval', 'item_id': item_id, 'position': position,
                             'reason': '未知 item：没有对应提案或短期记忆'})
            continue
        decisions[item_id] = {'decision': decision, 'reason': reason}
    return decisions, refusals


# ---------------------------------------------------------------- 计划
def plan_promotions(short_items: Any, proposals: Any,
                    approval: Any = None) -> PromotionPlan:
    """生成晋升计划（只读，不接触记忆库）。

    只有审批文件签名有效、且该 item 在 ``approval.items`` 里明确 ``approve``、
    理由 ≥8 字时，计划里的状态才是 ``approved``；其余一律 ``pending``。
    PII 命中的候选直接 ``refused``（连 pending 都不算可晋升）。
    """
    entries, duplicates = _candidate_entries(short_items, proposals)
    candidate_ids = {str(entry['item_id']) for entry in entries}
    problem = approval_signature_problem(approval)
    signed = problem is None
    reviewer = _text(approval.get('reviewer')) if isinstance(approval, Mapping) else ''
    signed_at = _text(approval.get('signed_at')) if isinstance(approval, Mapping) else ''

    refusals: list[dict[str, Any]] = [
        {'scope': 'candidate', 'item_id': str(item['item_id']), 'kind': item['kind'],
         'reason': '重复候选，只保留第一条'}
        for item in duplicates
    ]
    # 未签名时不去解释 items —— 空白模板里的空 decision 不算「恶意」，只算未批准。
    decisions, approval_refusals = ({}, []) if not signed else _approval_decisions(
        approval, candidate_ids)
    refusals.extend(approval_refusals)

    promotions: list[dict[str, Any]] = []
    by_kind: dict[str, dict[str, int]] = {
        'strategy': {'candidates': 0, 'approved': 0},
        'event': {'candidates': 0, 'approved': 0},
    }
    counts = {'candidates': len(entries), 'approved': 0, 'pending': 0, 'refused': 0,
              'reviewer_rejections': 0, 'refusal_records': len(refusals)}

    for entry in entries:
        item = dict(entry)
        kind = str(item['kind'])
        by_kind.setdefault(kind, {'candidates': 0, 'approved': 0})
        by_kind[kind]['candidates'] += 1
        pii = _pii_problem(item)
        decision = decisions.get(str(item['item_id']))
        if pii:
            status, reason = 'refused', f'PII 拦截（§55）：{pii}'
        elif decision and decision['decision'] == 'approve':
            status = 'approved'
            reason = f"真人批准：{decision['reason']}"
            by_kind[kind]['approved'] += 1
        elif decision and decision['decision'] == 'reject':
            status = 'pending'
            reason = f"真人拒绝：{decision['reason']}"
            counts['reviewer_rejections'] += 1
        elif not signed:
            status, reason = 'pending', f'审批未生效：{problem}'
        else:
            status, reason = 'pending', '未在审批文件中批准'
        counts[status] += 1
        item['status'] = status
        item['decision'] = decision['decision'] if decision else ''
        item['reason'] = reason
        promotions.append(item)

    return PromotionPlan({
        'schema': PLAN_SCHEMA,
        'signed': signed,
        'signature_problem': problem,
        'reviewer': reviewer,
        'signed_at': signed_at,
        'signature_sha256': approval_digest(approval) or None,
        'counts': counts,
        'by_kind': by_kind,
        'promotions': promotions,
        'refusals': refusals,
        'boundary': {
            'auto_promotion': False,
            'plan_only': True,
            'unsigned_means': 'pending',
            'rule': ('只有 approval.items 中 approve（签名有效、理由≥8 字）的项才进入晋升；'
                     '其余一律 pending；本模块绝不自动晋升。'),
            'long_term_targets': {
                'strategy': 'decision_memory(object_type=strategy, decision=approve)',
                'event': 'knowledge_item(business, authority=P2, human_verified=True)',
            },
        },
    })


# ---------------------------------------------------------------- 执行（唯一写路径）
def _knowledge_already(memory: Any, subject: str, source_ref: str) -> bool:
    """同一份签名审批已经晋升过该 subject → 幂等跳过（不再产生新版本）。"""
    row = memory.db.query_one(
        'SELECT item_id, payload FROM knowledge_item WHERE memory_type=? AND subject=?'
        ' AND valid_to IS NULL ORDER BY version DESC', ('business', subject))
    if not row:
        return False
    payload = memory.db.loads(row.get('payload'), {}) or {}
    promotion = payload.get('promotion') if isinstance(payload, Mapping) else None
    return isinstance(promotion, Mapping) and promotion.get('approval_ref') == source_ref


def _long_term_counts(memory: Any) -> dict[str, int]:
    live = memory.db.query_one(
        "SELECT COUNT(*) AS n FROM knowledge_item"
        " WHERE memory_type='business' AND valid_to IS NULL") or {}
    return {
        'knowledge_items': int(memory.db.table_count('knowledge_item')),
        'knowledge_business_live': int(live.get('n') or 0),
        'decision_memory': int(memory.db.table_count('decision_memory')),
        'short_term_memory': int(memory.db.table_count('short_term_memory')),
    }


def _promotion_payload(entry: Mapping[str, Any], reviewer: str,
                       signed_at: str, source_ref: str) -> dict[str, Any]:
    payload = dict(entry.get('payload') or {})
    payload['verified'] = True
    payload['human_verified'] = True
    payload['note'] = '人工审批后由短期记忆晋升为长期知识；证据范围仍限该事件。'
    payload['promotion'] = {
        'approval_ref': source_ref,
        'approved_by': reviewer,
        'signed_at': signed_at,
        'from': 'short_term_memory',
        'source_memory_id': entry.get('memory_id') or '',
    }
    return payload


def apply_promotions(memory: Any, plan: Any, approval: Any) -> PromotionReport:
    """按计划写长期：策略 → decision_memory；事件 → knowledge_item。

    ★ 写之前重新验签、重新解释审批文件，计划本身不被信任 ——
      即使有人手改 plan 把某条改成 ``approved``，没有对应人工批准也直接抛
      :class:`PromotionError`，不会写库。
    """
    if hasattr(plan, 'as_dict'):
        data = plan.as_dict()
    elif isinstance(plan, Mapping):
        data = dict(plan)
    else:
        raise PromotionError('plan 必须是 plan_promotions 的返回值')

    problem = approval_signature_problem(approval)
    if problem:
        raise PromotionError(f'拒绝写入长期：{problem}')
    reviewer = _text(approval.get('reviewer'))
    signed_at = _text(approval.get('signed_at'))
    digest = approval_digest(approval)
    source_ref = SOURCE_REF_PREFIX + digest[:16]

    plan_digest = _text(data.get('signature_sha256'))
    if plan_digest and plan_digest != digest:
        raise PromotionError('计划与审批文件不一致（signature_sha256 不匹配），请重新生成计划')

    entries = [entry for entry in data.get('promotions') or []
               if isinstance(entry, Mapping)]
    plan_ids = {_text(entry.get('item_id')) for entry in entries}
    approved_map, _ = _approval_decisions(approval, plan_ids)

    # 先整体校验再写：计划里任何一条 approved 没有有效人工批准，整次 apply 拒绝，
    # 不能写一半再抛错（否则“计划被手改”会留下半套长期数据）。
    for entry in entries:
        if _text(entry.get('status')) != 'approved':
            continue
        item_id = _text(entry.get('item_id'))
        if item_id not in approved_map:
            raise PromotionError(f'计划中的 {item_id} 没有有效人工批准，拒绝写长期')
        if _text(entry.get('kind')) not in ('strategy', 'event'):
            raise PromotionError(
                f'计划中的 {item_id} 晋升类型未知：{_text(entry.get("kind"))!r}')

    counts = {
        'approved_in_plan': sum(1 for entry in entries
                                if _text(entry.get('status')) == 'approved'),
        'plan_pending': sum(1 for entry in entries
                            if _text(entry.get('status')) == 'pending'),
        'plan_refused': sum(1 for entry in entries
                            if _text(entry.get('status')) == 'refused'),
        'strategy_decisions_written': 0,
        'knowledge_written': 0,
        'skipped_idempotent': 0,
        'pii_rejected': 0,
        'failed': 0,
    }
    report = PromotionReport({
        'schema': REPORT_SCHEMA,
        'mode': 'apply',
        'approval': {
            'reviewer': reviewer,
            'signed_at': signed_at,
            'signature_sha256': digest,
            'source_ref': source_ref,
        },
        'counts': counts,
        'written': [],
        'errors': [],
        'long_term': {},
        'boundary': {
            'auto_promotion': False,
            'human_approval_required': True,
            'writes': ['decision_memory', 'knowledge_item'],
            'prompt_modified': False,
            'weights_modified': False,
            'production_config_modified': False,
        },
    })

    for entry in entries:
        if _text(entry.get('status')) != 'approved':
            continue
        item_id = _text(entry.get('item_id'))
        if item_id not in approved_map:
            raise PromotionError(f'计划中的 {item_id} 没有有效人工批准，拒绝写长期')
        reason = approved_map[item_id]['reason']
        kind = _text(entry.get('kind'))
        try:
            if kind == 'strategy':
                result = memory.record_decision(
                    'strategy', item_id, 'approve', reason_text=reason,
                    reviewer_role=reviewer, source_ref=source_ref)
                if result.get('dedup'):
                    counts['skipped_idempotent'] += 1
                else:
                    counts['strategy_decisions_written'] += 1
                report['written'].append({
                    'kind': 'strategy', 'item_id': item_id,
                    'decision_id': result.get('decision_id'),
                    'dedup': bool(result.get('dedup')),
                })
            elif kind == 'event':
                if _knowledge_already(memory, item_id, source_ref):
                    counts['skipped_idempotent'] += 1
                    report['written'].append({
                        'kind': 'event', 'item_id': item_id, 'dedup': True,
                    })
                    continue
                payload = _promotion_payload(entry, reviewer, signed_at, source_ref)
                result = memory.upsert_knowledge(
                    'business', subject=item_id,
                    title=_text(entry.get('title')) or item_id,
                    payload=payload, authority=AUTHORITY, source=MEMORY_SOURCE,
                    human_verified=True, verified_by=reviewer)
                counts['knowledge_written'] += 1
                report['written'].append({
                    'kind': 'event', 'item_id': item_id,
                    'knowledge_id': result.get('item_id'),
                    'version': result.get('version'),
                    'dedup': False,
                })
            else:
                counts['failed'] += 1
                report['errors'].append({
                    'item_id': item_id, 'error': f'未知晋升类型：{kind!r}',
                })
        except WriteRejected as exc:
            # 书面计划被篡改成含 PII 的内容时，store 仍是最后一道防线。
            counts['pii_rejected'] += 1
            report['errors'].append({'item_id': item_id, 'error': str(exc)})

    memory.db.commit()
    counts['long_term_written'] = (counts['strategy_decisions_written']
                                   + counts['knowledge_written'])
    report['long_term'] = _long_term_counts(memory)
    return report


__all__ = [
    'AUTHORITY',
    'MEMORY_SOURCE',
    'MIN_REASON_CHARS',
    'PLAN_SCHEMA',
    'REPORT_SCHEMA',
    'SOURCE_REF_PREFIX',
    'STATUSES',
    'PromotionError',
    'PromotionPlan',
    'PromotionReport',
    'apply_promotions',
    'approval_digest',
    'approval_signature_problem',
    'approval_signed',
    'plan_promotions',
]
