"""TapTap 真实运营案例库（V4.05.3）。

一个案例只记录「运营动作发生过什么」：目标、人群、形式、参与路径、站内承接、公开可见
信号、可复用机制与风险。**没有真实效果数据时只能写 ``effect_data='none_public'``**，
不能把曝光/预约的宣传口径当成增长结论。

与 ``schema.py`` 的知识单元分工：知识单元是平台机制与规则（可判定），案例是具体运营
动作（可参照）。两者都要求可追溯来源；案例来源只登记 URL、标题与正文 SHA-256。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Sequence
from urllib.parse import urlsplit

from context.file_io import atomic_write_text

CASE_SCHEMA_VERSION = 'taptap-case-study-v0.1'
EFFECT_STATUSES = ('none_public', 'official_claim_only')
EVIDENCE_STATUS = 'case_observed'

MAX_TITLE = 80
MAX_GOAL = 160
MAX_AUDIENCE = 120
MAX_FORM = 160
MAX_ITEM = 160
MAX_ITEMS = 8
MAX_SOURCE_TITLE = 120
MAX_NOTES = 300

_ID_RE = re.compile(r'^TAP-CASE-\d{3}$')
_DIGEST_RE = re.compile(r'^[0-9a-f]{64}$')


class CaseError(ValueError):
    """案例不满足契约。"""


def _text(value: Any, field: str, *, limit: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise CaseError(f'{field} 必须是字符串')
    text = value.strip()
    if not text and not allow_empty:
        raise CaseError(f'{field} 不能为空')
    if len(text) > limit:
        raise CaseError(f'{field} 超过 {limit} 字')
    return text


def _items(value: Any, field: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        raise CaseError(f'{field} 必须是数组')
    if len(value) > MAX_ITEMS:
        raise CaseError(f'{field} 最多 {MAX_ITEMS} 条')
    return tuple(_text(item, f'{field}[{index}]', limit=MAX_ITEM)
                 for index, item in enumerate(value))


def _date(value: Any, field: str) -> str:
    text = _text(value, field, limit=10)
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise CaseError(f'{field} 必须是 YYYY-MM-DD') from exc
    return text


def _source(value: Any, index: int) -> dict[str, str]:
    if not isinstance(value, dict):
        raise CaseError(f'sources[{index}] 必须是对象')
    allowed = {'url', 'title', 'digest', 'captured_at'}
    unknown = set(value) - allowed
    if unknown:
        raise CaseError(f'sources[{index}] 含未知字段：{sorted(unknown)}')
    url = _text(value.get('url'), f'sources[{index}].url', limit=500)
    parts = urlsplit(url)
    if parts.scheme != 'https' or not parts.hostname:
        raise CaseError(f'sources[{index}].url 必须是公开 https 地址')
    if parts.query or parts.fragment or parts.username or parts.password:
        raise CaseError(f'sources[{index}].url 不允许参数、片段或用户信息')
    title = _text(value.get('title'), f'sources[{index}].title',
                  limit=MAX_SOURCE_TITLE)
    digest = value.get('digest')
    if not isinstance(digest, str) or not _DIGEST_RE.match(digest):
        raise CaseError(f'sources[{index}].digest 必须是 64 位十六进制')
    captured_at = _text(value.get('captured_at'), f'sources[{index}].captured_at',
                        limit=40)
    try:
        date.fromisoformat(captured_at[:10])
    except ValueError as exc:
        raise CaseError(f'sources[{index}].captured_at 需以 YYYY-MM-DD 开头') from exc
    return {'url': url, 'title': title, 'digest': digest,
            'captured_at': captured_at}


@dataclass(frozen=True)
class CaseStudy:
    """一次公开可见的运营动作（不是效果证明）。"""

    case_id: str
    title: str
    activity_type: str
    organizer: str
    occurred_at: str
    business_goal: str
    target_audience: str
    creative_form: str
    participation_path: tuple[str, ...]
    platform_carry: tuple[str, ...]
    public_signals: tuple[str, ...]
    reusable_mechanisms: tuple[str, ...]
    risks: tuple[str, ...]
    effect_data: str
    evidence_status: str
    sources: tuple[dict[str, str], ...]
    review_date: str
    notes: str = ''

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if not isinstance(self.case_id, str) or not _ID_RE.match(self.case_id):
            raise CaseError(f'case_id 需形如 TAP-CASE-001：{self.case_id!r}')
        _text(self.title, 'title', limit=MAX_TITLE)
        _text(self.activity_type, 'activity_type', limit=40)
        _text(self.organizer, 'organizer', limit=40)
        _date(self.occurred_at, 'occurred_at')
        _text(self.business_goal, 'business_goal', limit=MAX_GOAL)
        _text(self.target_audience, 'target_audience', limit=MAX_AUDIENCE)
        _text(self.creative_form, 'creative_form', limit=MAX_FORM)
        for field in ('participation_path', 'platform_carry', 'public_signals',
                      'reusable_mechanisms', 'risks'):
            _items(getattr(self, field), field)
        if self.effect_data not in EFFECT_STATUSES:
            raise CaseError(f'effect_data 需为 {EFFECT_STATUSES}')
        if self.evidence_status != EVIDENCE_STATUS:
            raise CaseError(f'案例的 evidence_status 必须是 {EVIDENCE_STATUS!r}')
        if not isinstance(self.sources, tuple) or not self.sources:
            raise CaseError('sources 必须是非空元组')
        for index, source in enumerate(self.sources):
            _source(source, index)
        _date(self.review_date, 'review_date')
        _text(self.notes, 'notes', limit=MAX_NOTES, allow_empty=True)

    def as_dict(self) -> dict[str, Any]:
        return {
            'schema': CASE_SCHEMA_VERSION,
            'case_id': self.case_id,
            'title': self.title,
            'activity_type': self.activity_type,
            'organizer': self.organizer,
            'occurred_at': self.occurred_at,
            'business_goal': self.business_goal,
            'target_audience': self.target_audience,
            'creative_form': self.creative_form,
            'participation_path': list(self.participation_path),
            'platform_carry': list(self.platform_carry),
            'public_signals': list(self.public_signals),
            'reusable_mechanisms': list(self.reusable_mechanisms),
            'risks': list(self.risks),
            'effect_data': self.effect_data,
            'evidence_status': self.evidence_status,
            'sources': [dict(item) for item in self.sources],
            'review_date': self.review_date,
            'notes': self.notes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'CaseStudy':
        if not isinstance(data, dict):
            raise CaseError('案例必须是 JSON 对象')
        allowed = {'schema', 'case_id', 'title', 'activity_type', 'organizer',
                   'occurred_at', 'business_goal', 'target_audience', 'creative_form',
                   'participation_path', 'platform_carry', 'public_signals',
                   'reusable_mechanisms', 'risks', 'effect_data', 'evidence_status',
                   'sources', 'review_date', 'notes'}
        unknown = set(data) - allowed
        if unknown:
            raise CaseError(f'未知字段：{sorted(unknown)}')
        if data.get('schema') not in (None, CASE_SCHEMA_VERSION):
            raise CaseError(f'未知 schema：{data.get("schema")!r}')
        return cls(
            case_id=data.get('case_id', ''),
            title=data.get('title', ''),
            activity_type=data.get('activity_type', ''),
            organizer=data.get('organizer', ''),
            occurred_at=data.get('occurred_at', ''),
            business_goal=data.get('business_goal', ''),
            target_audience=data.get('target_audience', ''),
            creative_form=data.get('creative_form', ''),
            participation_path=tuple(data.get('participation_path') or ()),
            platform_carry=tuple(data.get('platform_carry') or ()),
            public_signals=tuple(data.get('public_signals') or ()),
            reusable_mechanisms=tuple(data.get('reusable_mechanisms') or ()),
            risks=tuple(data.get('risks') or ()),
            effect_data=data.get('effect_data', ''),
            evidence_status=data.get('evidence_status', ''),
            sources=tuple(data.get('sources') or ()),
            review_date=data.get('review_date', ''),
            notes=data.get('notes', ''),
        )


def validate_cases(cases: Iterable[CaseStudy]) -> dict[str, Any]:
    seen: set[str] = set()
    counts = {'total': 0, 'by_type': {}}
    for case in cases:
        if not isinstance(case, CaseStudy):
            raise CaseError('案例库里混入了非 CaseStudy 对象')
        if case.case_id in seen:
            raise CaseError(f'case_id 重复：{case.case_id}')
        seen.add(case.case_id)
        counts['total'] += 1
        counts['by_type'][case.activity_type] = counts['by_type'].get(
            case.activity_type, 0) + 1
    return counts


def parse_cases(text: str, *, source: str = '<memory>') -> tuple[CaseStudy, ...]:
    cases: list[CaseStudy] = []
    for number, line in enumerate(str(text).splitlines(), start=1):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except ValueError as exc:
            raise CaseError(f'{source} 第 {number} 行不是 JSON：{exc}') from exc
        try:
            cases.append(CaseStudy.from_dict(payload))
        except CaseError as exc:
            raise CaseError(f'{source} 第 {number} 行不合法：{exc}') from exc
    validate_cases(cases)
    return tuple(cases)


def load_cases(path: str | Path) -> tuple[CaseStudy, ...]:
    path = Path(path)
    if not path.is_file():
        raise CaseError(f'案例库文件不存在：{path}')
    return parse_cases(path.read_text(encoding='utf-8'), source=str(path))


def save_cases(path: str | Path, cases: Sequence[CaseStudy]) -> Path:
    validate_cases(cases)
    lines = [json.dumps(case.as_dict(), ensure_ascii=False, sort_keys=True)
             for case in cases]
    path = Path(path)
    atomic_write_text(path, '\n'.join(lines) + ('\n' if lines else ''))
    return path


def describe_cases(cases: Iterable[CaseStudy]) -> dict[str, Any]:
    counts = validate_cases(cases)
    return {'schema': 'taptap-case-library-summary-v0.1', **counts}


__all__ = ['CASE_SCHEMA_VERSION', 'CaseError', 'CaseStudy', 'EFFECT_STATUSES',
           'describe_cases', 'load_cases', 'parse_cases', 'save_cases',
           'validate_cases']
