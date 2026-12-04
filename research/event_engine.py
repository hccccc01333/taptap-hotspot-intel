"""事件与时间引擎：实体抽取、同事件候选合并、实体消歧与冲突候选。

本模块补的是 :mod:`research.multisource` 与 :mod:`research.cross_platform`
之间缺失的一层：

- :mod:`research.multisource` 做**句面级**印证与数字/日期对照（字面完全相同才算
  同一句面），它不是实体级、也不是语义级；
- :mod:`research.cross_platform` 定义观察契约并给出时间线/阶段候选；
- :mod:`research.lifecycle` 回答「旧引文是否仍可见」；
- :mod:`research.games` 维护游戏名种子词典；
- 本模块回答四个确定性问题：

1. 文本里能确定地抽出哪些**实体**（游戏名、平台、版本号、日期），各自 span 是
   多少？词典/书名号之外一律不猜。
2. 多条观察之间，哪些是 ``same_event``、哪些只是 ``related``、哪些
   ``unrelated``？依据是「实体集合重叠 + 时间窗 + 标题相似」。
3. 同一游戏的不同写法（全角、空格、简称、英文名）怎样归一？不同游戏绝不合并。
4. 同一事件内，同一「主谓骨架」下的日期/数字/版本值是否不一致？输出
   ``conflicts`` 与 ``uncertain``，**只作人工核对候选，不是事实判决**。

边界（必须与结论一起阅读）：

- 规则法，不是语义模型：没有向量、没有模型调用、没有同义词推断；
- ``same_event`` 是候选分组，不是「确认同一事件」；
- 冲突/不确定项只是「同一骨架下值不同」的线索，不裁决哪一侧正确，也不宣称真值；
- 不联网、不读写既有 research/business_knowledge/scripts/docs 文件；
- 输出不含时间戳：同一输入得到逐字节相同的 ``as_dict()``（确定性）。

输入既支持扁平观察字典::

    {"url": "...", "title": "...", "body": "...",
     "published_at": "2026-10-20T10:00:00+08:00", "platform": "media"}

也支持 research 事件包里的 ``evidence.json``（读取 ``event`` / ``article``）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from acquisition.model import DATE_RE
from context.file_io import atomic_write_json, atomic_write_text

from .cross_platform import CrossPlatformError, normalize_platform, platform_of_url
from .games import SEED_GAMES
from .multisource import compress_whitespace, extract_sentences, sentence_key

#: 输出 schema；结构变化必须换版本号。
SCHEMA = 'research-event-engine-v0.1'
#: 实体类别（冻结枚举）。
ENTITY_KINDS = ('game', 'platform', 'version', 'date')
#: 关系三档（冻结枚举）；不要用 ``same_event`` 表达「已确认真实事件」。
RELATIONS = ('same_event', 'related', 'unrelated')
#: 同一事件的时间窗（小时，含边界）。
SAME_EVENT_WINDOW_HOURS = 72.0
#: 相关事件的时间窗（小时，含边界）；超出即 unrelated。
RELATED_WINDOW_HOURS = 336.0
#: 标题相似度阈值：达到才可能 same_event。
SAME_EVENT_TITLE_SIMILARITY = 0.5
#: 标题相似度阈值：达到才可能 related。
RELATED_TITLE_SIMILARITY = 0.3
#: 两边都有游戏实体时，游戏集合 Jaccard 的最低值。
SAME_EVENT_GAME_OVERLAP = 0.5
#: 聚合实体重合度阈值。
SAME_EVENT_ENTITY_SCORE = 0.4
RELATED_ENTITY_SCORE = 0.2
#: 任一边没有游戏实体时，same_event 需要更高的标题相似度。
SAME_EVENT_NO_GAME_TITLE_SIMILARITY = 0.85
#: 发布时间缺失时，same_event 需要更强的标题/实体证据。
UNKNOWN_TIME_TITLE_SIMILARITY = 0.75
#: 分句最短字符数；与 :mod:`research.multisource` 的默认口径一致。
MIN_SENTENCE_CHARS = 10
#: 冲突候选的统一提醒语；下游展示不得删掉这句话。
CONFLICT_NOTE = '这是待人工核对的候选，不是事实判决；不判断哪一侧正确。'
#: 观察标题长度上限，与 :mod:`research.cross_platform` 保持一致。
MAX_TITLE_CHARS = 400
#: 正文长度上限（防御异常输入）；真实证据正文远低于该值。
MAX_BODY_CHARS = 500_000
#: 无时区发布时间按东八区解释，只用于时间窗比较，并保留原值。
DEFAULT_UTC_OFFSET = timedelta(hours=8)
#: 辅助词典：种子词典之外、本仓库真实事件里出现过的游戏名。
#: 只收能确认是游戏名的写法；角色名、梗、短到易误命中的别名不收。
EXTRA_GAMES: tuple[dict[str, tuple[str, ...]], ...] = (
    {'canonical': '明日方舟', 'aliases': ('明日方舟', 'Arknights', '舟游')},
)

#: 平台别名 → 规范名。只做同义归一；未知写法不猜。
PLATFORM_ALIASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('Switch 2', ('Switch 2', 'Switch2', 'NS2', 'Nintendo Switch 2')),
    ('Switch', ('Nintendo Switch', 'Switch', 'NS')),
    ('Steam', ('Steam', 'Steam Deck')),
    ('PS5', ('PlayStation 5', 'PlayStation5', 'PS5', '索尼PS5')),
    ('PS4', ('PlayStation 4', 'PlayStation4', 'PS4', '索尼PS4')),
    ('Xbox', ('Xbox Series X|S', 'Xbox Series', 'Xbox')),
    ('macOS', ('macOS', 'Mac OS', 'Mac')),
    ('iOS', ('iOS', 'iPhone', 'iPad', 'App Store')),
    ('安卓', ('Android', '安卓')),
    ('PC', ('Windows', 'PC', '个人电脑', '电脑')),
)

_LIMITATIONS = (
    ('规则法不是语义模型：实体靠词典/书名号/正则，同事件靠集合重叠、时间窗与标题相似度，'
     '不推断同义句、因果或真实世界指称。'),
    'same_event/related/unrelated 都是候选分组；把 same_event 当成「已确认同一事件」是误用。',
    ('conflicts/uncertain 只表示同一主谓骨架下日期/数字/版本值不一致，不裁决哪一侧正确，'
     '也不宣称任何一侧为真。'),
    ('不同游戏不合并，但同一游戏也可能有多个事件（第 12 赛季 vs 第 13 赛季）；'
     '标题数字骨架不一致时会被降级为 related，仍可能漏判。'),
    ('实体 span 基于逐字符 NFKC 归一化映射；组合字符或跨字符归一化可能让 span 覆盖多个原字符，'
     '但不会指向原文之外。'),
    '游戏名词典是人工资产，会过时；未收录的游戏只在《》里识别，正文裸写会漏。',
    ('正文实体清单包含侧栏、推荐位和导航里的游戏名（真实页面常见）；'
     '分组只使用标题实体，标题没有时才退到正文，输出仍完整列出这些实体。'),
    '平台只识别显式写法（PC/iOS/安卓/Steam/Switch/PS5…）；「手机」「主机」等泛称不猜。',
    '日期/版本/数字抽取是正则启发式；中文数字（「十月」）、区间、单位差异可能漏抽或误抽。',
    ('冲突比较只使用分句后 ≥10 字符的句子（与 multisource 分句口径一致）；'
     '单独的日期行、导航行和短句不参与。'),
    '冲突只在 same_event 分组内部比较；related/unrelated 分组之间的值差异不报。',
    ('同一 URL 的多次观察可能只是页面快照，本模块不判断来源独立性；'
     '跨来源印证也不能等同于事实为真。'),
)

_NOTES = (
    '实体类别为 game/platform/version/date；span 是原文（title 或 body）中的左闭右开区间。',
    ('同事件判定顺序：先排除不同游戏与超出相关时间窗，再看标题/实体/时间是否达到 same_event，'
     '否则按信号强弱落到 related 或 unrelated；每条关系都带 reasons。'),
    ('冲突检测只比较同一 same_event 分组内、同一「主谓骨架」下的日期/数字/版本值；'
     '骨架相同的判定是词面归一（NFKC、去空白/标点、大小写折叠），不是语义等价。'),
    CONFLICT_NOTE,
    '输出不含时间戳与随机数：同一输入（顺序相同）得到相同 JSON。',
)

#: 句面骨架的占位符。
_PLACEHOLDERS = {'date': '#D#', 'version': '#V#', 'number': '#N#'}
_QUOTED_GAME_RE = re.compile(r'《([^《》\r\n]{1,60})》')
#: 版本号：有 v/ver/version/版本/版本号 前缀，或有「版本」后缀，且至少一个小数点。
_VERSION_RE = re.compile(
    r'(?:(?<![A-Za-z0-9])(?:version|ver\.?|v)\s*|(?:版本号|版本)\s*[:：]?\s*)'
    r'(?P<numeric1>\d+(?:\.\d+){1,3})'
    r'|(?P<numeric2>\d+(?:\.\d+){1,3})\s*版本',
    re.IGNORECASE,
)
#: 数字：优先时间、千分位、小数与百分号，避免把 19:30 拆成两个数字。
_NUMBER_RE = re.compile(
    r'\d{1,2}:\d{2}(?::\d{2})?'
    r'|\d{1,3}(?:,\d{3})+(?:\.\d+)?%?'
    r'|\d+(?:\.\d+)?%?'
)
_ASCII_ALIAS_RE = re.compile(r'[A-Za-z0-9 .+_\-]+')
_DATE_FULL_CN_RE = re.compile(r'((?:19|20)\d{2})年(\d{1,2})月(\d{1,2})日')
_DATE_FULL_SEP_RE = re.compile(r'((?:19|20)\d{2})[-/.](\d{1,2})[-/.](\d{1,2})')
_DATE_PARTIAL_RE = re.compile(r'(\d{1,2})月(\d{1,2})日')


class EventEngineError(ValueError):
    """输入、阈值或输出契约不合法。"""


def _require_number(value: Any, field: str, *, minimum: float = 0.0,
                    maximum: float | None = None) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise EventEngineError(f'{field} 必须是数字')
    number = float(value)
    if number < minimum:
        raise EventEngineError(f'{field} 不能小于 {minimum:g}')
    if maximum is not None and number > maximum:
        raise EventEngineError(f'{field} 不能大于 {maximum:g}')
    return number


@dataclass(frozen=True)
class Thresholds:
    """集中管理的阈值；测试可以传入自定义值验证边界，不改模块常量。"""

    same_event_window_hours: float = SAME_EVENT_WINDOW_HOURS
    related_window_hours: float = RELATED_WINDOW_HOURS
    same_event_title_similarity: float = SAME_EVENT_TITLE_SIMILARITY
    related_title_similarity: float = RELATED_TITLE_SIMILARITY
    same_event_game_overlap: float = SAME_EVENT_GAME_OVERLAP
    same_event_entity_score: float = SAME_EVENT_ENTITY_SCORE
    related_entity_score: float = RELATED_ENTITY_SCORE
    same_event_no_game_title_similarity: float = SAME_EVENT_NO_GAME_TITLE_SIMILARITY
    unknown_time_title_similarity: float = UNKNOWN_TIME_TITLE_SIMILARITY

    def __post_init__(self) -> None:
        same_window = _require_number(self.same_event_window_hours,
                                      'same_event_window_hours')
        related_window = _require_number(self.related_window_hours,
                                         'related_window_hours')
        if same_window <= 0:
            raise EventEngineError('same_event_window_hours 必须大于 0')
        if related_window < same_window:
            raise EventEngineError('related_window_hours 不能小于 same_event_window_hours')
        for field in ('same_event_title_similarity', 'related_title_similarity',
                      'same_event_game_overlap', 'same_event_entity_score',
                      'related_entity_score', 'same_event_no_game_title_similarity',
                      'unknown_time_title_similarity'):
            _require_number(getattr(self, field), field, maximum=1.0)
        if self.related_title_similarity > self.same_event_title_similarity:
            raise EventEngineError('related_title_similarity 不能大于 same_event_title_similarity')

    def as_dict(self) -> dict[str, float]:
        return {
            'same_event_window_hours': float(self.same_event_window_hours),
            'related_window_hours': float(self.related_window_hours),
            'same_event_title_similarity': float(self.same_event_title_similarity),
            'related_title_similarity': float(self.related_title_similarity),
            'same_event_game_overlap': float(self.same_event_game_overlap),
            'same_event_entity_score': float(self.same_event_entity_score),
            'related_entity_score': float(self.related_entity_score),
            'same_event_no_game_title_similarity': float(
                self.same_event_no_game_title_similarity),
            'unknown_time_title_similarity': float(self.unknown_time_title_similarity),
        }


DEFAULT_THRESHOLDS = Thresholds()


# --------------------------------------------------------------------- 实体抽取
@dataclass(frozen=True)
class Entity:
    """文本中的一个实体；``start``/``end`` 是 ``field`` 原文中的左闭右开区间。"""

    kind: str
    text: str
    canonical: str
    key: str
    start: int
    end: int
    field: str = 'body'
    precision: str = ''
    known: bool = True

    def __post_init__(self) -> None:
        if self.kind not in ENTITY_KINDS:
            raise EventEngineError(f'未知实体类别: {self.kind!r}')
        if self.start < 0 or self.end < self.start:
            raise EventEngineError(f'实体 span 不合法: {self.start}-{self.end}')

    def as_dict(self) -> dict[str, object]:
        return {
            'kind': self.kind,
            'text': self.text,
            'canonical': self.canonical,
            'key': self.key,
            'start': self.start,
            'end': self.end,
            'field': self.field,
            'precision': self.precision,
            'known': self.known,
        }


def normalize_game_key(value: Any) -> str:
    """游戏名归一键：NFKC、去书名号/全部空白、大小写折叠。

    只做确定性的字面归一；不做同义词、简称或语言翻译（简称靠别名表）。
    """
    text = unicodedata.normalize('NFKC', str(value or ''))
    text = text.replace('《', '').replace('》', '')
    text = ''.join(char for char in text if not char.isspace())
    return text.casefold()


def _clean_game_display(value: str) -> str:
    text = unicodedata.normalize('NFKC', str(value or '')).strip()
    return compress_whitespace(text.replace('《', '').replace('》', ''))


def _alias_pattern(alias: str) -> re.Pattern[str]:
    """把别名编译成允许字符间空白的正则；Latin 大小写不敏感。"""
    chars = [char for char in alias if not char.isspace()]
    body = r'\s*'.join(re.escape(char) for char in chars)
    return re.compile(body, re.IGNORECASE)


def _build_game_index() -> tuple[tuple[tuple[str, str, str], ...], dict[str, str]]:
    pairs: list[tuple[str, str, str]] = []
    known: dict[str, str] = {}
    seen: set[tuple[str, str]] = set()
    for entry in tuple(SEED_GAMES) + tuple(EXTRA_GAMES):
        canonical = str(entry['canonical'])
        canonical_key = normalize_game_key(canonical)
        known.setdefault(canonical_key, canonical)
        aliases = tuple(entry.get('aliases') or ()) + (canonical,)
        for alias in aliases:
            alias_key = normalize_game_key(alias)
            if len(alias_key) < 3:
                continue
            known.setdefault(alias_key, canonical)
            marker = (alias_key, canonical_key)
            if marker in seen:
                continue
            seen.add(marker)
            pairs.append((str(alias), canonical, canonical_key))
    # 最长别名优先，避免「终末地」抢先匹配「明日方舟：终末地」。
    pairs.sort(key=lambda item: (-len(normalize_game_key(item[0])), item[2], item[1]))
    return tuple(pairs), known


_GAME_ALIASES, _KNOWN_GAME_BY_KEY = _build_game_index()
_PLATFORM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (canonical, re.compile(
        (r'(?<![A-Za-z0-9])' + re.escape(alias) + r'(?![A-Za-z0-9])')
        if _ASCII_ALIAS_RE.fullmatch(alias) else re.escape(alias),
        re.IGNORECASE))
    for canonical, aliases in PLATFORM_ALIASES
    for alias in aliases
)


def normalize_game_name(value: Any) -> str:
    """把已知写法归一到规范名；未知写法只做字面清理，不做猜测。"""
    display = _clean_game_display(str(value or ''))
    key = normalize_game_key(display)
    if not key:
        return ''
    return _KNOWN_GAME_BY_KEY.get(key, display)


def _normalize_with_map(text: str) -> tuple[str, list[int]]:
    """逐字符 NFKC，并记录每个归一化字符来自哪个原字符下标。

    逐字符而不是整串归一化，是为了让 span 始终能映射回原文；代价是跨字符组合
    （重音等）不会被合成，本模块的场景（中文/全角/平台名）不需要。
    """
    chars: list[str] = []
    origins: list[int] = []
    for index, char in enumerate(text):
        normalized = unicodedata.normalize('NFKC', char)
        for item in normalized:
            chars.append(item)
            origins.append(index)
    return ''.join(chars), origins


def _span(start: int, end: int, origins: Sequence[int], text_length: int) -> tuple[int, int]:
    if start >= end or start >= len(origins):
        return 0, 0
    first = origins[start]
    last = origins[min(end, len(origins)) - 1] + 1
    return max(0, first), min(text_length, last)


def _date_atom(raw: str) -> tuple[str, str] | None:
    """日期 → (规范值, 精度)；非法日历日返回 None（不猜）。"""
    compact = re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(raw or '')))
    match = _DATE_FULL_CN_RE.fullmatch(compact)
    if match is None:
        match = _DATE_FULL_SEP_RE.fullmatch(compact)
        if match is not None:
            year, month, day = (int(match.group(1)), int(match.group(2)),
                                int(match.group(3)))
        else:
            partial = _DATE_PARTIAL_RE.fullmatch(compact)
            if partial is None:
                return None
            month, day = int(partial.group(1)), int(partial.group(2))
            try:
                date(2000, month, day)
            except ValueError:
                return None
            return f'{month:02d}-{day:02d}', 'month_day'
    else:
        year, month, day = (int(match.group(1)), int(match.group(2)),
                            int(match.group(3)))
    try:
        date(year, month, day)
    except ValueError:
        return None
    return f'{year:04d}-{month:02d}-{day:02d}', 'day'


def _version_atom(raw: str) -> str | None:
    compact = re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(raw or '')))
    parts = compact.split('.')
    if len(parts) < 2 or any(not part.isdigit() for part in parts):
        return None
    return '.'.join(str(int(part)) for part in parts)


def _number_atom(raw: str) -> str:
    text = re.sub(r'\s+', '', unicodedata.normalize('NFKC', str(raw or '')))
    if ':' in text:
        return text
    percent = text.endswith('%')
    core = text[:-1] if percent else text
    core = core.replace(',', '')
    try:
        value = float(core)
    except ValueError:
        return text
    if value.is_integer():
        core = str(int(value))
    else:
        core = format(value, 'f').rstrip('0').rstrip('.')
    return core + ('%' if percent else '')


def _version_match(match: re.Match[str]) -> tuple[int, int, str] | None:
    for group in ('numeric1', 'numeric2'):
        value = match.group(group)
        if value:
            start, end = match.span(group)
            return start, end, value
    return None


@dataclass(frozen=True)
class _Match:
    start: int
    end: int
    kind: str
    text: str
    canonical: str
    key: str
    precision: str = ''
    known: bool = True
    priority: int = 1


def _collect_matches(text: str) -> list[_Match]:
    normalized, origins = _normalize_with_map(text)
    length = len(text)
    matches: list[_Match] = []

    def add(start: int, end: int, kind: str, canonical: str, key: str, *,
            precision: str = '', known: bool = True, priority: int = 1) -> None:
        original_start, original_end = _span(start, end, origins, length)
        if original_end <= original_start:
            return
        matches.append(_Match(original_start, original_end, kind,
                              text[original_start:original_end], canonical, key,
                              precision, known, priority))

    # 书名号游戏名：可识别未知游戏（不猜规范名，只做字面归一）。
    for match in _QUOTED_GAME_RE.finditer(normalized):
        inner = match.group(1)
        display = _clean_game_display(inner)
        key = normalize_game_key(display)
        if not key:
            continue
        canonical = _KNOWN_GAME_BY_KEY.get(key, display)
        known = key in _KNOWN_GAME_BY_KEY
        start, end = match.span(1)
        add(start, end, 'game', canonical, normalize_game_key(canonical), known=known,
            priority=3)

    # 已知游戏别名（含简称/英文名）；与书名号重叠时由优先级裁决。
    for alias, canonical, key in _GAME_ALIASES:
        for match in _alias_pattern(alias).finditer(normalized):
            add(match.start(), match.end(), 'game', canonical, key, priority=2)

    # 平台名。
    for canonical, pattern in _PLATFORM_PATTERNS:
        key = canonical.casefold()
        for match in pattern.finditer(normalized):
            add(match.start(), match.end(), 'platform', canonical, key, priority=3)

    # 版本号：只把数字部分作为实体 span；前缀/后缀保留在骨架文本里。
    for match in _VERSION_RE.finditer(normalized):
        version = _version_match(match)
        if version is None:
            continue
        start, end, raw = version
        canonical = _version_atom(raw)
        if canonical is None:
            continue
        add(start, end, 'version', canonical, canonical, precision='dotted', priority=4)

    # 日期：优先于版本/数字，避免把 2026-10-17 拆成多个数字。
    for match in DATE_RE.finditer(normalized):
        parsed = _date_atom(match.group(0))
        if parsed is None:
            continue
        canonical, precision = parsed
        add(match.start(), match.end(), 'date', canonical, canonical,
            precision=precision, priority=5)

    return matches


def _select_matches(matches: Sequence[_Match]) -> list[_Match]:
    ordered = sorted(matches, key=lambda item: (item.start, -item.priority,
                                                -(item.end - item.start), item.kind))
    selected: list[_Match] = []
    occupied: list[tuple[int, int]] = []
    for match in ordered:
        if any(not (match.end <= start or match.start >= end) for start, end in occupied):
            continue
        selected.append(match)
        occupied.append((match.start, match.end))
    selected.sort(key=lambda item: (item.start, item.end, item.kind))
    return selected


def extract_entities(text: Any, *, field: str = 'body') -> tuple[Entity, ...]:
    """从文本抽取实体；空文本返回空元组，未知写法不生成实体。

    ``field`` 只用于输出标注（``title`` / ``body``），必须与传入文本对应。
    """
    if not isinstance(text, str):
        raise EventEngineError(f'{field} 必须是字符串')
    if field not in ('title', 'body'):
        raise EventEngineError(f"field 必须是 'title' 或 'body'，得到 {field!r}")
    if not text:
        return ()
    selected = _select_matches(_collect_matches(text))
    entities = [Entity(kind=match.kind, text=match.text, canonical=match.canonical,
                       key=match.key, start=match.start, end=match.end, field=field,
                       precision=match.precision, known=match.known)
                for match in selected]
    return tuple(entities)


def title_similarity(left: Any, right: Any) -> float:
    """标题相似度：NFKC/去空白/去标点/大小写折叠后的字符序列相似度（0..1）。

    用 :func:`difflib.SequenceMatcher` 的确定性比值，不做分词或向量化。
    任一侧为空（清洗后）返回 0.0，不为「都没标题」编造相似度。
    """
    left_key = sentence_key(str(left or '')).casefold()
    right_key = sentence_key(str(right or '')).casefold()
    if not left_key or not right_key:
        return 0.0
    return SequenceMatcher(None, left_key, right_key, autojunk=False).ratio()


# --------------------------------------------------------------------- 观察契约
@dataclass(frozen=True)
class Observation:
    """一条已校验的观察；用 :func:`parse_observations` 构造。"""

    observation_id: str
    url: str
    host: str
    title: str
    body: str
    published_at: str
    platform: str
    title_entities: tuple[Entity, ...]
    body_entities: tuple[Entity, ...]

    @property
    def published_datetime(self) -> datetime | None:
        if not self.published_at:
            return None
        return datetime.fromisoformat(self.published_at)

    @property
    def entities(self) -> tuple[Entity, ...]:
        return self.title_entities + self.body_entities

    def grouping_entities(self, kind: str) -> tuple[Entity, ...]:
        """分组用实体：标题优先；标题没有该类实体时才退到正文。

        正文常含侧栏/推荐位，直接混入会把无关文章连起来；标题没有时才用正文兜底。
        """
        title_items = tuple(item for item in self.title_entities if item.kind == kind)
        if title_items:
            return title_items
        return tuple(item for item in self.body_entities if item.kind == kind)

    @property
    def body_sha256(self) -> str:
        return 'sha256:' + hashlib.sha256(self.body.encode('utf-8')).hexdigest()

    def as_dict(self) -> dict[str, object]:
        counts = {kind: 0 for kind in ENTITY_KINDS}
        for item in self.entities:
            counts[item.kind] += 1
        return {
            'observation_id': self.observation_id,
            'url': self.url,
            'host': self.host,
            'platform': self.platform,
            'title': self.title,
            'published_at': self.published_at,
            'body_chars': len(self.body),
            'body_sha256': self.body_sha256,
            'entity_counts': counts,
            'entities': [item.as_dict() for item in self.entities],
        }


def _text_field(record: Mapping[str, Any], field: str, *, allow_empty: bool = True,
                limit: int | None = None) -> str:
    value = record.get(field)
    if value is None:
        if allow_empty:
            return ''
        raise EventEngineError(f'{field} 不能为空')
    if not isinstance(value, str):
        raise EventEngineError(f'{field} 必须是字符串')
    text = compress_whitespace(value) if field == 'title' else value.replace('\r\n', '\n')
    if limit is not None and len(text) > limit:
        raise EventEngineError(f'{field} 超过 {limit} 个字符')
    if not allow_empty and not text.strip():
        raise EventEngineError(f'{field} 不能为空')
    return text


def _validate_url(value: Any) -> tuple[str, str]:
    if not isinstance(value, str):
        raise EventEngineError('url 必须是字符串')
    text = value.strip()
    if not text:
        raise EventEngineError('url 不能为空')
    if any(char.isspace() for char in text):
        raise EventEngineError(f'url 不能包含空白字符: {text!r}')
    try:
        parts = urlsplit(text)
        host = (parts.hostname or '').lower().rstrip('.')
        _ = parts.port
    except ValueError as exc:
        raise EventEngineError(f'url 无法解析: {text!r}') from exc
    if parts.scheme.lower() not in ('http', 'https'):
        raise EventEngineError(f'url 必须是 HTTP/HTTPS 地址: {text!r}')
    if not host:
        raise EventEngineError(f'url 缺少 host: {text!r}')
    if parts.username is not None or parts.password is not None:
        raise EventEngineError('url 不能携带用户名或密码')
    if host.startswith('www.'):
        host = host.removeprefix('www.')
    return text, host


def parse_published_at(value: Any) -> str:
    """解析 ISO-8601 日期/日期时间；无时区按 +08:00 解释，规范到秒。

    空串/None 表示未知，返回空串；非法值直接报错，不静默丢弃。
    """
    if value is None:
        return ''
    if not isinstance(value, str):
        raise EventEngineError('published_at 必须是字符串或 null')
    text = value.strip()
    if not text:
        return ''
    candidate = text[:-1] + '+00:00' if text.endswith(('Z', 'z')) else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise EventEngineError(
            f'published_at 不是 ISO-8601 时间（如 2026-10-20T10:00:00+08:00）: {text!r}'
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone(DEFAULT_UTC_OFFSET))
    return parsed.isoformat(timespec='seconds')


def _record_fields(record: Mapping[str, Any]) -> dict[str, Any]:
    """把扁平观察或事件包 evidence 统一成字段字典。"""
    event = record.get('event')
    article = record.get('article')
    if isinstance(event, Mapping) or isinstance(article, Mapping):
        event_map = event if isinstance(event, Mapping) else {}
        article_map = article if isinstance(article, Mapping) else {}
        url = article_map.get('url') or event_map.get('url')
        title = article_map.get('title') or event_map.get('title')
        body = article_map.get('body')
        published = (record.get('published_at') or event_map.get('published_at')
                     or article_map.get('published_at'))
        observation_id = record.get('observation_id') or event_map.get('event_id')
        platform = record.get('platform')
        if platform is None and url is not None:
            platform = platform_of_url(url)
        return {'url': url, 'title': title, 'body': body, 'published_at': published,
                'observation_id': observation_id, 'platform': platform}
    return {
        'url': record.get('url'),
        'title': record.get('title'),
        'body': record.get('body'),
        'published_at': record.get('published_at'),
        'observation_id': record.get('observation_id') or record.get('id'),
        'platform': record.get('platform'),
    }


def _build_observation(record: Mapping[str, Any], index: int) -> Observation:
    fields = _record_fields(record)
    url, host = _validate_url(fields['url'])
    title = _text_field(fields, 'title', limit=MAX_TITLE_CHARS)
    body = _text_field(fields, 'body', allow_empty=False, limit=MAX_BODY_CHARS)
    published = parse_published_at(fields['published_at'])
    platform_raw = fields['platform']
    if platform_raw is None or platform_raw == '':
        platform = platform_of_url(url)
    elif not isinstance(platform_raw, str):
        raise EventEngineError('platform 必须是字符串')
    else:
        try:
            platform = normalize_platform(platform_raw)
        except CrossPlatformError as exc:
            raise EventEngineError(str(exc)) from exc
    observation_id = fields['observation_id']
    if observation_id is None or observation_id == '':
        observation_id = f'obs_{index:03d}'
    if not isinstance(observation_id, str):
        raise EventEngineError('observation_id 必须是字符串')
    observation_id = observation_id.strip()
    if not observation_id:
        raise EventEngineError('observation_id 不能为空')
    return Observation(
        observation_id=observation_id,
        url=url,
        host=host,
        title=title,
        body=body,
        published_at=published,
        platform=platform,
        title_entities=extract_entities(title, field='title'),
        body_entities=extract_entities(body, field='body'),
    )


def parse_observations(records: Any) -> tuple[Observation, ...]:
    """把输入解析成观察序列；空输入/坏数据抛 :class:`EventEngineError`。

    支持：单条扁平字典、带 ``observations`` 列表的字典、事件包 evidence 字典、
    可迭代的上述对象，以及已经构造好的 :class:`Observation`。
    """
    if isinstance(records, Observation):
        return (records,)
    if isinstance(records, (str, bytes)):
        raise EventEngineError('observations 必须是观察序列，不是字符串/字节')
    if isinstance(records, Mapping):
        if 'observations' in records:
            records = records['observations']
        else:
            records = [records]
    try:
        items = list(records)
    except TypeError as exc:
        raise EventEngineError('observations 必须是可迭代的观察序列') from exc
    if not items:
        raise EventEngineError('至少需要 1 条 observation；空输入不生成结果')
    observations: list[Observation] = []
    seen: set[str] = set()
    for index, item in enumerate(items, start=1):
        if isinstance(item, Observation):
            observation = item
        elif isinstance(item, Mapping):
            observation = _build_observation(item, index)
        else:
            raise EventEngineError(f'第 {index} 条 observation 必须是映射或 Observation')
        if observation.observation_id in seen:
            raise EventEngineError(f'observation_id 重复: {observation.observation_id!r}')
        seen.add(observation.observation_id)
        observations.append(observation)
    return tuple(observations)


# --------------------------------------------------------------------- 关系判定
def _entity_map(observation: Observation, kind: str) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for item in observation.grouping_entities(kind):
        mapping.setdefault(item.key, item.canonical)
    return mapping


def _overlap(left: Mapping[str, str], right: Mapping[str, str]) -> tuple[float, list[str]]:
    left_keys, right_keys = set(left), set(right)
    union = left_keys | right_keys
    if not union:
        return 0.0, []
    shared = sorted(left_keys & right_keys)
    return len(shared) / len(union), shared


def _time_delta_hours(left: Observation, right: Observation) -> float | None:
    left_dt, right_dt = left.published_datetime, right.published_datetime
    if left_dt is None or right_dt is None:
        return None
    return abs((left_dt - right_dt).total_seconds()) / 3600.0


@dataclass(frozen=True)
class Relation:
    left_id: str
    right_id: str
    relation: str
    reasons: tuple[str, ...]
    scores: dict[str, Any]

    def __post_init__(self) -> None:
        if self.relation not in RELATIONS:
            raise EventEngineError(f'未知关系: {self.relation!r}')

    def as_dict(self) -> dict[str, object]:
        return {'left': self.left_id, 'right': self.right_id,
                'relation': self.relation, 'reasons': list(self.reasons),
                'scores': self.scores}


def _title_conflict_reasons(left: Observation, right: Observation) -> list[str]:
    """标题骨架相同但原子值不一致时，禁止判 same_event。

    只比较骨架相同的标题：骨架不同说明措辞不同，交给标题相似度处理。
    """
    left_profile = _atom_profile(left.title)
    right_profile = _atom_profile(right.title)
    if not left_profile.atoms or not right_profile.atoms:
        return []
    if left_profile.skeleton != right_profile.skeleton:
        return []
    if len(left_profile.atoms) != len(right_profile.atoms):
        return []
    reasons: list[str] = []
    for index, (left_atom, right_atom) in enumerate(zip(left_profile.atoms,
                                                        right_profile.atoms)):
        if left_atom.kind != right_atom.kind:
            continue
        state, detail = _compare_position(
            left_atom.kind,
            {left_atom.canonical: left_atom.precision},
            {right_atom.canonical: right_atom.precision},
        )
        if state == 'conflict':
            reasons.append(f'标题第 {index + 1} 个原子不一致（{detail}），不判 same_event')
    return reasons


def _classify(left: Observation, right: Observation,
              thresholds: Thresholds) -> Relation:
    left_games = _entity_map(left, 'game')
    right_games = _entity_map(right, 'game')
    left_platforms = _entity_map(left, 'platform')
    right_platforms = _entity_map(right, 'platform')
    left_versions = _entity_map(left, 'version')
    right_versions = _entity_map(right, 'version')

    game_overlap, shared_game_keys = _overlap(left_games, right_games)
    platform_overlap, _ = _overlap(left_platforms, right_platforms)
    version_overlap, _ = _overlap(left_versions, right_versions)
    weighted: list[tuple[float, float]] = []
    if left_games or right_games:
        weighted.append((3.0, game_overlap))
    if left_platforms or right_platforms:
        weighted.append((1.0, platform_overlap))
    if left_versions or right_versions:
        weighted.append((1.0, version_overlap))
    entity_score = (sum(weight * score for weight, score in weighted)
                    / sum(weight for weight, _ in weighted)) if weighted else 0.0

    similarity = title_similarity(left.title, right.title)
    delta = _time_delta_hours(left, right)
    if delta is None:
        time_window = 'unknown'
    elif delta <= thresholds.same_event_window_hours:
        time_window = 'same'
    elif delta <= thresholds.related_window_hours:
        time_window = 'related'
    else:
        time_window = 'beyond'

    shared_games = sorted({left_games[key] for key in shared_game_keys})
    scores: dict[str, Any] = {
        'game_overlap': round(game_overlap, 6),
        'platform_overlap': round(platform_overlap, 6),
        'version_overlap': round(version_overlap, 6),
        'entity_score': round(entity_score, 6),
        'title_similarity': round(similarity, 6),
        'time_delta_hours': None if delta is None else round(delta, 6),
        'time_window': time_window,
    }

    both_games = bool(left_games) and bool(right_games)
    one_game = bool(left_games) != bool(right_games)

    # 硬否决 1：两边游戏实体不相交 → 不同游戏不合并，也不进入 related。
    if both_games and not shared_game_keys:
        left_names = sorted(set(left_games.values()))
        right_names = sorted(set(right_games.values()))
        return Relation(left.observation_id, right.observation_id, 'unrelated',
                        ((f'游戏实体不相交：{left_names} vs {right_names}；'
                          '不同游戏不合并。'),), scores)

    # 硬否决 2：超出相关时间窗。
    if delta is not None and delta > thresholds.related_window_hours:
        return Relation(
            left.observation_id, right.observation_id, 'unrelated',
            ((f'发布时间相差 {delta:.3f} 小时，超过相关时间窗 '
              f'{thresholds.related_window_hours:g} 小时。'),),
            scores)

    same_reasons: list[str] = []
    same_blockers: list[str] = []

    if both_games:
        if game_overlap < thresholds.same_event_game_overlap:
            same_blockers.append(
                f'游戏集合重叠 {game_overlap:.3f} < {thresholds.same_event_game_overlap:g}')
        else:
            same_reasons.append(
                f'共同游戏实体 {shared_games}（Jaccard {game_overlap:.3f}）')
    elif one_game:
        same_reasons.append('仅一侧有游戏实体，same_event 需要更强的标题证据')
    else:
        same_reasons.append('两侧均无游戏实体，same_event 只依赖标题与时间')

    required_title = (thresholds.same_event_title_similarity if both_games
                      else thresholds.same_event_no_game_title_similarity)
    if similarity < required_title:
        same_blockers.append(
            f'标题相似度 {similarity:.3f} < {required_title:g}')
    else:
        same_reasons.append(f'标题相似度 {similarity:.3f} ≥ {required_title:g}')

    if delta is None:
        strong = ((both_games and game_overlap >= 1.0
                   and similarity >= thresholds.unknown_time_title_similarity)
                  or similarity >= 0.95)
        if not strong:
            same_blockers.append('缺少发布时间，且标题/实体证据不足以在未知时间下判 same_event')
        else:
            same_reasons.append('发布时间缺失，但标题/实体证据足够强')
    elif delta > thresholds.same_event_window_hours:
        same_blockers.append(
            f'发布时间相差 {delta:.3f} 小时 > {thresholds.same_event_window_hours:g} 小时')
    else:
        same_reasons.append(
            f'发布时间相差 {delta:.3f} 小时 ≤ {thresholds.same_event_window_hours:g} 小时')

    if entity_score < thresholds.same_event_entity_score and both_games:
        same_blockers.append(
            f'实体重合度 {entity_score:.3f} < {thresholds.same_event_entity_score:g}')
    title_conflicts = _title_conflict_reasons(left, right)
    same_blockers.extend(title_conflicts)

    if not same_blockers:
        return Relation(left.observation_id, right.observation_id, 'same_event',
                        tuple(same_reasons), scores)

    related_signals: list[str] = []
    if shared_game_keys:
        related_signals.append(f'共同游戏实体 {shared_games}')
    if similarity >= thresholds.related_title_similarity:
        related_signals.append(
            f'标题相似度 {similarity:.3f} ≥ {thresholds.related_title_similarity:g}')
    if entity_score >= thresholds.related_entity_score:
        related_signals.append(
            f'实体重合度 {entity_score:.3f} ≥ {thresholds.related_entity_score:g}')

    if related_signals:
        return Relation(
            left.observation_id, right.observation_id, 'related',
            ('未达 same_event：' + '；'.join(same_blockers) + '。',
             '相关信号：' + '；'.join(related_signals) + '。'),
            scores)

    return Relation(
        left.observation_id, right.observation_id, 'unrelated',
        ('未达 same_event：' + '；'.join(same_blockers) + '。',
         f'没有相关信号（标题相似度 {similarity:.3f}，实体重合度 {entity_score:.3f}）。'),
        scores)


# --------------------------------------------------------------------- 分组
@dataclass(frozen=True)
class EventGroup:
    event_id: str
    observation_ids: tuple[str, ...]
    games: tuple[str, ...]
    platforms: tuple[str, ...]
    versions: tuple[str, ...]
    shared_games: tuple[str, ...]
    published_span: tuple[str, str] | None
    unknown_time_count: int

    def as_dict(self) -> dict[str, object]:
        return {
            'event_id': self.event_id,
            'observation_ids': list(self.observation_ids),
            'size': len(self.observation_ids),
            'games': list(self.games),
            'platforms': list(self.platforms),
            'versions': list(self.versions),
            'shared_games': list(self.shared_games),
            'published_span': list(self.published_span) if self.published_span else None,
            'unknown_time_count': self.unknown_time_count,
        }


def _group_entity_values(observations: Sequence[Observation], kind: str
                         ) -> tuple[tuple[str, ...], tuple[str, ...]]:
    per_observation = [set(_entity_map(item, kind).values()) for item in observations]
    union = sorted({value for values in per_observation for value in values})
    shared = (sorted(set.intersection(*per_observation))
              if len(per_observation) > 1 else [])
    return tuple(union), tuple(shared)


def _build_groups(observations: Sequence[Observation],
                  relations: Sequence[Relation]) -> tuple[EventGroup, ...]:
    parent = list(range(len(observations)))

    def find(node: int) -> int:
        while parent[node] != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    def union(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[max(left_root, right_root)] = min(left_root, right_root)

    index_of = {item.observation_id: index for index, item in enumerate(observations)}
    for relation in relations:
        if relation.relation != 'same_event':
            continue
        union(index_of[relation.left_id], index_of[relation.right_id])

    buckets: dict[int, list[int]] = {}
    for index in range(len(observations)):
        buckets.setdefault(find(index), []).append(index)

    def sort_key(indexes: list[int]) -> tuple[str, int]:
        published = [observations[index].published_at for index in indexes
                     if observations[index].published_at]
        return (min(published) if published else '\uffff', min(indexes))

    groups: list[EventGroup] = []
    for order, indexes in enumerate(sorted(buckets.values(), key=sort_key), start=1):
        members = [observations[index] for index in sorted(indexes)]
        games, shared_games = _group_entity_values(members, 'game')
        platforms, _ = _group_entity_values(members, 'platform')
        versions, _ = _group_entity_values(members, 'version')
        published = [item.published_at for item in members if item.published_at]
        groups.append(EventGroup(
            event_id=f'event_{order:03d}',
            observation_ids=tuple(item.observation_id for item in members),
            games=games,
            platforms=platforms,
            versions=versions,
            shared_games=shared_games,
            published_span=(min(published), max(published)) if published else None,
            unknown_time_count=sum(1 for item in members if not item.published_at),
        ))
    return tuple(groups)


# --------------------------------------------------------------------- 冲突检测
@dataclass(frozen=True)
class _Atom:
    kind: str
    raw: str
    canonical: str
    precision: str


@dataclass(frozen=True)
class _AtomProfile:
    skeleton: str
    atoms: tuple[_Atom, ...]


def _atom_profile(text: str) -> _AtomProfile:
    """一句话的主谓骨架：日期/版本/数字替换成占位符，其余做词面归一。"""
    if not text:
        return _AtomProfile('', ())
    normalized, origins = _normalize_with_map(text)
    length = len(text)
    candidates: list[tuple[int, int, int, str, str, str, str]] = []

    def add(start: int, end: int, kind: str, canonical: str, raw: str,
            precision: str, priority: int) -> None:
        original_start, original_end = _span(start, end, origins, length)
        if original_end <= original_start:
            return
        candidates.append((original_start, original_end, priority, kind, canonical,
                           raw, precision))

    for match in DATE_RE.finditer(normalized):
        parsed = _date_atom(match.group(0))
        if parsed is None:
            continue
        canonical, precision = parsed
        add(match.start(), match.end(), 'date', canonical, match.group(0), precision, 3)
    for match in _VERSION_RE.finditer(normalized):
        version = _version_match(match)
        if version is None:
            continue
        start, end, raw = version
        canonical = _version_atom(raw)
        if canonical is None:
            continue
        add(start, end, 'version', canonical, raw, 'dotted', 2)
    for match in _NUMBER_RE.finditer(normalized):
        add(match.start(), match.end(), 'number', _number_atom(match.group(0)),
            match.group(0), '', 1)

    ordered = sorted(candidates, key=lambda item: (item[0], -item[2],
                                                   -(item[1] - item[0])))
    selected: list[tuple[int, int, str, str, str, str]] = []
    occupied: list[tuple[int, int]] = []
    for start, end, _priority, kind, canonical, raw, precision in ordered:
        if any(not (end <= left or start >= right) for left, right in occupied):
            continue
        selected.append((start, end, kind, canonical, raw, precision))
        occupied.append((start, end))
    selected.sort(key=lambda item: item[0])

    pieces: list[str] = []
    atoms: list[_Atom] = []
    cursor = 0
    for start, end, kind, canonical, raw, precision in selected:
        pieces.append(sentence_key(text[cursor:start]).casefold())
        pieces.append(_PLACEHOLDERS[kind])
        atoms.append(_Atom(kind, text[start:end], canonical, precision))
        cursor = end
    pieces.append(sentence_key(text[cursor:]).casefold())
    return _AtomProfile(''.join(pieces), tuple(atoms))


def _parse_date_canonical(canonical: str) -> tuple[int, int, int | None]:
    pieces = canonical.split('-')
    if len(pieces) == 2:
        return int(pieces[0]), int(pieces[1]), None
    return int(pieces[1]), int(pieces[2]), int(pieces[0])


def _compare_position(kind: str, left: Mapping[str, str],
                      right: Mapping[str, str]) -> tuple[str, str]:
    """比较同一骨架位置上的值：same / conflict / uncertain。"""
    left_keys, right_keys = set(left), set(right)
    if not left_keys or not right_keys:
        return 'same', ''
    if left_keys == right_keys:
        return 'same', ''

    if kind == 'date':
        left_md = {_parse_date_canonical(item)[:2] for item in left_keys}
        right_md = {_parse_date_canonical(item)[:2] for item in right_keys}
        if not (left_md & right_md):
            return 'conflict', (f'日期不同：{sorted(left_keys)} vs {sorted(right_keys)}')
        left_full = all(left[item] == 'day' for item in left_keys)
        right_full = all(right[item] == 'day' for item in right_keys)
        if left_full and right_full:
            return 'conflict', f'日期不同：{sorted(left_keys)} vs {sorted(right_keys)}'
        return 'uncertain', (
            f'日期精度不同（月日 vs 完整日期）：{sorted(left_keys)} vs '
            f'{sorted(right_keys)}，不能直接比较年份')

    if kind == 'version':
        if any(item.startswith(other + '.') or other.startswith(item + '.')
               for item in left_keys for other in right_keys):
            return 'uncertain', (
                f'版本号位数不同，可能是省略写法：{sorted(left_keys)} vs '
                f'{sorted(right_keys)}')
        return 'conflict', f'版本号不同：{sorted(left_keys)} vs {sorted(right_keys)}'

    if left_keys & right_keys:
        return 'uncertain', (f'数字集合不完全相同但相交：{sorted(left_keys)} vs '
                             f'{sorted(right_keys)}')
    return 'conflict', f'数字不同：{sorted(left_keys)} vs {sorted(right_keys)}'


@dataclass(frozen=True)
class _SentenceRecord:
    observation_id: str
    url: str
    host: str
    platform: str
    title: str
    sentence: str
    skeleton: str
    atoms: tuple[_Atom, ...]


@dataclass(frozen=True)
class Conflict:
    conflict_id: str
    event_id: str
    kind: str
    skeleton: str
    positions: tuple[dict[str, Any], ...]
    sides: tuple[dict[str, Any], ...]
    note: str = CONFLICT_NOTE

    def as_dict(self) -> dict[str, object]:
        return {
            'conflict_id': self.conflict_id,
            'event_id': self.event_id,
            'kind': self.kind,
            'skeleton': self.skeleton,
            'positions': [dict(item) for item in self.positions],
            'sides': [dict(item) for item in self.sides],
            'note': self.note,
        }


@dataclass(frozen=True)
class Uncertain:
    uncertain_id: str
    event_id: str
    kind: str
    skeleton: str
    reason: str
    positions: tuple[dict[str, Any], ...]
    sides: tuple[dict[str, Any], ...]
    note: str = CONFLICT_NOTE

    def as_dict(self) -> dict[str, object]:
        return {
            'uncertain_id': self.uncertain_id,
            'event_id': self.event_id,
            'kind': self.kind,
            'skeleton': self.skeleton,
            'reason': self.reason,
            'positions': [dict(item) for item in self.positions],
            'sides': [dict(item) for item in self.sides],
            'note': self.note,
        }


def _sentence_records(observation: Observation) -> list[_SentenceRecord]:
    text = observation.title + '\n' + observation.body
    records: list[_SentenceRecord] = []
    for sentence in extract_sentences(text, min_chars=MIN_SENTENCE_CHARS):
        profile = _atom_profile(sentence)
        if not profile.atoms:
            continue
        records.append(_SentenceRecord(
            observation_id=observation.observation_id,
            url=observation.url,
            host=observation.host,
            platform=observation.platform,
            title=observation.title,
            sentence=sentence,
            skeleton=profile.skeleton,
            atoms=profile.atoms,
        ))
    return records


def _position_values(records: Sequence[_SentenceRecord], index: int) -> dict[str, Any]:
    kind = records[0].atoms[index].kind
    values: dict[str, dict[str, Any]] = {}
    for record in records:
        atom = record.atoms[index]
        entry = values.setdefault(atom.canonical, {
            'value': atom.canonical,
            'kind': atom.kind,
            'precision': atom.precision,
            'raw': set(),
            'observation_ids': set(),
        })
        entry['raw'].add(atom.raw)
        entry['observation_ids'].add(record.observation_id)
    position = {'index': index, 'kind': kind, 'values': []}
    for value in sorted(values.values(), key=lambda item: item['value']):
        position['values'].append({
            'value': value['value'],
            'kind': value['kind'],
            'precision': value['precision'],
            'raw': sorted(value['raw']),
            'observation_ids': sorted(value['observation_ids']),
        })
    return position


def _compare_side_pairs(records: Sequence[_SentenceRecord], index: int
                        ) -> tuple[list[str], list[str]]:
    by_observation: dict[str, dict[str, str]] = {}
    for record in records:
        atom = record.atoms[index]
        by_observation.setdefault(record.observation_id, {})[atom.canonical] = atom.precision
    observation_ids = sorted(by_observation)
    conflicts: list[str] = []
    uncertain: list[str] = []
    for left_index, left_id in enumerate(observation_ids):
        for right_id in observation_ids[left_index + 1:]:
            state, detail = _compare_position(records[0].atoms[index].kind,
                                              by_observation[left_id],
                                              by_observation[right_id])
            if state == 'conflict':
                conflicts.append(f'{left_id} vs {right_id}：{detail}')
            elif state == 'uncertain':
                uncertain.append(f'{left_id} vs {right_id}：{detail}')
    return conflicts, uncertain


def _sides_for(records: Sequence[_SentenceRecord]) -> tuple[dict[str, Any], ...]:
    sides: list[dict[str, Any]] = []
    by_observation: dict[str, list[_SentenceRecord]] = {}
    for record in records:
        by_observation.setdefault(record.observation_id, []).append(record)
    for observation_id in sorted(by_observation):
        items = by_observation[observation_id]
        first = items[0]
        sentences: list[str] = []
        for item in items:
            if item.sentence not in sentences:
                sentences.append(item.sentence)
        sides.append({
            'observation_id': observation_id,
            'url': first.url,
            'host': first.host,
            'platform': first.platform,
            'title': first.title,
            'sentences': sentences,
        })
    return tuple(sides)


def _detect_conflicts(groups: Sequence[EventGroup], observations: Sequence[Observation]
                      ) -> tuple[tuple[Conflict, ...], tuple[Uncertain, ...]]:
    by_id = {item.observation_id: item for item in observations}
    conflicts: list[Conflict] = []
    uncertain: list[Uncertain] = []
    for group in groups:
        if len(group.observation_ids) < 2:
            continue
        records: list[_SentenceRecord] = []
        for observation_id in group.observation_ids:
            records.extend(_sentence_records(by_id[observation_id]))
        by_skeleton: dict[str, list[_SentenceRecord]] = {}
        for record in records:
            by_skeleton.setdefault(record.skeleton, []).append(record)
        for skeleton in sorted(by_skeleton):
            items = by_skeleton[skeleton]
            observation_ids = {item.observation_id for item in items}
            if len(observation_ids) < 2:
                continue
            positions: list[dict[str, Any]] = []
            conflict_details: list[str] = []
            uncertain_details: list[str] = []
            conflicting_kinds: set[str] = set()
            for index in range(len(items[0].atoms)):
                position = _position_values(items, index)
                position_conflicts, position_uncertain = _compare_side_pairs(items, index)
                positions.append(position)
                if position_conflicts:
                    conflict_details.extend(position_conflicts)
                    conflicting_kinds.add(items[0].atoms[index].kind)
                elif position_uncertain:
                    uncertain_details.extend(position_uncertain)
            kind = ('mixed' if len(conflicting_kinds) > 1
                    else (next(iter(conflicting_kinds)) if conflicting_kinds else 'mixed'))
            if conflict_details:
                conflicts.append(Conflict(
                    conflict_id=f'conflict_{len(conflicts) + 1:03d}',
                    event_id=group.event_id,
                    kind=kind,
                    skeleton=skeleton,
                    positions=tuple(positions),
                    sides=_sides_for(items),
                ))
            elif uncertain_details:
                uncertain.append(Uncertain(
                    uncertain_id=f'uncertain_{len(uncertain) + 1:03d}',
                    event_id=group.event_id,
                    kind=_position_kind(positions),
                    skeleton=skeleton,
                    reason='；'.join(uncertain_details),
                    positions=tuple(positions),
                    sides=_sides_for(items),
                ))
    return tuple(conflicts), tuple(uncertain)


def _position_kind(positions: Sequence[Mapping[str, Any]]) -> str:
    kinds = {str(item['kind']) for item in positions}
    return next(iter(kinds)) if len(kinds) == 1 else 'mixed'


# --------------------------------------------------------------------- 结果与输出
@dataclass(frozen=True)
class EventEngineResult:
    """一次分析的完整结果；``as_dict()`` 可直接 JSON 落盘（无时间戳）。"""

    observations: tuple[Observation, ...]
    groups: tuple[EventGroup, ...]
    relations: tuple[Relation, ...]
    conflicts: tuple[Conflict, ...]
    uncertain: tuple[Uncertain, ...]
    thresholds: Thresholds = DEFAULT_THRESHOLDS

    def as_dict(self) -> dict[str, Any]:
        relation_counts = {name: 0 for name in RELATIONS}
        for relation in self.relations:
            relation_counts[relation.relation] += 1
        entity_counts = {kind: 0 for kind in ENTITY_KINDS}
        for observation in self.observations:
            for item in observation.entities:
                entity_counts[item.kind] += 1
        urls: dict[str, list[str]] = {}
        for observation in self.observations:
            urls.setdefault(observation.url, []).append(observation.observation_id)
        duplicates = [{'url': url, 'observation_ids': ids}
                      for url, ids in sorted(urls.items()) if len(ids) > 1]
        return {
            'schema': SCHEMA,
            'thresholds': self.thresholds.as_dict(),
            'coverage': {
                'observation_count': len(self.observations),
                'group_count': len(self.groups),
                'multi_observation_group_count': sum(
                    1 for group in self.groups if len(group.observation_ids) > 1),
                'pair_count': len(self.relations),
                'same_event_pairs': relation_counts['same_event'],
                'related_pairs': relation_counts['related'],
                'unrelated_pairs': relation_counts['unrelated'],
                'conflict_count': len(self.conflicts),
                'uncertain_count': len(self.uncertain),
                'entity_counts': entity_counts,
                'observations_without_published_at': sum(
                    1 for item in self.observations if not item.published_at),
                'duplicate_url_groups': duplicates,
            },
            'observations': [item.as_dict() for item in self.observations],
            'groups': [item.as_dict() for item in self.groups],
            'relations': [item.as_dict() for item in self.relations],
            'conflicts': [item.as_dict() for item in self.conflicts],
            'uncertain': [item.as_dict() for item in self.uncertain],
            'notes': list(_NOTES),
            'limitations': list(_LIMITATIONS),
        }

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), ensure_ascii=False, indent=2, sort_keys=False)


def analyze_observations(records: Any, *,
                         thresholds: Thresholds = DEFAULT_THRESHOLDS
                         ) -> EventEngineResult:
    """解析观察、判定两两关系、聚类同事件并做冲突候选检测。"""
    if not isinstance(thresholds, Thresholds):
        raise EventEngineError('thresholds 必须是 Thresholds')
    observations = parse_observations(records)
    relations: list[Relation] = []
    for left_index, left in enumerate(observations):
        for right in observations[left_index + 1:]:
            relations.append(_classify(left, right, thresholds))
    groups = _build_groups(observations, relations)
    conflicts, uncertain = _detect_conflicts(groups, observations)
    return EventEngineResult(
        observations=observations,
        groups=groups,
        relations=tuple(relations),
        conflicts=conflicts,
        uncertain=uncertain,
        thresholds=thresholds,
    )


def _md_cell(value: Any) -> str:
    return compress_whitespace(str(value or '')).replace('|', r'\|')


def _quote(text: Any) -> str:
    lines = str(text or '').splitlines() or ['']
    return '\n'.join(f'> {line}' for line in lines)


def render_report(result: EventEngineResult, *,
                  run: Mapping[str, Any] | None = None) -> str:
    """把结果渲染成 Markdown；不添加模块没有计算过的判断。"""
    data = result.as_dict()
    coverage = data['coverage']
    lines = [
        '# 事件与时间引擎报告', '',
        '> 本报告由 `research/event_engine.py` 确定性生成：规则法，不是语义模型；',
        '> same_event/related/unrelated 是候选分组，conflicts/uncertain 是待人工核对候选，',
        '> 不裁决事实，也不宣称真值。', '',
    ]
    if run:
        lines += ['## 0. 本次运行', '']
        for item in run.get('inputs') or []:
            lines.append(f"- `{item.get('path')}`（{item.get('bytes', 0)} 字节，"
                         f"`{item.get('sha256', '')}`）")
        if run.get('command'):
            lines += ['', f"- 命令：`{run['command']}`"]
        lines.append('')
    lines += [
        '## 1. 阈值（集中常量）', '',
        '| 阈值 | 值 |', '| --- | ---: |',
    ]
    for key, value in data['thresholds'].items():
        lines.append(f'| `{key}` | {value:g} |')
    lines += [
        '', '## 2. 覆盖统计', '',
        '| 指标 | 数值 |', '| --- | ---: |',
        f"| 观察数 | {coverage['observation_count']} |",
        f"| 分组数 | {coverage['group_count']} |",
        f"| 多观察组 | {coverage['multi_observation_group_count']} |",
        f"| 关系对总数 | {coverage['pair_count']} |",
        f"| same_event 对 | {coverage['same_event_pairs']} |",
        f"| related 对 | {coverage['related_pairs']} |",
        f"| unrelated 对 | {coverage['unrelated_pairs']} |",
        f"| 冲突候选 | {coverage['conflict_count']} |",
        f"| 不确定候选 | {coverage['uncertain_count']} |",
        f"| 无发布时间观察 | {coverage['observations_without_published_at']} |",
        '',
        '## 3. 观察与实体', '',
        '| ID | host | platform | published_at | 标题 | 实体数（g/p/v/d） |',
        '| --- | --- | --- | --- | --- | --- |',
    ]
    for observation in data['observations']:
        counts = observation['entity_counts']
        lines.append(
            f"| {_md_cell(observation['observation_id'])} | {_md_cell(observation['host'])} | "
            f"{_md_cell(observation['platform'])} | "
            f"{_md_cell(observation['published_at']) or '—'} | "
            f"{_md_cell(observation['title']) or '—'} | "
            f"{counts['game']}/{counts['platform']}/{counts['version']}/{counts['date']} |")
    for observation in data['observations']:
        entities = observation['entities']
        if not entities:
            continue
        lines += ['', f"### {observation['observation_id']} 实体", '',
                  '| kind | 原文 | 规范值 | span | field | 已知 |',
                  '| --- | --- | --- | --- | --- | --- |']
        for entity in entities:
            lines.append(
                f"| {entity['kind']} | {_md_cell(entity['text'])} | "
                f"{_md_cell(entity['canonical'])} | {entity['start']}-{entity['end']} | "
                f"{entity['field']} | {'是' if entity['known'] else '否'} |")
    lines += ['', '## 4. 同事件候选分组', '']
    for group in data['groups']:
        lines.append(f"### {group['event_id']}（{group['size']} 条）")
        lines.append('')
        lines.append('- 成员：' + '、'.join(f"`{item}`" for item in group['observation_ids']))
        lines.append('- 游戏：' + ('、'.join(group['games']) or '—'))
        lines.append('- 共同游戏：' + ('、'.join(group['shared_games']) or '—'))
        lines.append('- 时间跨度：' + ('、'.join(group['published_span'])
                                       if group['published_span'] else '—'))
        lines.append('')
    lines += ['## 5. 两两关系', '',
              '| 左 | 右 | 关系 | 标题相似度 | 时间差(h) | 理由 |',
              '| --- | --- | --- | ---: | ---: | --- |']
    for relation in data['relations']:
        scores = relation['scores']
        delta = scores['time_delta_hours']
        lines.append(
            f"| {_md_cell(relation['left'])} | {_md_cell(relation['right'])} | "
            f"**{relation['relation']}** | {scores['title_similarity']:.3f} | "
            f"{'—' if delta is None else f'{delta:.3f}'} | "
            f"{_md_cell('；'.join(relation['reasons']))} |")
    lines += ['', f"## 6. 冲突候选（{len(data['conflicts'])}）", '',
              f'> {CONFLICT_NOTE}', '']
    if not data['conflicts']:
        lines += [('无。没有发现「同一 same_event 分组内、同一骨架下日期/数字/版本值不相交」的组合；'
                   '这不代表来源之间没有语义冲突。'), '']
    for conflict in data['conflicts']:
        lines += [f"### {conflict['conflict_id']}（{conflict['event_id']}，{conflict['kind']}）", '',
                  f"- 骨架：`{conflict['skeleton']}`", '']
        for position in conflict['positions']:
            pieces = [f"{value['value']}（原文：{'、'.join(value['raw'])}；"
                      f"来源：{'、'.join(value['observation_ids'])}）"
                      for value in position['values']]
            lines.append(f"- 位置 {position['index'] + 1}（{position['kind']}）：" + '；'.join(pieces))
        lines.append('')
        for side in conflict['sides']:
            lines.append(f"- 来源 `{side['observation_id']}` — {side['host']} — {side['url']}")
            for sentence in side['sentences']:
                lines.append('  ' + _quote(sentence).replace('\n', '\n  '))
        lines += ['', f"> {conflict['note']}", '']
    lines += [f"## 7. 不确定候选（{len(data['uncertain'])}）", '',
              '这些组合的值集合不是完全不相交，或精度不同；只提示需要人工核对，不构成冲突判定。', '']
    if not data['uncertain']:
        lines += ['无。', '']
    for item in data['uncertain']:
        lines += [f"### {item['uncertain_id']}（{item['event_id']}，{item['kind']}）", '',
                  f"- 骨架：`{item['skeleton']}`",
                  f"- 原因：{item['reason']}", '']
        for side in item['sides']:
            lines.append(f"- 来源 `{side['observation_id']}` — {side['host']} — {side['url']}")
            for sentence in side['sentences']:
                lines.append('  ' + _quote(sentence).replace('\n', '\n  '))
        lines += ['', f"> {item['note']}", '']
    lines += ['## 8. 说明与局限', '']
    lines += [f'- {note}' for note in data['notes']]
    lines += [f'- {item}' for item in data['limitations']]
    lines += ['', '> 生成方式：确定性规则代码；未联网、未调用模型、未修改既有研究产出。']
    return '\n'.join(lines) + '\n'


def write_outputs(result: EventEngineResult, out_dir: str | Path, *,
                  run: Mapping[str, Any] | None = None) -> tuple[Path, Path]:
    """写出 ``engine.json`` 与 ``report.md``；``run`` 存在时另写 ``run.json``。"""
    if not isinstance(result, EventEngineResult):
        raise EventEngineError('result 必须是 EventEngineResult')
    folder = Path(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    engine_path = folder / 'engine.json'
    report_path = folder / 'report.md'
    atomic_write_json(engine_path, result.as_dict())
    atomic_write_text(report_path, render_report(result, run=run))
    if run is not None:
        atomic_write_json(folder / 'run.json', dict(run))
    return engine_path, report_path


# --------------------------------------------------------------------- 文件入口
def read_observations_file(path: str | Path) -> tuple[Observation, ...]:
    """读取 JSON 文件（列表/单条/事件包）；坏 JSON 抛带位置的明确错误。"""
    file_path = Path(path)
    try:
        text = file_path.read_text(encoding='utf-8')
    except UnicodeDecodeError as exc:
        raise EventEngineError(f'读取失败（不是 UTF-8）: {file_path}: {exc}') from exc
    except OSError as exc:
        raise EventEngineError(f'读取失败: {file_path}: {exc}') from exc
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise EventEngineError(
            f'JSON 解析失败: {file_path.name}: {exc.msg} '
            f'(line {exc.lineno} column {exc.colno})') from exc
    return parse_observations(payload)


def _file_sha256(path: Path) -> tuple[str, int]:
    data = path.read_bytes()
    return 'sha256:' + hashlib.sha256(data).hexdigest(), len(data)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='python -m research.event_engine',
        description='离线事件引擎：实体、同事件候选、消歧、冲突候选。',
    )
    parser.add_argument('--input', nargs='+', required=True,
                        help='一个或多个 JSON 文件（观察列表或 event pack evidence）')
    parser.add_argument('--out', required=True, help='输出目录（engine.json/report.md/run.json）')
    args = parser.parse_args(argv)

    records: list[Observation] = []
    inputs: list[dict[str, Any]] = []
    for raw in args.input:
        path = Path(raw)
        try:
            digest, size = _file_sha256(path)
        except OSError as exc:
            raise EventEngineError(f'读取失败: {path}: {exc}') from exc
        inputs.append({'path': str(path), 'sha256': digest, 'bytes': size})
        records.extend(read_observations_file(path))
    result = analyze_observations(records)
    run = {
        'schema': 'research-event-engine-run-v0.1',
        'inputs': inputs,
        'thresholds': result.thresholds.as_dict(),
        'coverage': result.as_dict()['coverage'],
        'command': 'python -m research.event_engine --input ' + ' '.join(
            str(item['path']) for item in inputs) + f" --out {args.out}",
    }
    write_outputs(result, args.out, run=run)
    coverage = result.as_dict()['coverage']
    print('observations={observations} groups={groups} same_event_pairs={same} '
          'related_pairs={related} unrelated_pairs={unrelated} '
          'conflicts={conflicts} uncertain={uncertain}'.format(
              observations=coverage['observation_count'],
              groups=coverage['group_count'],
              same=coverage['same_event_pairs'],
              related=coverage['related_pairs'],
              unrelated=coverage['unrelated_pairs'],
              conflicts=coverage['conflict_count'],
              uncertain=coverage['uncertain_count']))
    return 0


__all__ = [
    'CONFLICT_NOTE',
    'DEFAULT_THRESHOLDS',
    'ENTITY_KINDS',
    'EXTRA_GAMES',
    'MIN_SENTENCE_CHARS',
    'PLATFORM_ALIASES',
    'RELATED_WINDOW_HOURS',
    'RELATIONS',
    'SAME_EVENT_WINDOW_HOURS',
    'SCHEMA',
    'Conflict',
    'Entity',
    'EventEngineError',
    'EventEngineResult',
    'EventGroup',
    'Observation',
    'Relation',
    'Thresholds',
    'Uncertain',
    'analyze_observations',
    'extract_entities',
    'main',
    'normalize_game_key',
    'normalize_game_name',
    'parse_observations',
    'parse_published_at',
    'read_observations_file',
    'render_report',
    'title_similarity',
    'write_outputs',
]


if __name__ == '__main__':
    raise SystemExit(main())
