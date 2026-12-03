"""TapTap 玩家需求观察（V4.05.4 第一批）。

这里存的是**公开可见的需求线索**，不是用户画像，也不是平台内部数据：

- 每条观察必须绑定公开来源（URL + 正文 SHA-256）与人工写的适用范围；
- ``prevalence_claim`` 必须为 ``False``——单条帖子/单篇文章不能证明「大多数玩家都这样」；
- ``limitations`` 非空，写清渠道偏差（例如只有 TapTap 站内用户、只有愿意写长文的人）；
- 观察只用于给 Agent 提问和假设，不能直接写成「玩家需要 X」的结论。

与 ``schema.py`` 的知识单元分开：知识单元是平台机制，需求观察是玩家侧信号。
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

NEED_SCHEMA_VERSION = 'taptap-player-need-observation-v0.1'
CATEGORIES = ('发现游戏', '判断与避坑', '攻略答疑', '交流归属', '创作认可',
              '下载安全', '版本更新', '官方互动', '跨平台内容')
EVIDENCE_TYPES = ('official_product_page', 'public_post', 'public_article')
CHANNELS = ('TapTap', '官方站点', '小红书', 'B站', '抖音', '媒体')

MAX_STATEMENT = 160
MAX_AUDIENCE = 80
MAX_LIMITATION = 160
MAX_LIMITATIONS = 5
MAX_SOURCE_TITLE = 120
MAX_NOTES = 300

_ID_RE = re.compile(r'^TAP-NEED-\d{3}$')
_DIGEST_RE = re.compile(r'^[0-9a-f]{64}$')


class NeedError(ValueError):
    """需求观察不满足契约。"""


def _text(value: Any, field: str, *, limit: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise NeedError(f'{field} 必须是字符串')
    text = value.strip()
    if not text and not allow_empty:
        raise NeedError(f'{field} 不能为空')
    if len(text) > limit:
        raise NeedError(f'{field} 超过 {limit} 字')
    return text


def _date(value: Any, field: str) -> str:
    text = _text(value, field, limit=10)
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise NeedError(f'{field} 必须是 YYYY-MM-DD') from exc
    return text


def _source(value: Any, index: int) -> dict[str, str]:
    if not isinstance(value, dict):
        raise NeedError(f'sources[{index}] 必须是对象')
    allowed = {'url', 'title', 'digest', 'captured_at'}
    unknown = set(value) - allowed
    if unknown:
        raise NeedError(f'sources[{index}] 含未知字段：{sorted(unknown)}')
    url = _text(value.get('url'), f'sources[{index}].url', limit=500)
    parts = urlsplit(url)
    if parts.scheme != 'https' or not parts.hostname:
        raise NeedError(f'sources[{index}].url 必须是公开 https 地址')
    if parts.query or parts.fragment or parts.username or parts.password:
        raise NeedError(f'sources[{index}].url 不允许参数、片段或用户信息')
    title = _text(value.get('title'), f'sources[{index}].title', limit=MAX_SOURCE_TITLE)
    digest = value.get('digest')
    if not isinstance(digest, str) or not _DIGEST_RE.match(digest):
        raise NeedError(f'sources[{index}].digest 必须是 64 位十六进制')
    captured = _text(value.get('captured_at'), f'sources[{index}].captured_at', limit=40)
    try:
        date.fromisoformat(captured[:10])
    except ValueError as exc:
        raise NeedError(f'sources[{index}].captured_at 需以 YYYY-MM-DD 开头') from exc
    return {'url': url, 'title': title, 'digest': digest, 'captured_at': captured}


@dataclass(frozen=True)
class NeedObservation:
    """一条公开可见的玩家需求线索（不是代表性样本）。"""

    need_id: str
    category: str
    statement: str
    audience_hint: str
    evidence_type: str
    channel: str
    sources: tuple[dict[str, str], ...]
    observed_at: str
    limitations: tuple[str, ...]
    prevalence_claim: bool
    review_date: str
    notes: str = ''

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if not isinstance(self.need_id, str) or not _ID_RE.match(self.need_id):
            raise NeedError(f'need_id 需形如 TAP-NEED-001：{self.need_id!r}')
        if self.category not in CATEGORIES:
            raise NeedError(f'未知 category：{self.category!r}')
        if self.evidence_type not in EVIDENCE_TYPES:
            raise NeedError(f'未知 evidence_type：{self.evidence_type!r}')
        if self.channel not in CHANNELS:
            raise NeedError(f'未知 channel：{self.channel!r}')
        _text(self.statement, 'statement', limit=MAX_STATEMENT)
        _text(self.audience_hint, 'audience_hint', limit=MAX_AUDIENCE,
              allow_empty=True)
        if not isinstance(self.sources, tuple) or not self.sources:
            raise NeedError('sources 必须是非空元组')
        for index, source in enumerate(self.sources):
            _source(source, index)
        _date(self.observed_at, 'observed_at')
        if not isinstance(self.limitations, tuple) or not self.limitations:
            raise NeedError('limitations 至少写一条（渠道偏差/样本偏差）')
        if len(self.limitations) > MAX_LIMITATIONS:
            raise NeedError(f'limitations 最多 {MAX_LIMITATIONS} 条')
        for index, item in enumerate(self.limitations):
            _text(item, f'limitations[{index}]', limit=MAX_LIMITATION)
        if self.prevalence_claim is not False:
            raise NeedError('单条观察不能声明普遍性（prevalence_claim 必须为 False）')
        _date(self.review_date, 'review_date')
        _text(self.notes, 'notes', limit=MAX_NOTES, allow_empty=True)

    def as_dict(self) -> dict[str, Any]:
        return {
            'schema': NEED_SCHEMA_VERSION,
            'need_id': self.need_id,
            'category': self.category,
            'statement': self.statement,
            'audience_hint': self.audience_hint,
            'evidence_type': self.evidence_type,
            'channel': self.channel,
            'sources': [dict(item) for item in self.sources],
            'observed_at': self.observed_at,
            'limitations': list(self.limitations),
            'prevalence_claim': self.prevalence_claim,
            'review_date': self.review_date,
            'notes': self.notes,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> 'NeedObservation':
        if not isinstance(data, dict):
            raise NeedError('需求观察必须是 JSON 对象')
        allowed = {'schema', 'need_id', 'category', 'statement', 'audience_hint',
                   'evidence_type', 'channel', 'sources', 'observed_at',
                   'limitations', 'prevalence_claim', 'review_date', 'notes'}
        unknown = set(data) - allowed
        if unknown:
            raise NeedError(f'未知字段：{sorted(unknown)}')
        if data.get('schema') not in (None, NEED_SCHEMA_VERSION):
            raise NeedError(f'未知 schema：{data.get("schema")!r}')
        return cls(
            need_id=data.get('need_id', ''),
            category=data.get('category', ''),
            statement=data.get('statement', ''),
            audience_hint=data.get('audience_hint', ''),
            evidence_type=data.get('evidence_type', ''),
            channel=data.get('channel', ''),
            sources=tuple(data.get('sources') or ()),
            observed_at=data.get('observed_at', ''),
            limitations=tuple(data.get('limitations') or ()),
            prevalence_claim=data.get('prevalence_claim'),
            review_date=data.get('review_date', ''),
            notes=data.get('notes', ''),
        )


def validate_needs(items: Iterable[NeedObservation]) -> dict[str, Any]:
    seen: set[str] = set()
    counts: dict[str, Any] = {'total': 0, 'by_category': {}, 'by_channel': {},
                              'by_evidence_type': {}}
    for item in items:
        if not isinstance(item, NeedObservation):
            raise NeedError('需求库里混入了非 NeedObservation 对象')
        if item.need_id in seen:
            raise NeedError(f'need_id 重复：{item.need_id}')
        seen.add(item.need_id)
        counts['total'] += 1
        for key, bucket in (('category', 'by_category'), ('channel', 'by_channel'),
                            ('evidence_type', 'by_evidence_type')):
            value = getattr(item, key)
            counts[bucket][value] = counts[bucket].get(value, 0) + 1
    return counts


def parse_needs(text: str, *, source: str = '<memory>') -> tuple[NeedObservation, ...]:
    items: list[NeedObservation] = []
    for number, line in enumerate(str(text).splitlines(), start=1):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except ValueError as exc:
            raise NeedError(f'{source} 第 {number} 行不是 JSON：{exc}') from exc
        try:
            items.append(NeedObservation.from_dict(payload))
        except NeedError as exc:
            raise NeedError(f'{source} 第 {number} 行不合法：{exc}') from exc
    validate_needs(items)
    return tuple(items)


def load_needs(path: str | Path) -> tuple[NeedObservation, ...]:
    path = Path(path)
    if not path.is_file():
        raise NeedError(f'需求库文件不存在：{path}')
    return parse_needs(path.read_text(encoding='utf-8'), source=str(path))


def save_needs(path: str | Path, items: Sequence[NeedObservation]) -> Path:
    validate_needs(items)
    lines = [json.dumps(item.as_dict(), ensure_ascii=False, sort_keys=True)
             for item in items]
    path = Path(path)
    atomic_write_text(path, '\n'.join(lines) + ('\n' if lines else ''))
    return path


def describe_needs(items: Iterable[NeedObservation]) -> dict[str, Any]:
    counts = validate_needs(items)
    return {'schema': 'taptap-player-need-summary-v0.1', **counts}


__all__ = ['CATEGORIES', 'CHANNELS', 'EVIDENCE_TYPES', 'NEED_SCHEMA_VERSION',
           'NeedError', 'NeedObservation', 'describe_needs', 'load_needs',
           'parse_needs', 'save_needs', 'validate_needs']
