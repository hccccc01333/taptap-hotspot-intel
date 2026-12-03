"""TapTap 业务知识单元契约（V4.05）。

一条知识单元只描述「平台机制 / 规则 / 指标口径」这一层，并且必须能追溯到一条可复核的
官方来源。它不是原文摘录：``mechanism`` 与 ``constraints`` 是压缩后的业务事实，原始页面
正文只留在 ``docs_local`` 的采集证据里，不入库。

硬约束（写入前校验，不满足直接抛错）：

1. 官方来源（``official_document`` / ``official_skill`` / ``official_manifest``）必须给出
   可复核的 ``source_ref`` 与 64 位 ``source_digest``，且 ``evidence_status`` 只能是
   ``source_supported``；观察类来源不能冒充官方规则；
2. 文本长度有上限（机制 ≤ 400 字、单条约束 ≤ 200 字、最多 10 条），防止把整段原文
   粘进知识库；
3. ``review_date`` 是最近一次人工复核日期；超过有效期是否仍可用由调用方判断，本层不宣称
   知识永远有效；
4. 官方页面 URL 不允许携带查询参数、片段或用户信息（与官方参考库策略一致）。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable
from urllib.parse import urlsplit

SCHEMA_VERSION = 'taptap-business-knowledge-v0.1'

#: 运营阶段，与 TapTap CLI 的 handoff 阶段语义一致。
STAGES = ('reservation', 'testing', 'first_launch', 'long_term', 'unknown')

SOURCE_TYPES = ('official_document', 'official_skill', 'official_manifest',
                'public_case', 'community_observation')
OFFICIAL_SOURCE_TYPES = ('official_document', 'official_skill', 'official_manifest')

EVIDENCE_STATUSES = ('source_supported', 'case_observed', 'community_observed',
                     'unverified', 'disputed')

#: 用户规划中的 12 个知识包。
KB_IDS = tuple(f'KB{i:02d}' for i in range(1, 13))

MAX_MECHANISM = 400
MAX_CONSTRAINT = 200
MAX_CONSTRAINTS = 10
MAX_GOAL = 160
MAX_TOPIC = 80
MAX_DOMAIN = 40
MAX_NOTES = 300

_ID_RE = re.compile(r'^TAP-[A-Z]{2,6}-\d{3}$')
_DIGEST_RE = re.compile(r'^[0-9a-f]{64}$')

_SOURCE_EVIDENCE = {
    'official_document': 'source_supported',
    'official_skill': 'source_supported',
    'official_manifest': 'source_supported',
    'public_case': 'case_observed',
    'community_observation': 'community_observed',
}


class KnowledgeError(ValueError):
    """知识单元不满足契约。"""


def digest_text(text: str) -> str:
    """采集证据的 SHA-256（UTF-8），用于把知识单元绑定到具体版本。"""
    return hashlib.sha256(str(text).encode('utf-8')).hexdigest()


def _check_text(value: Any, field: str, *, limit: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise KnowledgeError(f'{field} 必须是字符串')
    text = value.strip()
    if not text and not allow_empty:
        raise KnowledgeError(f'{field} 不能为空')
    if len(text) > limit:
        raise KnowledgeError(f'{field} 超过 {limit} 字（当前 {len(text)}）')
    return text


def _check_date(value: Any, field: str) -> str:
    text = _check_text(value, field, limit=10)
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise KnowledgeError(f'{field} 必须是 YYYY-MM-DD') from exc
    return text


def _check_url(url: str) -> str:
    if not url:
        return ''
    if any(char.isspace() for char in url):
        raise KnowledgeError('source_url 不能包含空白字符')
    parts = urlsplit(url)
    if parts.scheme != 'https' or not parts.hostname:
        raise KnowledgeError('source_url 必须是公开 https 地址')
    if parts.query or parts.fragment:
        raise KnowledgeError('source_url 不允许携带查询参数或片段')
    if parts.username is not None or parts.password is not None:
        raise KnowledgeError('source_url 不能携带用户信息')
    return url


@dataclass(frozen=True)
class KnowledgeUnit:
    """一条可引用、可复核的业务知识。"""

    knowledge_id: str
    kb: str
    domain: str
    topic: str
    applicable_stage: tuple[str, ...]
    business_goal: str
    mechanism: str
    constraints: tuple[str, ...]
    source_type: str
    evidence_status: str
    source_ref: str
    source_url: str
    source_digest: str
    retrieved_at: str
    review_date: str
    notes: str = ''

    def __post_init__(self) -> None:
        self.validate()

    # ------------------------------------------------------------------ 校验
    def validate(self) -> None:
        if not isinstance(self.knowledge_id, str) or not _ID_RE.match(self.knowledge_id):
            raise KnowledgeError(f'knowledge_id 需形如 TAP-DIST-001：{self.knowledge_id!r}')
        if self.kb not in KB_IDS:
            raise KnowledgeError(f'kb 需为 KB01..KB12：{self.kb!r}')
        _check_text(self.domain, 'domain', limit=MAX_DOMAIN)
        _check_text(self.topic, 'topic', limit=MAX_TOPIC)
        _check_text(self.business_goal, 'business_goal', limit=MAX_GOAL)
        _check_text(self.mechanism, 'mechanism', limit=MAX_MECHANISM)

        stages = self.applicable_stage
        if not isinstance(stages, tuple) or not stages:
            raise KnowledgeError('applicable_stage 必须是非空元组')
        for stage in stages:
            if stage not in STAGES:
                raise KnowledgeError(f'未知运营阶段：{stage!r}')
        if len(set(stages)) != len(stages):
            raise KnowledgeError('applicable_stage 不能重复')
        if 'unknown' in stages and len(stages) > 1:
            raise KnowledgeError('unknown 只能单独出现，不能与具体阶段并列')

        constraints = self.constraints
        if not isinstance(constraints, tuple):
            raise KnowledgeError('constraints 必须是元组')
        if len(constraints) > MAX_CONSTRAINTS:
            raise KnowledgeError(f'constraints 最多 {MAX_CONSTRAINTS} 条')
        for index, item in enumerate(constraints):
            _check_text(item, f'constraints[{index}]', limit=MAX_CONSTRAINT)

        if self.source_type not in SOURCE_TYPES:
            raise KnowledgeError(f'未知 source_type：{self.source_type!r}')
        if self.evidence_status not in EVIDENCE_STATUSES:
            raise KnowledgeError(f'未知 evidence_status：{self.evidence_status!r}')
        expected = _SOURCE_EVIDENCE[self.source_type]
        if self.evidence_status != expected:
            raise KnowledgeError(
                f'{self.source_type} 的 evidence_status 必须是 {expected!r}，'
                f'不能写成 {self.evidence_status!r}')

        _check_text(self.source_ref, 'source_ref', limit=300)
        _check_url(self.source_url)
        if self.source_type in OFFICIAL_SOURCE_TYPES:
            if not _DIGEST_RE.match(self.source_digest or ''):
                raise KnowledgeError('官方来源必须提供 64 位 source_digest')
            if self.source_type in ('official_document', 'official_manifest') \
                    and not self.source_url:
                raise KnowledgeError('官方文档/清单来源必须提供 source_url')
        elif self.source_digest:
            if not _DIGEST_RE.match(self.source_digest):
                raise KnowledgeError('source_digest 必须是 64 位十六进制')
        if self.source_type in ('public_case', 'community_observation') and not self.source_url:
            raise KnowledgeError('观察类来源必须提供 source_url')

        _check_date(self.review_date, 'review_date')
        retrieved = _check_text(self.retrieved_at, 'retrieved_at', limit=40)
        try:
            date.fromisoformat(retrieved[:10])
        except ValueError as exc:
            raise KnowledgeError('retrieved_at 需以 YYYY-MM-DD 开头') from exc
        _check_text(self.notes, 'notes', limit=MAX_NOTES, allow_empty=True)

    # ------------------------------------------------------------------ 序列化
    def as_dict(self) -> dict[str, Any]:
        return {
            'schema': SCHEMA_VERSION,
            'knowledge_id': self.knowledge_id,
            'kb': self.kb,
            'domain': self.domain,
            'topic': self.topic,
            'applicable_stage': list(self.applicable_stage),
            'business_goal': self.business_goal,
            'mechanism': self.mechanism,
            'constraints': list(self.constraints),
            'source_type': self.source_type,
            'evidence_status': self.evidence_status,
            'source_ref': self.source_ref,
            'source_url': self.source_url,
            'source_digest': self.source_digest,
            'retrieved_at': self.retrieved_at,
            'review_date': self.review_date,
            'notes': self.notes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'KnowledgeUnit':
        if not isinstance(data, dict):
            raise KnowledgeError('知识单元必须是 JSON 对象')
        allowed = {'schema', 'knowledge_id', 'kb', 'domain', 'topic', 'applicable_stage',
                   'business_goal', 'mechanism', 'constraints', 'source_type',
                   'evidence_status', 'source_ref', 'source_url', 'source_digest',
                   'retrieved_at', 'review_date', 'notes'}
        unknown = set(data) - allowed
        if unknown:
            raise KnowledgeError(f'未知字段：{sorted(unknown)}')
        if data.get('schema') not in (None, SCHEMA_VERSION):
            raise KnowledgeError(f'未知 schema：{data.get("schema")!r}')
        stages = data.get('applicable_stage') or ()
        constraints = data.get('constraints') or ()
        if not isinstance(stages, (list, tuple)) or not isinstance(constraints, (list, tuple)):
            raise KnowledgeError('applicable_stage / constraints 必须是数组')
        return cls(
            knowledge_id=data.get('knowledge_id', ''),
            kb=data.get('kb', ''),
            domain=data.get('domain', ''),
            topic=data.get('topic', ''),
            applicable_stage=tuple(stages),
            business_goal=data.get('business_goal', ''),
            mechanism=data.get('mechanism', ''),
            constraints=tuple(constraints),
            source_type=data.get('source_type', ''),
            evidence_status=data.get('evidence_status', ''),
            source_ref=data.get('source_ref', ''),
            source_url=data.get('source_url', ''),
            source_digest=data.get('source_digest', ''),
            retrieved_at=data.get('retrieved_at', ''),
            review_date=data.get('review_date', ''),
            notes=data.get('notes', ''),
        )


def validate_units(units: Iterable[KnowledgeUnit]) -> dict[str, Any]:
    """整库校验：id 唯一，返回按阶段/知识包/来源的计数。"""
    seen: set[str] = set()
    counts = {'total': 0, 'by_kb': {}, 'by_stage': {}, 'by_source_type': {}}
    for unit in units:
        if not isinstance(unit, KnowledgeUnit):
            raise KnowledgeError('知识库里混入了非 KnowledgeUnit 对象')
        if unit.knowledge_id in seen:
            raise KnowledgeError(f'knowledge_id 重复：{unit.knowledge_id}')
        seen.add(unit.knowledge_id)
        counts['total'] += 1
        for key, bucket in (('kb', 'by_kb'), ('source_type', 'by_source_type')):
            value = getattr(unit, key)
            counts[bucket][value] = counts[bucket].get(value, 0) + 1
        for stage in unit.applicable_stage:
            counts['by_stage'][stage] = counts['by_stage'].get(stage, 0) + 1
    return counts


__all__ = ['EVIDENCE_STATUSES', 'KB_IDS', 'KnowledgeError', 'KnowledgeUnit',
           'OFFICIAL_SOURCE_TYPES', 'SCHEMA_VERSION', 'SOURCE_TYPES', 'STAGES',
           'digest_text', 'validate_units']
