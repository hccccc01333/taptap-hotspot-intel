"""V4.17 动态上下文选择：确定性打分、MMR-lite 多样性与抽取式压缩。

它回答一个问题：**给定一个研究问题与一批候选条目，有限上下文预算该怎么花？**

做法完全确定性（不联网、不调用模型、无嵌入、无向量检索）：

1. **打分**（:func:`score_item`）：问题关键词覆盖率（CJK 2-gram / 英文词 / 数字）、
   实体重叠（书名号、引号、英文词、数字）、类型权重（机制/约束 > 陈述 > 需求 >
   案例 > 模板 > 噪声）、时效（``review_date`` / 发布时间相对参照日衰减）、
   阶段匹配、来源稀有度。权重全部集中在模块顶部常量，便于审计与冻结。
2. **选择**（:func:`select`）：按分数贪心，每一轮用 MMR-lite 扣除与已选条目的
   词面冗余与同来源占比，并对「同一来源 / 同一知识包」的**占比上限**做硬约束；
   按字符预算逐条填充，**放不下即停**（默认 ``overflow='stop'``），不截半条。
3. **压缩**（:func:`compress_text`）：超长条目做**抽取式**压缩：保留首句 +
   含问题关键词/实体的整句，按原文顺序拼接，不改写、不摘要、不截半句；
   压缩结果仍带来源标注（:func:`render_line`）。
4. **对比**（:func:`compare`）：与「按原顺序截断」基线在同一语料、同一预算、
   同一渲染格式下比较保留率与关键词覆盖。

**边界（必须与数字一起读）**

- 这**不是语义模型**：没有嵌入、没有向量相似度、没有模型打分，也没有语义改写。
  「相关」只表示问题关键词/实体在字面上出现在条目里，同义表达（如「曝光倾斜」
  与「流量扶持」）不会被识别。
- 关键词是 **2-gram**，会产生假重叠（例如「首页」命中「首页推荐」也命中「首页
  活动」）；实体只认书名号/引号/英文词/数字，代词与缩略语不会被归一。
- 类型权重依赖 ``kind`` 字段；缺省时由 :func:`infer_kind` 用词表猜测，**猜测会错**。
- 时效只按日期做线性衰减，不理解「版本窗口」或「活动周期」。
- 字符预算不是模型 token 预算：这里不做分词，也不按 token 折算（只给
  :func:`budget_from_tokens` 一个粗换算）。
- 抽取式压缩可能丢掉不含关键词的**约束句/免责声明**；这是关键词选句的固有风险，
  不是语义判断（见 docs/V4.17 的局限一节）。
- 保留率与关键词覆盖是**词面口径**：数字高只说明「预算内塞进了更多字面命中」，
  不说明条目更有用、更真实或回答了问题。

对外接口::

    selection = select(question, items, budget, as_of='2026-12-04')
    payload = selection.as_dict()   # 可直接 json.dumps 落盘

``items`` 的必填字段是 ``text`` / ``source``；``stage`` / ``kb`` / ``date`` 可省略
（默认 ``unknown`` / 空 / 空），``item_id`` / ``kind`` 可选；字段缺失或类型错误直接抛
:class:`SelectionError`，不会静默跳过坏条目。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from business_knowledge.schema import STAGES
from context.file_io import atomic_write_json, atomic_write_text

SCHEMA = 'research-context-selector-v0.1'
#: 选择器的策略标识（落盘后用于区分基线）。
STRATEGY_SELECTOR = 'selector:mmr-greedy'
STRATEGY_BASELINE = 'baseline:order-truncation'

#: 默认字符预算（≈ 250 / 500 / 1000 token 的粗换算；见 ``CHARS_PER_TOKEN``）。
DEFAULT_BUDGETS = (400, 800, 1600)
#: 中文 1 token ≈ 1.6 字符的粗换算常数，只用于把 token 预算换成字符预算。
CHARS_PER_TOKEN = 1.6

# ---------------------------------------------------------------- 打分常量
#: 条目类型 → 权重。机制/约束是「可执行规则」，优先于案例（只证明动作发生过）。
KIND_WEIGHTS: dict[str, float] = {
    'mechanism': 1.0,
    'constraint': 1.0,
    'fact': 0.7,
    'need': 0.6,
    'case': 0.4,
    'meta': 0.2,
    'noise': 0.0,
}
KINDS = tuple(KIND_WEIGHTS)

#: 六个打分分量的权重，合计 1.0；分数 = 100 × Σ(权重 × 分量)。
SCORE_WEIGHTS: dict[str, float] = {
    'keyword': 0.40,
    'entity': 0.20,
    'type': 0.15,
    'recency': 0.15,
    'stage': 0.05,
    'source_rarity': 0.05,
}

#: MMR 的 λ：0.7 = 相关性主导，0.3 用于压低与已选条目的冗余。
DIVERSITY_LAMBDA = 0.7
#: 同一来源在已选条目中的占比上限；只在存在多个来源时生效。
MAX_SOURCE_SHARE = 0.7
#: 同一知识包在已选条目中的占比上限；只在存在多个知识包时生效。
MAX_KB_SHARE = 0.85
#: 至少已选多少条后才开始执行占比上限，避免开头就被掐死。
SHARE_MIN_SELECTED = 3

#: 抽取式压缩的触发阈值（字符）；不超长不压缩。
MAX_ITEM_CHARS = 160
#: 时效衰减：30 天内满分，365 天后到底；中间线性。
RECENCY_FRESH_DAYS = 30
RECENCY_STALE_DAYS = 365
RECENCY_FLOOR = 0.2
#: 没有可用日期时的中性时效分（不奖励也不惩罚）。
RECENCY_NEUTRAL = 0.5

MAX_QUESTION_CHARS = 500
MAX_QUESTION_TERMS = 40
MAX_TEXT_CHARS = 4000
MAX_SOURCE_CHARS = 200
MAX_ITEM_ID_CHARS = 80
MAX_KB_CHARS = 24

#: 问题里的疑问成分：先剔除，剩下的才当关键词。
_QUESTION_STOPWORDS = (
    '是否', '什么', '哪些', '怎么', '如何', '为什么', '为何', '多少', '何时',
    '几点', '哪天', '哪个', '请问', '能否', '有没有', '吗', '呢', '？', '?',
    '。', '，', ',', '！', '!',
)
#: 太泛的 2-gram：它们几乎在任何条目里都能命中，会把覆盖率虚高。
_GENERIC_TERMS = frozenset({
    '我们', '你们', '他们', '这个', '那个', '一个', '可以', '需要', '应该',
    '以及', '还是', '或者', '但是', '因为', '所以', '目前', '现在', '一下',
    '已经', '不是', '没有', '的话', '如果', '然后', '这样',
})

_CJK_RUN_RE = re.compile(r'[\u4e00-\u9fff]+')
_ASCII_WORD_RE = re.compile(r'[a-z][a-z0-9_.+#-]{1,30}')
_DIGITS_RE = re.compile(r'\d{2,4}')
_BRACKETED_RE = re.compile(
    r'《([^》]{1,40})》|「([^」]{1,40})」|【([^】]{1,40})】|“([^”]{1,40})”|"([^"]{1,40})"')
_DATE_HEAD_RE = re.compile(r'^\d{4}-\d{2}-\d{2}')
_CLOSERS = '」』”"）)】》'

#: 类型推断词表（只在条目没有显式 ``kind`` 时使用；顺序即优先级）。
_CASE_HINTS = ('案例', '复盘', '参与路径', '效果数据', '可复用')
_CONSTRAINT_HINTS = ('约束', '不得', '不能', '禁止', '必须', '仅', '上限', '限制',
                     '不允许', '红线', '门槛')
_MECHANISM_HINTS = ('机制', '规则', '算法', '口径', '扶持', '曝光', '推荐',
                    '判定', '结算', '分成', '配置')
_NOISE_MARKERS = ('版权所有', 'copyright', 'icp备', 'icp证')
_META_PREFIXES = ('*', '注：', '备注：', '说明：', '以下')

_DROP_REASONS = {
    'budget_reached': '预算不足（放不下即停：该条及之后全部未进上下文）',
    'budget_exhausted': '预算不足（跳过该条，继续尝试后面的）',
    'after_stop': '停止点之后，未参与预算判断',
    'max_items': '达到条数上限',
    'cap_blocked': '来源/知识包占比上限已满，且没有可替代条目',
    'duplicate': '与已选条目归一化后重复',
    'duplicate_of_unselected': '重复，但其代表条目未进上下文',
}

_ITEM_FIELDS = frozenset({'item_id', 'text', 'source', 'stage', 'kb', 'date', 'kind'})

DEFAULT_OUT_DIR = 'docs_local/evaluations/v4.17-context-selector-20261204'
LIVE_PACK_GLOB = 'data/v4/research/live-20261203/*/pack/*'

TZ = timezone(timedelta(hours=8))


class SelectionError(ValueError):
    """条目、问题、预算或选项不满足契约。"""


# ================================================================ 基础工具
def _text_arg(value: Any, field_name: str, *, limit: int,
              allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise SelectionError(f'{field_name} 必须是字符串（当前 {type(value).__name__}）')
    text = value.strip()
    if not text and not allow_empty:
        raise SelectionError(f'{field_name} 不能为空')
    if len(text) > limit:
        raise SelectionError(f'{field_name} 超过 {limit} 字（当前 {len(text)}）')
    return text


def normalize_text(value: str) -> str:
    """NFKC + 大小写归一 + 空白折叠；只用于匹配，不用于展示。"""
    text = unicodedata.normalize('NFKC', str(value or ''))
    text = re.sub(r'\s+', ' ', text).strip()
    return text.casefold()


def dedupe_key(text: str) -> str:
    """去重键：归一化后去空白；只合并完全相同（含全半角差异）的文本。"""
    return re.sub(r'\s+', '', normalize_text(text))


def parse_date(value: Any, *, field_name: str = 'date') -> date | None:
    """解析 ``YYYY-MM-DD`` 或以其开头的 ISO 时间；空值返回 ``None``。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str):
        raise SelectionError(f'{field_name} 必须是 YYYY-MM-DD 字符串')
    text = value.strip()
    if not text:
        return None
    head = text[:10]
    if not _DATE_HEAD_RE.match(head):
        raise SelectionError(f'{field_name} 必须是 YYYY-MM-DD：{text!r}')
    try:
        return date.fromisoformat(head)
    except ValueError as exc:
        raise SelectionError(f'{field_name} 不是合法日期：{text!r}') from exc


def split_sentences(text: str) -> tuple[str, ...]:
    """按句末标点（。！？!?）与换行切句，保留原字符、不做任何改写。

    分号视为句内停顿，**不切分**——否则机制句会被切成半句，压缩后语义不完整。
    """
    parts: list[str] = []
    buffer: list[str] = []
    for char in str(text or ''):
        if char == '\n':
            piece = ''.join(buffer).strip()
            if piece:
                parts.append(piece)
            buffer = []
            continue
        buffer.append(char)
        if char in '。！？!?':
            piece = ''.join(buffer).strip()
            if piece:
                parts.append(piece)
            buffer = []
    tail = ''.join(buffer).strip()
    if tail:
        parts.append(tail)
    # 紧跟在句末标点后的收尾括号（。」之类）并回上一句，避免出现 1 字的“句子”。
    merged: list[str] = []
    for piece in parts:
        if not merged:
            merged.append(piece)
            continue
        leading = piece[:len(piece) - len(piece.lstrip(_CLOSERS))]
        if leading and merged[-1] and merged[-1][-1] in '。！？!?':
            merged[-1] = merged[-1] + leading
            rest = piece[len(leading):]
            if rest:
                merged.append(rest)
        else:
            merged.append(piece)
    return tuple(merged)


def _bigrams(run: str) -> Iterable[str]:
    for index in range(max(0, len(run) - 1)):
        yield run[index:index + 2]


def question_terms(question: str) -> tuple[str, ...]:
    """问题 → 词面关键词元组（CJK 2-gram + 英文词 + 数字 + 括注短语）。

    先剔除疑问成分，再取 2-gram：例如「首页推荐会给多少曝光？」→
    ``首页 页推 推荐 曝光``。它不做同义词扩展，也不做分词。
    """
    text = _text_arg(question, 'question', limit=MAX_QUESTION_CHARS)
    value = normalize_text(text)
    for token in _QUESTION_STOPWORDS:
        value = value.replace(normalize_text(token), ' ')
    terms: list[str] = []

    def add(term: str) -> None:
        if term and term not in terms:
            terms.append(term)

    for match in _BRACKETED_RE.finditer(value):
        inner = next((group for group in match.groups() if group), '').strip(' ：:，,。')
        if len(inner) >= 2:
            add(inner)
    for token in _ASCII_WORD_RE.findall(value):
        add(token)
    for token in _DIGITS_RE.findall(value):
        add(token)
    for run in _CJK_RUN_RE.findall(value):
        for gram in _bigrams(run.replace(' ', '')):
            if gram not in _GENERIC_TERMS:
                add(gram)
    return tuple(terms[:MAX_QUESTION_TERMS])


def entities_of(text: str) -> tuple[str, ...]:
    """实体：书名号/引号/【】里的短语 + 英文词 + 2~4 位数字（归一化后）。"""
    value = normalize_text(text)
    found: list[str] = []

    def add(entity: str) -> None:
        entity = entity.strip()
        if len(entity) >= 2 and entity not in found:
            found.append(entity)

    for match in _BRACKETED_RE.finditer(value):
        add(next((group for group in match.groups() if group), ''))
    for token in _ASCII_WORD_RE.findall(value):
        add(token)
    for token in _DIGITS_RE.findall(value):
        add(token)
    return tuple(found)


def content_terms(text: str) -> frozenset[str]:
    """条目内容词集合（MMR 冗余用）：CJK 2-gram + 英文词 + 实体。"""
    value = normalize_text(text)
    terms: set[str] = set()
    for run in _CJK_RUN_RE.findall(value):
        terms.update(_bigrams(run))
    for token in _ASCII_WORD_RE.findall(value):
        terms.add(token)
    terms.update(entities_of(value))
    return frozenset(terms)


def infer_kind(text: str) -> str:
    """按词表猜类型（保守、可错）；调用方有结构化类型时应显式传 ``kind``。"""
    value = normalize_text(text)
    if not value:
        return 'noise'
    if any(marker in value for marker in _NOISE_MARKERS):
        return 'noise'
    if value.startswith(_META_PREFIXES):
        return 'meta'
    if any(hint in value for hint in _CASE_HINTS):
        return 'case'
    if any(hint in value for hint in _CONSTRAINT_HINTS):
        return 'constraint'
    if any(hint in value for hint in _MECHANISM_HINTS):
        return 'mechanism'
    return 'fact'


def recency_score(item_date: date | None, as_of: date | None) -> float:
    """时效分：0 天=1.0，30 天内 1.0，365 天后 ``RECENCY_FLOOR``，中间线性。"""
    if item_date is None or as_of is None:
        return RECENCY_NEUTRAL
    age_days = (as_of - item_date).days
    if age_days <= RECENCY_FRESH_DAYS:
        return 1.0
    if age_days >= RECENCY_STALE_DAYS:
        return RECENCY_FLOOR
    span = RECENCY_STALE_DAYS - RECENCY_FRESH_DAYS
    return round(1.0 - (1.0 - RECENCY_FLOOR) * (age_days - RECENCY_FRESH_DAYS) / span, 4)


def stage_match(item_stage: str, stage: str | None) -> float:
    """阶段分：精确命中 1.0；``unknown`` 或未指定阶段 0.5；错配 0.0。"""
    if stage is None:
        return 0.5
    if item_stage == stage:
        return 1.0
    if item_stage == 'unknown':
        return 0.5
    return 0.0


def budget_from_tokens(tokens: int, *, chars_per_token: float = CHARS_PER_TOKEN) -> int:
    """把粗估 token 预算换成字符预算（向上取整）；不是精确换算。"""
    if isinstance(tokens, bool) or not isinstance(tokens, int):
        raise SelectionError('tokens 必须是整数')
    if tokens <= 0:
        raise SelectionError('tokens 必须为正整数')
    if chars_per_token <= 0:
        raise SelectionError('chars_per_token 必须为正')
    return int(tokens * chars_per_token + 0.5)


# ================================================================ 数据契约
@dataclass(frozen=True)
class Item:
    """一条候选上下文条目。

    ``stage`` 与 :data:`business_knowledge.schema.STAGES` 一致；``kb`` 可以为空
    （表示不是知识库条目，例如事件包事实）；``date`` 是时效锚点（复核日或发布日）。
    """

    item_id: str
    text: str
    source: str
    stage: str = 'unknown'
    kb: str = ''
    date: str = ''
    kind: str = ''

    def __post_init__(self) -> None:
        _text_arg(self.item_id, 'item_id', limit=MAX_ITEM_ID_CHARS)
        _text_arg(self.text, 'text', limit=MAX_TEXT_CHARS)
        _text_arg(self.source, 'source', limit=MAX_SOURCE_CHARS)
        if self.stage not in STAGES:
            raise SelectionError(f'未知运营阶段：{self.stage!r}')
        if not isinstance(self.kb, str):
            raise SelectionError('kb 必须是字符串')
        if len(self.kb) > MAX_KB_CHARS:
            raise SelectionError(f'kb 超过 {MAX_KB_CHARS} 字')
        if not isinstance(self.date, str):
            raise SelectionError('date 必须是字符串')
        parse_date(self.date, field_name='date')
        if not isinstance(self.kind, str):
            raise SelectionError('kind 必须是字符串')
        if self.kind and self.kind not in KIND_WEIGHTS:
            raise SelectionError(f'未知条目类型：{self.kind!r}')

    @property
    def effective_kind(self) -> str:
        return self.kind or infer_kind(self.text)

    @classmethod
    def from_value(cls, value: Any, index: int) -> 'Item':
        """从 ``Item`` 或映射构造；未知字段直接报错（防止拼写错误静默丢字段）。"""
        if isinstance(value, cls):
            return value
        if not isinstance(value, Mapping):
            raise SelectionError(
                f'条目必须是 Item 或映射（第 {index + 1} 条是 {type(value).__name__}）')
        unknown = set(value) - _ITEM_FIELDS
        if unknown:
            raise SelectionError(f'条目含未知字段：{sorted(unknown)}')
        default_id = f'i{index + 1:02d}'
        return cls(
            item_id=value.get('item_id', default_id),
            text=value.get('text', ''),
            source=value.get('source', ''),
            stage=value.get('stage', 'unknown'),
            kb=value.get('kb', ''),
            date=value.get('date', ''),
            kind=value.get('kind', ''),
        )

    def as_dict(self) -> dict[str, Any]:
        return {'item_id': self.item_id, 'text': self.text, 'source': self.source,
                'stage': self.stage, 'kb': self.kb, 'date': self.date,
                'kind': self.kind}


@dataclass(frozen=True)
class Compressed:
    """抽取式压缩结果；``text`` 只由原文整句按顺序拼成。"""

    text: str
    compressed: bool
    sentences_total: int
    sentences_kept: int
    oversize: bool = False


@dataclass(frozen=True)
class SelectedItem:
    """入选条目：压缩后文本、打分拆解与来源标注。"""

    item_id: str
    text: str
    source: str
    stage: str
    kb: str
    date: str
    kind: str
    score: float
    rank: int
    compressed: bool
    oversize: bool
    sentences_kept: int
    sentences_total: int
    original_chars: int
    chars: int
    content_key: str
    hits: tuple[str, ...]
    entity_hits: tuple[str, ...]
    breakdown: dict[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            'item_id': self.item_id, 'text': self.text, 'source': self.source,
            'stage': self.stage, 'kb': self.kb, 'date': self.date, 'kind': self.kind,
            'score': round(self.score, 4), 'rank': self.rank,
            'compressed': self.compressed, 'oversize': self.oversize,
            'sentences_kept': self.sentences_kept,
            'sentences_total': self.sentences_total,
            'original_chars': self.original_chars, 'chars': self.chars,
            'keyword_hits': list(self.hits),
            'entity_hits': list(self.entity_hits),
            'breakdown': {key: round(value, 4)
                          for key, value in self.breakdown.items()},
        }


@dataclass(frozen=True)
class Selection:
    """一次预算分配的结果；``as_dict()`` 可直接落盘。"""

    strategy: str
    question: str
    budget_chars: int
    selected: tuple[SelectedItem, ...]
    dropped: tuple[dict[str, Any], ...]
    used_chars: int
    rendered: str
    items_total: int
    unique_total: int
    unique_retained: int
    items_chars: int
    text_chars: int
    original_text_chars: int
    keywords: tuple[str, ...]
    keyword_hits: tuple[str, ...]
    entities: tuple[str, ...]
    entity_hits: tuple[str, ...]
    keyword_coverage: float
    entity_coverage: float
    as_of: str
    options: dict[str, Any]
    note: str = ''

    # ------------------------------------------------------------ 派生指标
    @property
    def retained_items(self) -> int:
        return len(self.selected)

    def retention(self) -> float:
        return (round(self.retained_items / self.items_total, 4)
                if self.items_total else 0.0)

    def unique_retention(self) -> float:
        return (round(self.unique_retained / self.unique_total, 4)
                if self.unique_total else 0.0)

    def budget_used_ratio(self) -> float:
        return (round(self.used_chars / self.budget_chars, 4)
                if self.budget_chars else 0.0)

    def compression_ratio(self) -> float:
        return (round(self.text_chars / self.original_text_chars, 4)
                if self.original_text_chars else 1.0)

    def compressed_items(self) -> int:
        return sum(1 for item in self.selected if item.compressed)

    def distinct_sources(self) -> int:
        return len({item.source for item in self.selected})

    def max_source_share(self) -> float:
        if not self.selected:
            return 0.0
        counts: dict[str, int] = {}
        for item in self.selected:
            counts[item.source] = counts.get(item.source, 0) + 1
        return round(max(counts.values()) / len(self.selected), 4)

    def dropped_reason_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self.dropped:
            reason = str(item.get('reason') or 'unknown')
            counts[reason] = counts.get(reason, 0) + 1
        return dict(sorted(counts.items()))

    def as_dict(self, *, include_items: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'schema': SCHEMA,
            'strategy': self.strategy,
            'question': self.question,
            'budget_chars': self.budget_chars,
            'used_chars': self.used_chars,
            'budget_used_ratio': self.budget_used_ratio(),
            'items_total': self.items_total,
            'unique_total': self.unique_total,
            'retained_items': self.retained_items,
            'unique_retained': self.unique_retained,
            'retention': self.retention(),
            'unique_retention': self.unique_retention(),
            'keyword_coverage': round(self.keyword_coverage, 4),
            'entity_coverage': round(self.entity_coverage, 4),
            'keywords': list(self.keywords),
            'keyword_hits': list(self.keyword_hits),
            'entities': list(self.entities),
            'entity_hits': list(self.entity_hits),
            'text_chars': self.text_chars,
            'original_text_chars': self.original_text_chars,
            'compression_ratio': self.compression_ratio(),
            'compressed_items': self.compressed_items(),
            'distinct_sources': self.distinct_sources(),
            'max_source_share': self.max_source_share(),
            'as_of': self.as_of,
            'options': dict(self.options),
            'dropped_reasons': self.dropped_reason_counts(),
            'rendered': self.rendered,
            'note': self.note,
        }
        if include_items:
            payload['selected'] = [item.as_dict() for item in self.selected]
            payload['dropped'] = list(self.dropped)
        return payload


# ================================================================ 打分与压缩
def score_item(item: Item, *, terms: Sequence[str], entities: Sequence[str],
               as_of: date | None, stage: str | None, source_rarity: float) -> tuple[
                   float, dict[str, float], tuple[str, ...], tuple[str, ...]]:
    """确定性打分：返回 ``(分数, 分量拆解, 关键词命中, 实体命中)``。"""
    text = normalize_text(item.text)
    hits = tuple(term for term in terms if term in text)
    keyword = len(hits) / len(terms) if terms else 0.0
    item_entities = entities_of(item.text)
    entity_hits = tuple(entity for entity in entities if entity in item_entities)
    entity = len(entity_hits) / len(entities) if entities else 0.0
    kind = item.effective_kind
    breakdown = {
        'keyword': round(keyword, 4),
        'entity': round(entity, 4),
        'type': KIND_WEIGHTS[kind],
        'recency': recency_score(parse_date(item.date), as_of),
        'stage': stage_match(item.stage, stage),
        'source_rarity': round(source_rarity, 4),
    }
    total = sum(SCORE_WEIGHTS[key] * value for key, value in breakdown.items())
    return round(total * 100, 4), breakdown, hits, entity_hits


def compress_text(text: str, *, terms: Sequence[str], entities: Sequence[str],
                  max_chars: int = MAX_ITEM_CHARS) -> Compressed:
    """抽取式压缩：首句 + 含关键词/实体的整句，按原文顺序拼接。

    - 不超长：原样返回；
    - 只有一句，或首句本身已超 ``max_chars``：**不压缩**（宁可超预算，也不截半句）；
    - 不命中的句子整句丢弃，命中但放不下的句子跳过（不截断）；
    - 结果只由原文整句组成，不改写、不摘要、不调序。
    """
    original = str(text or '')
    sentences = split_sentences(original)
    total = len(sentences)
    if len(original) <= max_chars:
        return Compressed(original, False, total, total)
    if total <= 1:
        return Compressed(original, False, total, total, oversize=True)
    first = sentences[0]
    if len(first) > max_chars:
        return Compressed(original, False, total, total, oversize=True)
    probes = tuple(dict.fromkeys(list(terms) + list(entities)))
    if not probes:
        # 没有关键词/实体时无从判断哪句重要，保留原文比只留首句更安全。
        return Compressed(original, False, total, total)
    kept: list[str] = [first]
    used = len(first)
    for sentence in sentences[1:]:
        normalized = normalize_text(sentence)
        if not any(probe in normalized for probe in probes):
            continue
        if used + 1 + len(sentence) > max_chars:
            continue
        kept.append(sentence)
        used += 1 + len(sentence)
    if len(kept) == total:
        return Compressed(original, False, total, total)
    return Compressed('\n'.join(kept), True, total, len(kept))


def render_line(item: Item, text: str) -> str:
    """渲染一行上下文：``- [id][kb][stage] 正文（来源：…；日期）``。

    来源标注是硬要求：压缩后仍然带 ``source``（与日期，若有）。
    """
    head = f'- [{item.item_id}]'
    tags = [tag for tag in (item.kb, item.stage if item.stage != 'unknown' else '') if tag]
    if tags:
        head += '[' + '/'.join(tags) + ']'
    meta = [f'来源：{item.source}']
    if item.date:
        meta.append(item.date)
    return f'{head} {text}（{"；".join(meta)}）'


# ================================================================ 选择
@dataclass(frozen=True)
class _Candidate:
    item: Item
    index: int
    kind: str
    score: float
    breakdown: dict[str, float]
    hits: tuple[str, ...]
    entity_hits: tuple[str, ...]
    compressed: Compressed
    line: str
    terms: frozenset[str]

    @property
    def cost(self) -> int:
        return len(self.line)


def _prepare_items(items: Iterable[Any]) -> tuple[Item, ...]:
    if items is None:
        raise SelectionError('items 不能为空对象；空上下文请传空序列')
    if isinstance(items, (str, bytes, Mapping)):
        raise SelectionError('items 必须是条目序列（不是字符串/映射）')
    try:
        values = list(items)
    except TypeError as exc:
        raise SelectionError(f'items 必须是可迭代的条目序列：{items!r}') from exc
    prepared: list[Item] = []
    seen: set[str] = set()
    for index, value in enumerate(values):
        item = Item.from_value(value, index)
        if item.item_id in seen:
            raise SelectionError(f'item_id 重复：{item.item_id}')
        seen.add(item.item_id)
        prepared.append(item)
    return tuple(prepared)


def _as_of_value(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return parse_date(value, field_name='as_of')
    raise SelectionError('as_of 必须是 YYYY-MM-DD 字符串或 date')


def _check_int(value: Any, name: str, *, minimum: int = 0,
               allow_none: bool = False) -> int | None:
    if value is None and allow_none:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise SelectionError(f'{name} 必须是整数')
    if value < minimum:
        raise SelectionError(f'{name} 不能小于 {minimum}')
    return value


def _resolve_as_of(as_of: Any, prepared: Sequence[Item]) -> tuple[date | None, str]:
    explicit = _as_of_value(as_of)
    if explicit is not None:
        return explicit, 'explicit'
    dates = [parsed for parsed in (parse_date(item.date) for item in prepared) if parsed]
    if dates:
        return max(dates), 'corpus_max'
    return None, 'none'


def _metrics_payload(selection: Selection) -> dict[str, Any]:
    return {
        'strategy': selection.strategy,
        'retained_items': selection.retained_items,
        'unique_retained': selection.unique_retained,
        'retention': selection.retention(),
        'unique_retention': selection.unique_retention(),
        'keyword_coverage': round(selection.keyword_coverage, 4),
        'entity_coverage': round(selection.entity_coverage, 4),
        'used_chars': selection.used_chars,
        'budget_used_ratio': selection.budget_used_ratio(),
        'text_chars': selection.text_chars,
        'compression_ratio': selection.compression_ratio(),
        'compressed_items': selection.compressed_items(),
        'distinct_sources': selection.distinct_sources(),
        'max_source_share': selection.max_source_share(),
        'dropped_reasons': selection.dropped_reason_counts(),
    }


def _assemble(*, strategy: str, question: str, budget: int,
              chosen: Sequence[tuple[_Candidate, int]],
              dropped: Sequence[dict[str, Any]], used: int, rendered: str,
              prepared: Sequence[Item], unique_total: int,
              keywords: Sequence[str], entities: Sequence[str],
              as_of: date | None, options: dict[str, Any],
              note: str) -> Selection:
    selected = tuple(
        SelectedItem(
            item_id=candidate.item.item_id, text=candidate.compressed.text,
            source=candidate.item.source, stage=candidate.item.stage,
            kb=candidate.item.kb, date=candidate.item.date, kind=candidate.kind,
            score=candidate.score, rank=rank, compressed=candidate.compressed.compressed,
            oversize=candidate.compressed.oversize,
            sentences_kept=candidate.compressed.sentences_kept,
            sentences_total=candidate.compressed.sentences_total,
            original_chars=len(candidate.item.text),
            chars=len(candidate.compressed.text),
            content_key=dedupe_key(candidate.item.text),
            hits=candidate.hits, entity_hits=candidate.entity_hits,
            breakdown=dict(candidate.breakdown))
        for candidate, rank in chosen)
    joined = normalize_text('\n'.join(item.text for item in selected))
    keyword_hits = tuple(term for term in keywords if term in joined)
    selected_entities: set[str] = set()
    for item in selected:
        selected_entities.update(entities_of(item.text))
    entity_hits = tuple(entity for entity in entities if entity in selected_entities)
    return Selection(
        strategy=strategy, question=question, budget_chars=budget,
        selected=selected, dropped=tuple(dropped), used_chars=used, rendered=rendered,
        items_total=len(prepared), unique_total=unique_total,
        unique_retained=len({item.content_key for item in selected}),
        items_chars=sum(len(item.text) for item in prepared),
        text_chars=sum(item.chars for item in selected),
        original_text_chars=sum(item.original_chars for item in selected),
        keywords=tuple(keywords), keyword_hits=keyword_hits,
        entities=tuple(entities), entity_hits=entity_hits,
        keyword_coverage=(round(len(keyword_hits) / len(keywords), 4)
                          if keywords else 0.0),
        entity_coverage=(round(len(entity_hits) / len(entities), 4)
                         if entities else 0.0),
        as_of=as_of.isoformat() if as_of else '',
        options=dict(options), note=note)


def _dropped_entry(candidate: _Candidate, reason: str,
                   *, duplicate_of: str = '') -> dict[str, Any]:
    payload = {
        'item_id': candidate.item.item_id,
        'index': candidate.index,
        'source': candidate.item.source,
        'kb': candidate.item.kb,
        'kind': candidate.kind,
        'score': candidate.score,
        'original_chars': len(candidate.item.text),
        'reason': reason,
        'reason_text': _DROP_REASONS.get(reason, reason),
    }
    if duplicate_of:
        payload['duplicate_of'] = duplicate_of
    return payload


def select(question: str, items: Iterable[Any], budget: int, *,
           as_of: Any = None, stage: str | None = None,
           max_item_chars: int = MAX_ITEM_CHARS,
           diversity_lambda: float = DIVERSITY_LAMBDA,
           max_source_share: float = MAX_SOURCE_SHARE,
           max_kb_share: float = MAX_KB_SHARE,
           share_min_selected: int = SHARE_MIN_SELECTED,
           overflow: str = 'stop', max_items: int | None = None,
           dedupe: bool = True) -> Selection:
    """按字符预算选择条目。

    :param question: 研究问题（非空字符串）；关键词由 :func:`question_terms` 抽取。
    :param items: ``Item`` 或含 ``text/source/stage/kb/date`` 的映射序列。
    :param budget: 字符预算；``0`` 返回空选择，负数报错。
    :param as_of: 时效参照日；``None`` 时用语料内最新日期（仍确定）。
    :param stage: 当前运营阶段；用于阶段匹配分（不做硬过滤）。
    :param max_item_chars: 抽取式压缩阈值。
    :param diversity_lambda: MMR 的 λ（1.0 = 只看相关性）。
    :param max_source_share: 同一来源占比上限（1.0 = 关闭）；仅多来源时生效。
    :param max_kb_share: 同一知识包占比上限（1.0 = 关闭）；仅多知识包时生效。
    :param share_min_selected: 至少已选多少条后才执行占比上限。
    :param overflow: ``stop`` = 下一条放不下就停止（默认）；``skip`` = 跳过继续填。
    :param max_items: 条数上限（``None`` = 只受预算限制）。
    :param dedupe: 是否合并归一化后完全相同的条目（不占预算）。
    """
    text_question = _text_arg(question, 'question', limit=MAX_QUESTION_CHARS)
    budget_value = _check_int(budget, 'budget', minimum=0)
    max_item_value = _check_int(max_item_chars, 'max_item_chars', minimum=1)
    max_items_value = _check_int(max_items, 'max_items', minimum=1, allow_none=True)
    share_min_value = _check_int(share_min_selected, 'share_min_selected', minimum=1)
    if stage is not None and stage not in STAGES:
        raise SelectionError(f'未知运营阶段：{stage!r}')
    if not isinstance(diversity_lambda, (int, float)) or isinstance(diversity_lambda, bool):
        raise SelectionError('diversity_lambda 必须是 0~1 的数值')
    if not 0.0 <= float(diversity_lambda) <= 1.0:
        raise SelectionError('diversity_lambda 必须在 [0, 1] 内')
    for name, value in (('max_source_share', max_source_share),
                        ('max_kb_share', max_kb_share)):
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise SelectionError(f'{name} 必须是 0~1 的数值')
        if not 0.0 < float(value) <= 1.0:
            raise SelectionError(f'{name} 必须在 (0, 1] 内')
    if overflow not in ('stop', 'skip'):
        raise SelectionError(f'未知填充方式：{overflow!r}')
    if not isinstance(dedupe, bool):
        raise SelectionError('dedupe 必须是布尔值')
    prepared = _prepare_items(items)
    terms = question_terms(text_question)
    entities = entities_of(text_question)
    as_of_date, as_of_source = _resolve_as_of(as_of, prepared)
    options = {
        'stage': stage, 'max_item_chars': max_item_value,
        'diversity_lambda': float(diversity_lambda),
        'max_source_share': float(max_source_share),
        'max_kb_share': float(max_kb_share),
        'share_min_selected': share_min_value,
        'overflow': overflow, 'max_items': max_items_value, 'dedupe': dedupe,
        'as_of_source': as_of_source,
    }
    if not prepared:
        return _assemble(strategy=STRATEGY_SELECTOR, question=text_question,
                         budget=budget_value, chosen=(), dropped=(), used=0,
                         rendered='', prepared=(), unique_total=0,
                         keywords=terms, entities=entities, as_of=as_of_date,
                         options=options,
                         note='没有候选条目：空选择，不代表预算不足')
    source_counts: dict[str, int] = {}
    kb_counts: dict[str, int] = {}
    for item in prepared:
        source_counts[item.source] = source_counts.get(item.source, 0) + 1
        if item.kb:
            kb_counts[item.kb] = kb_counts.get(item.kb, 0) + 1
    source_enabled = len(source_counts) > 1 and float(max_source_share) < 1.0
    kb_enabled = len(kb_counts) > 1 and float(max_kb_share) < 1.0

    def rarity(source: str) -> float:
        total = len(prepared)
        count = source_counts[source]
        return 1.0 if total <= 1 else 1.0 - (count - 1) / (total - 1)

    candidates: list[_Candidate] = []
    for index, item in enumerate(prepared):
        kind = item.effective_kind
        score, breakdown, hits, entity_hits = score_item(
            item, terms=terms, entities=entities, as_of=as_of_date, stage=stage,
            source_rarity=rarity(item.source))
        compressed = compress_text(item.text, terms=terms, entities=entities,
                                   max_chars=max_item_value)
        candidates.append(_Candidate(
            item=item, index=index, kind=kind, score=score, breakdown=breakdown,
            hits=hits, entity_hits=entity_hits, compressed=compressed,
            line=render_line(item, compressed.text), terms=content_terms(item.text)))

    # 去重：完全相同（归一化后）的条目只保留第一条代表，不重复占预算。
    unique: list[_Candidate] = []
    canonical: dict[str, _Candidate] = {}
    duplicates: list[tuple[_Candidate, str]] = []
    for candidate in candidates:
        key = dedupe_key(candidate.item.text)
        first = canonical.get(key)
        if first is None:
            canonical[key] = candidate
            unique.append(candidate)
        elif dedupe:
            duplicates.append((candidate, first.item.item_id))
    if not dedupe:
        unique = list(candidates)

    remaining = list(unique)
    chosen: list[tuple[_Candidate, int]] = []
    used = 0
    lines: list[str] = []
    reasons: dict[str, str] = {}

    def within_caps(candidate: _Candidate) -> bool:
        selected_count = len(chosen)
        if selected_count < share_min_value:
            return True
        after = selected_count + 1
        if source_enabled:
            same = sum(1 for item, _ in chosen if item.item.source == candidate.item.source)
            if (same + 1) / after > float(max_source_share) + 1e-9:
                return False
        if kb_enabled and candidate.item.kb:
            same_kb = sum(1 for item, _ in chosen
                          if item.item.kb == candidate.item.kb)
            if (same_kb + 1) / after > float(max_kb_share) + 1e-9:
                return False
        return True

    def similarity(candidate: _Candidate) -> float:
        """与已选条目的最大内容 Jaccard（MMR-lite 的冗余项）。

        来源/知识包的多样性由**占比上限**负责（硬约束），这里只看内容重叠：
        把来源也塞进相似度会让「换一个来源的无关条目」看起来比「同来源的高分
        条目」更优，实测会选进标题句与页脚，因此刻意不这么做。
        """
        if not chosen:
            return 0.0
        best_jaccard = 0.0
        for item, _ in chosen:
            intersection = len(candidate.terms & item.terms)
            union = len(candidate.terms | item.terms)
            if union:
                best_jaccard = max(best_jaccard, intersection / union)
        return round(best_jaccard, 4)

    while remaining:
        if max_items_value is not None and len(chosen) >= max_items_value:
            for candidate in remaining:
                reasons[candidate.item.item_id] = 'max_items'
            break
        best: _Candidate | None = None
        best_key: tuple[float, float, int] | None = None
        for candidate in remaining:
            if not within_caps(candidate):
                continue
            relevance = candidate.score / 100.0
            mmr = (float(diversity_lambda) * relevance
                   - (1.0 - float(diversity_lambda)) * similarity(candidate))
            key = (-round(mmr, 10), -candidate.score, candidate.index)
            if best_key is None or key < best_key:
                best, best_key = candidate, key
        if best is None:
            for candidate in remaining:
                reasons[candidate.item.item_id] = 'cap_blocked'
            break
        cost = best.cost + (1 if chosen else 0)
        if used + cost > budget_value:
            if overflow == 'stop':
                reasons[best.item.item_id] = 'budget_reached'
                for candidate in remaining:
                    reasons.setdefault(candidate.item.item_id, 'after_stop')
                break
            reasons[best.item.item_id] = 'budget_exhausted'
            remaining.remove(best)
            continue
        chosen.append((best, len(chosen) + 1))
        lines.append(best.line)
        used += cost
        remaining.remove(best)

    chosen_ids = {candidate.item.item_id for candidate, _ in chosen}
    for candidate, first_id in duplicates:
        reasons[candidate.item.item_id] = (
            'duplicate' if first_id in chosen_ids else 'duplicate_of_unselected')

    dropped = tuple(
        _dropped_entry(candidate, reasons[candidate.item.item_id],
                       duplicate_of=next((first for other, first in duplicates
                                          if other.item.item_id == candidate.item.item_id),
                                         ''))
        for candidate in candidates
        if candidate.item.item_id not in chosen_ids)
    note = ('确定性上下文选择：词面打分 + MMR-lite + 抽取式压缩；'
            '未入选不等于不相关，只表示预算/多样性约束下未选')
    if not terms:
        note += '；问题没有可抽取的关键词，关键词分量恒为 0'
    if as_of_source == 'corpus_max':
        note += f'；as_of 未指定，取语料内最新日期 {as_of_date.isoformat()}'
    elif as_of_source == 'none':
        note += '；语料没有日期，时效分统一取中性值'
    if dropped and all(item['reason'] == 'cap_blocked' for item in dropped):
        note += '；预算未用尽：剩余条目全部被来源/知识包占比上限挡住'
    return _assemble(strategy=STRATEGY_SELECTOR, question=text_question,
                     budget=budget_value, chosen=chosen, dropped=dropped, used=used,
                     rendered='\n'.join(lines), prepared=prepared,
                     unique_total=len({dedupe_key(item.text) for item in prepared}),
                     keywords=terms, entities=entities, as_of=as_of_date,
                     options=options, note=note)


def baseline_select(question: str, items: Iterable[Any], budget: int, *,
                    as_of: Any = None, stage: str | None = None,
                    max_item_chars: int = MAX_ITEM_CHARS) -> Selection:
    """基线：**按原顺序截断**，不压缩、不去重、不做多样性约束。

    与 :func:`select` 使用同一套行渲染与同一预算规则（第一条放不下即停止），
    因此两条曲线的差异只来自排序/压缩/多样性，而不是格式开销。
    """
    text_question = _text_arg(question, 'question', limit=MAX_QUESTION_CHARS)
    budget_value = _check_int(budget, 'budget', minimum=0)
    _check_int(max_item_chars, 'max_item_chars', minimum=1)
    if stage is not None and stage not in STAGES:
        raise SelectionError(f'未知运营阶段：{stage!r}')
    prepared = _prepare_items(items)
    terms = question_terms(text_question)
    entities = entities_of(text_question)
    as_of_date, as_of_source = _resolve_as_of(as_of, prepared)
    options = {'stage': stage, 'overflow': 'stop', 'dedupe': False,
               'compression': False, 'diversity': False,
               'as_of_source': as_of_source}
    if not prepared:
        return _assemble(strategy=STRATEGY_BASELINE, question=text_question,
                         budget=budget_value, chosen=(), dropped=(), used=0,
                         rendered='', prepared=(), unique_total=0,
                         keywords=terms, entities=entities, as_of=as_of_date,
                         options=options, note='没有候选条目')

    def rarity(source: str) -> float:
        total = len(prepared)
        count = sum(1 for item in prepared if item.source == source)
        return 1.0 if total <= 1 else 1.0 - (count - 1) / (total - 1)

    candidates: list[_Candidate] = []
    for index, item in enumerate(prepared):
        score, breakdown, hits, entity_hits = score_item(
            item, terms=terms, entities=entities, as_of=as_of_date, stage=stage,
            source_rarity=rarity(item.source))
        sentences_total = len(split_sentences(item.text))
        candidates.append(_Candidate(
            item=item, index=index, kind=item.effective_kind, score=score,
            breakdown=breakdown, hits=hits, entity_hits=entity_hits,
            compressed=Compressed(item.text, False, sentences_total, sentences_total),
            line=render_line(item, item.text), terms=content_terms(item.text)))

    chosen: list[tuple[_Candidate, int]] = []
    reasons: dict[str, str] = {}
    lines: list[str] = []
    used = 0
    stopped = False
    for candidate in candidates:
        if stopped:
            reasons[candidate.item.item_id] = 'after_stop'
            continue
        cost = candidate.cost + (1 if chosen else 0)
        if used + cost > budget_value:
            reasons[candidate.item.item_id] = 'budget_reached'
            stopped = True
            continue
        chosen.append((candidate, len(chosen) + 1))
        lines.append(candidate.line)
        used += cost
    chosen_ids = {candidate.item.item_id for candidate, _ in chosen}
    dropped = tuple(
        _dropped_entry(candidate, reasons[candidate.item.item_id])
        for candidate in candidates
        if candidate.item.item_id not in chosen_ids)
    return _assemble(strategy=STRATEGY_BASELINE, question=text_question,
                     budget=budget_value, chosen=chosen, dropped=dropped, used=used,
                     rendered='\n'.join(lines), prepared=prepared,
                     unique_total=len({dedupe_key(item.text) for item in prepared}),
                     keywords=terms, entities=entities, as_of=as_of_date,
                     options=options, note='基线：按条目原顺序填充，第一条放不下即停止')


def compare(question: str, items: Iterable[Any], *,
            budgets: Sequence[int] = DEFAULT_BUDGETS, as_of: Any = None,
            stage: str | None = None,
            max_item_chars: int = MAX_ITEM_CHARS,
            diversity_lambda: float = DIVERSITY_LAMBDA,
            max_source_share: float = MAX_SOURCE_SHARE,
            max_kb_share: float = MAX_KB_SHARE,
            share_min_selected: int = SHARE_MIN_SELECTED,
            dedupe: bool = True) -> dict[str, Any]:
    """同一语料、同一预算下比较基线与选择器。"""
    prepared = _prepare_items(items)
    question_text = _text_arg(question, 'question', limit=MAX_QUESTION_CHARS)
    budget_values = _parse_budgets(budgets)
    rows: list[dict[str, Any]] = []
    for budget in budget_values:
        baseline = baseline_select(question_text, prepared, budget, as_of=as_of,
                                   stage=stage, max_item_chars=max_item_chars)
        selector = select(question_text, prepared, budget, as_of=as_of, stage=stage,
                          max_item_chars=max_item_chars,
                          diversity_lambda=diversity_lambda,
                          max_source_share=max_source_share,
                          max_kb_share=max_kb_share,
                          share_min_selected=share_min_selected, dedupe=dedupe)
        base = _metrics_payload(baseline)
        chosen = _metrics_payload(selector)
        rows.append({
            'budget_chars': budget,
            'baseline': base,
            'selector': chosen,
            'delta': {
                'retained_items': chosen['retained_items'] - base['retained_items'],
                'unique_retained': chosen['unique_retained'] - base['unique_retained'],
                'unique_retention': round(
                    chosen['unique_retention'] - base['unique_retention'], 4),
                'keyword_coverage': round(
                    chosen['keyword_coverage'] - base['keyword_coverage'], 4),
                'entity_coverage': round(
                    chosen['entity_coverage'] - base['entity_coverage'], 4),
                'used_chars': chosen['used_chars'] - base['used_chars'],
            },
        })
    sources: dict[str, int] = {}
    kinds: dict[str, int] = {}
    for item in prepared:
        sources[item.source] = sources.get(item.source, 0) + 1
        kinds[item.kind or item.effective_kind] = kinds.get(
            item.kind or item.effective_kind, 0) + 1
    return {
        'schema': SCHEMA,
        'question': question_text,
        'budgets': list(budget_values),
        'items_total': len(prepared),
        'unique_total': len({dedupe_key(item.text) for item in prepared}),
        'items_chars': sum(len(item.text) for item in prepared),
        'sources': dict(sorted(sources.items())),
        'kinds': dict(sorted(kinds.items())),
        'rows': rows,
        'options': {
            'max_item_chars': max_item_chars,
            'diversity_lambda': float(diversity_lambda),
            'max_source_share': float(max_source_share),
            'max_kb_share': float(max_kb_share),
            'share_min_selected': share_min_selected,
            'dedupe': dedupe,
            'stage': stage,
        },
        'note': ('词面口径对比：关键词为 CJK 2-gram + 英文词 + 数字，无嵌入、无模型；'
                 '保留率按条目计，unique 口径按归一化文本去重后计。'),
    }


def _parse_budgets(value: str | Sequence[int]) -> tuple[int, ...]:
    if isinstance(value, str):
        parts = [part.strip() for part in value.replace('，', ',').split(',')]
        raw: Sequence[Any] = [part for part in parts if part]
    else:
        raw = list(value)
    budgets: list[int] = []
    for item in raw:
        try:
            number = int(item)
        except (TypeError, ValueError) as exc:
            raise SelectionError(f'预算必须是整数：{item!r}') from exc
        if number <= 0:
            raise SelectionError(f'预算必须为正整数：{number}')
        budgets.append(number)
    if not budgets:
        raise SelectionError('至少需要一个预算')
    return tuple(sorted(set(budgets)))


# ================================================================ 语料装载
def _host(url: str) -> str:
    try:
        return (urlsplit(str(url)).hostname or '').lower()
    except ValueError:
        return ''


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding='utf-8'))


def live_pack_items(pack_dirs: Iterable[str | Path], *,
                    stage: str = 'unknown') -> tuple[tuple[Item, ...], list[str]]:
    """从事件包目录装载条目：事实文本 + 站点 host + 事实类型。

    事件包没有知识包概念，``kb`` 留空；``published_at`` 缺失时 ``date`` 留空
    （时效分取中性值），不臆造日期。
    """
    from .context_recall import PackLoadError, load_fact_pack

    items: list[Item] = []
    notes: list[str] = []
    kind_map = {'meta': 'meta', 'noise': 'noise'}
    for order, entry in enumerate(pack_dirs, start=1):
        path = Path(entry)
        try:
            pack = load_fact_pack(path)
        except PackLoadError as exc:
            notes.append(f'跳过事件包 {path}：{exc}')
            continue
        url = ''
        published = ''
        evidence_path = path / 'evidence.json'
        if evidence_path.is_file():
            try:
                evidence = _read_json(evidence_path)
            except (OSError, ValueError) as exc:
                notes.append(f'{path} 的 evidence.json 不可用：{exc}')
                evidence = {}
            event = evidence.get('event') if isinstance(evidence, Mapping) else None
            if isinstance(event, Mapping):
                url = str(event.get('url') or '')
                published = str(event.get('published_at') or '')
        date_text = published[:10] if _DATE_HEAD_RE.match(published[:10] or '') else ''
        if not date_text:
            notes.append(f'{pack.event_id} 没有发布时间：时效分取中性值')
        source = _host(url) or pack.event_id
        for fact in pack.facts:
            items.append(Item(
                item_id=f'p{order}-{fact.fact_id}', text=fact.text, source=source,
                stage=stage, kb='', date=date_text,
                kind=kind_map.get(fact.fact_type, 'fact')))
    return tuple(items), notes


def knowledge_seed_items(root: str | Path) -> tuple[tuple[Item, ...], list[str]]:
    """从 ``business_knowledge/seeds`` 装载知识单元 / 案例 / 玩家需求条目。"""
    from business_knowledge.cases import load_cases
    from business_knowledge.player_needs import load_needs
    from business_knowledge.store import load_units

    seeds = Path(root) / 'business_knowledge' / 'seeds'
    items: list[Item] = []
    notes: list[str] = []
    units_path = seeds / 'taptap-v4.05.1.jsonl'
    if units_path.is_file():
        for unit in load_units(units_path):
            constraints = '；'.join(unit.constraints) or '无'
            items.append(Item(
                item_id=unit.knowledge_id,
                text=f'{unit.topic}：{unit.mechanism} 约束：{constraints}',
                source=_host(unit.source_url) or '官方来源',
                stage=unit.applicable_stage[0], kb=unit.kb,
                date=unit.review_date, kind='mechanism'))
    else:
        notes.append(f'缺少知识单元种子：{units_path}')
    cases_path = seeds / 'taptap-cases-v4.05.3.jsonl'
    if cases_path.is_file():
        for case in load_cases(cases_path):
            mechanisms = '；'.join(case.reusable_mechanisms) or '未记录'
            source = _host(case.sources[0].get('url', '')) if case.sources else ''
            items.append(Item(
                item_id=case.case_id,
                text=f'{case.title}：{case.business_goal}；可复用机制：{mechanisms}',
                source=source or '公开案例', stage='unknown', kb='CASE',
                date=case.review_date, kind='case'))
    else:
        notes.append(f'缺少案例种子：{cases_path}')
    needs_path = seeds / 'taptap-needs-v4.05.4.jsonl'
    if needs_path.is_file():
        for need in load_needs(needs_path):
            source = _host(need.sources[0].get('url', '')) if need.sources else ''
            items.append(Item(
                item_id=need.need_id, text=need.statement, source=source or '官方页面',
                stage='unknown', kb='NEED', date=need.review_date, kind='need'))
    else:
        notes.append(f'缺少玩家需求种子：{needs_path}')
    return tuple(items), notes


# ---------------------------------------------------------------- 合成语料
SYNTHETIC_QUESTION = '首次开放预约和首发时，首页推荐会给出多少曝光？'
SYNTHETIC_AS_OF = '2026-12-04'


def synthetic_items() -> tuple[Item, ...]:
    """合成语料：机制 / 约束 / 陈述 / 案例 / 需求 / 噪声混合，含超长条目。

    刻意让案例、旧日期与页脚条目排在前面，用来检验类型权重、时效与关键词
    是否真的改变排序；它不是任何真实站点的样本。
    """
    rows = (
        # 原始顺序刻意「不友好」：噪声、案例、旧条目排前面，用来检验排序是否真的
        # 把机制/约束与新鲜条目提前，而不是靠语料本身已经排好序。
        ('s11', '版权所有 © 2026 TapTap；沪ICP备00000000号；页面内容仅供参考。',
         'taptap.cn', 'unknown', '', '2026-01-01', 'noise'),
        ('s04', '2026 TapTap 游戏发布会：用「片单 + 直播 + 站内专题」把站外关注导到'
                '具体游戏的预约与测试动作；效果数据未公开。',
         'taptap.cn', 'unknown', 'CASE', '2026-07-02', 'case'),
        ('s10', '早期首页推荐规则：按曝光转化率调整倾斜，版本更新不重复扶持。',
         'taptap.cn', 'first_launch', 'KB02', '2025-01-10', 'mechanism'),
        ('s09', '2026 TapTap 试玩节：以试玩 Demo 招募为核心，用站内专题与创作者内容'
                '承接预约转化；官方未公布转化率。',
         'taptap.cn', 'testing', 'CASE', '2026-06-01', 'case'),
        ('s05', '玩家希望用编辑精选、排行榜与预约入口发现自己想玩的游戏，'
                '而不是逐个逛商店。',
         'taptap.io', 'unknown', 'NEED', '2026-12-04', 'need'),
        ('s03', '「今日游戏」栏目承载首曝、测试、首发、更新、折扣等关键节点曝光；'
                '按规范配置即可获得栏目基础曝光。',
         'taptap.cn', 'testing', 'KB02', '2026-09-01', 'fact'),
        ('s13', '上架资质约束：版号、备案与隐私政策缺一不可；资质不全不得开放下载。',
         'developer.taptap.cn', 'first_launch', 'KB12', '2026-03-01', 'constraint'),
        ('s14', '编辑推荐由人工评审，不承诺固定曝光量，也不与商业合作挂钩。',
         'taptap.cn', 'long_term', 'KB02', '2026-10-20', 'fact'),
        ('s02', '扶持约束：无需申请、系统自动配置；仅首次开放预约与首发各一次，'
                '版本更新或重复发布不适用；倾斜幅度不是固定曝光量承诺。',
         'developer.taptap.cn', 'reservation', 'KB02', '2026-11-20', 'constraint'),
        ('s01', '冷启动首页推荐扶持：首次开放预约和首发时，系统自动在首页推荐给予曝光流量倾斜；'
                '倾斜幅度按曝光转化率动态调整，持续约 3 天后转入自然推荐。',
         'developer.taptap.cn', 'reservation', 'KB02', '2026-11-20', 'mechanism'),
        ('s12', '详情页配置会影响同一曝光下的预约与下载转化率。'
                '首发当天的详情页素材、截图与社区讨论质量都会改变转化率，'
                '从而影响后续首页推荐的倾斜幅度。'
                '版本更新或重复发布不适用首曝扶持，运营需要在首发前完成素材与预约里程碑配置。'
                '活动中心与新版本详情页提供额外曝光位，但同样不承诺固定曝光量，'
                '配置前需要确认版本计划与资质状态。'
                '预约页的素材完整度也会影响首发当天的转化率，建议在开放预约前完成素材审核。',
         'developer.taptap.cn', 'first_launch', 'KB02', '2026-11-25', 'mechanism'),
        ('s06', '预约里程碑按阶段解锁奖励：达成后详情页自动展示进度，奖励在达成时发放。',
         'developer.taptap.cn', 'reservation', 'KB05', '2026-10-15', 'mechanism'),
        ('s07', '里程碑奖励每档只能配置一次；修改档位会重置已达成进度，需要重新审核。',
         'developer.taptap.cn', 'reservation', 'KB05', '2026-10-15', 'constraint'),
        ('s08', '指标口径：曝光、点击、预约、下载分别统计，聚合指标不能跨口径相加。',
         'developer.taptap.cn', 'long_term', 'KB11', '2026-08-10', 'fact'),
    )
    return tuple(Item(item_id=row[0], text=row[1], source=row[2], stage=row[3],
                      kb=row[4], date=row[5], kind=row[6]) for row in rows)


PACK_QUESTION = '感谢庆典直播和奖励发放时间是什么时候？'
KNOWLEDGE_QUESTION = '新游上架需要哪些资质，社区内容红线怎么判定？'


# ================================================================ 演示与报告
def _corpus_block(name: str, label: str, question: str,
                  items: Sequence[Item], *, as_of: str, budgets: Sequence[int],
                  notes: Sequence[str] = ()) -> dict[str, Any]:
    result = compare(question, items, budgets=budgets, as_of=as_of)
    example_budget = budgets[len(budgets) // 2]
    selector = select(question, items, example_budget, as_of=as_of)
    baseline = baseline_select(question, items, example_budget, as_of=as_of)
    return {
        'name': name, 'label': label,
        'as_of': as_of,
        **result,
        'notes': list(notes),
        'example_budget': example_budget,
        'example': {
            'budget_chars': example_budget,
            'selector_rendered': selector.rendered,
            'baseline_rendered': baseline.rendered,
            'selector_ids': [item.item_id for item in selector.selected],
            'baseline_ids': [item.item_id for item in baseline.selected],
            'selector_compressed': [
                {'item_id': item.item_id, 'original_chars': item.original_chars,
                 'chars': item.chars, 'sentences_kept': item.sentences_kept,
                 'sentences_total': item.sentences_total}
                for item in selector.selected if item.compressed],
        },
    }


def run_demo(root: str | Path | None = None, out_dir: str | Path = DEFAULT_OUT_DIR, *,
             budgets: Sequence[int] = DEFAULT_BUDGETS,
             as_of: str = SYNTHETIC_AS_OF) -> dict[str, Any]:
    """离线跑三组语料（合成 / 2 个真实事件包 / 业务知识库 seeds），写出产物。"""
    base = Path(root) if root is not None else Path(__file__).resolve().parents[1]
    budget_values = _parse_budgets(budgets)
    corpora: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []

    corpora.append(_corpus_block(
        'synthetic', '合成语料（机制/约束/案例/需求/噪声混合，含超长条目）',
        SYNTHETIC_QUESTION, synthetic_items(), as_of=as_of, budgets=budget_values))

    pack_dirs = sorted(path for path in base.glob(LIVE_PACK_GLOB)
                       if (path / 'final.json').is_file())
    if pack_dirs:
        items, notes = live_pack_items(pack_dirs)
        if items:
            corpora.append(_corpus_block(
                'live-packs', '真实事件包（live-20261203 的 2 个 pack facts）',
                PACK_QUESTION, items, as_of=as_of, budgets=budget_values, notes=notes))
        else:
            skipped.append({'name': 'live-packs', 'reason': '事件包里没有可用事实'})
    else:
        skipped.append({'name': 'live-packs', 'reason': f'没有匹配 {LIVE_PACK_GLOB}'})

    seeds = base / 'business_knowledge' / 'seeds'
    if (seeds / 'taptap-v4.05.1.jsonl').is_file():
        items, notes = knowledge_seed_items(base)
        if items:
            corpora.append(_corpus_block(
                'knowledge-seeds', '业务知识库 seeds（32 单元 + 4 案例 + 10 需求）',
                KNOWLEDGE_QUESTION, items, as_of=as_of, budgets=budget_values,
                notes=notes))
        else:
            skipped.append({'name': 'knowledge-seeds', 'reason': '种子文件为空'})
    else:
        skipped.append({'name': 'knowledge-seeds', 'reason': '缺少知识库种子文件'})

    result = {
        'schema': SCHEMA,
        'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'run': {
            'command': 'python -X utf8 -m research.context_selector --out ' + str(out_dir),
            'root': str(base),
            'budgets': list(budget_values),
            'as_of': as_of,
            'network_calls': 0,
            'model_calls': 0,
            'embeddings': 0,
        },
        'corpora': corpora,
        'skipped': skipped,
        'note': ('词面口径演示：无嵌入、无模型、未联网；'
                 '数字只说明预算内条目与关键词的字面覆盖，不代表语义相关性。'),
    }
    json_path, markdown_path = write_evaluation(result, out_dir)
    result['artifacts'] = {'json': str(json_path), 'markdown': str(markdown_path)}
    return result


def _fmt(value: float) -> str:
    return f'{value:.3f}'


def _render_table(block: Mapping[str, Any]) -> list[str]:
    lines = ['| 预算 | 基线唯一保留 | 基线关键词覆盖 | 选择器唯一保留 | '
             '选择器关键词覆盖 | Δ关键词覆盖 | 选择器用量 | 压缩条数 |',
             '| --- | --- | --- | --- | --- | --- | --- | --- |']
    for row in block.get('rows') or []:
        base = row['baseline']
        chosen = row['selector']
        lines.append(
            f"| {row['budget_chars']} | {base['unique_retained']}/"
            f"{block.get('unique_total', 0)} ({_fmt(base['unique_retention'])}) | "
            f"{_fmt(base['keyword_coverage'])} | {chosen['unique_retained']}/"
            f"{block.get('unique_total', 0)} ({_fmt(chosen['unique_retention'])}) | "
            f"{_fmt(chosen['keyword_coverage'])} | "
            f"{row['delta']['keyword_coverage']:+.3f} | "
            f"{chosen['used_chars']} | {chosen['compressed_items']} |")
    return lines


def _render_counts(counts: Mapping[str, int]) -> str:
    return '、'.join(f'{name}({count})' for name, count in counts.items()) or '无'


def _render_corpus(block: Mapping[str, Any], lines: list[str]) -> None:
    lines += [f"## {block.get('name')}：{block.get('label')}", '',
              f"- 问题：{block.get('question')}",
              f"- 条目：{block.get('items_total')} 条（唯一 "
              f"{block.get('unique_total')}）/ 原文 {block.get('items_chars')} 字",
              f"- 来源：{_render_counts(block.get('sources') or {})}",
              f"- 类型：{_render_counts(block.get('kinds') or {})}",
              f"- 时效参照日：{block.get('as_of')}"]
    for note in block.get('notes') or []:
        lines.append(f'- 备注：{note}')
    lines += ['', '### 指标', ''] + _render_table(block) + ['']
    example = block.get('example') or {}
    if example:
        lines += [f"### 示例（预算 {example.get('budget_chars')}）", '',
                  '基线（按原顺序截断）：', '', '```text',
                  example.get('baseline_rendered') or '（空）', '```', '',
                  '选择器（词面打分 + MMR-lite + 抽取式压缩）：', '', '```text',
                  example.get('selector_rendered') or '（空）', '```', '']
        compressed = example.get('selector_compressed') or []
        if compressed:
            lines.append('压缩条目：')
            for item in compressed:
                lines.append(
                    f"- `{item['item_id']}` {item['original_chars']} → "
                    f"{item['chars']} 字（保留 {item['sentences_kept']}/"
                    f"{item['sentences_total']} 句）")
            lines.append('')


def render_report(result: Mapping[str, Any]) -> str:
    """演示报告（Markdown）：方法、指标、逐语料数字、示例与局限。"""
    run = result.get('run') or {}
    lines = [
        '# V4.17 动态上下文选择（确定性打分 + MMR-lite + 抽取式压缩）', '',
        '> 这是一次**词面**上下文选择实验：无嵌入、无模型、无联网。',
        '> 保留率与关键词覆盖只说明「预算内塞进了多少字面命中」，',
        '> 不代表语义相关性，也不代表条目真的回答了问题。', '',
        '## 0. 运行信息', '',
        f"- 语料：{len(result.get('corpora') or [])} 组"
        f"（跳过 {len(result.get('skipped') or [])} 组）",
        f"- 预算（字符）：{', '.join(str(item) for item in run.get('budgets') or [])}",
        f"- 时效参照日：{run.get('as_of')}",
        f"- 生成时间：{result.get('generated_at')}",
        f"- 命令：`{run.get('command')}`",
        '- 数据来源：合成语料 + `data/v4/research/live-20261203` 的 2 个真实事件包'
        ' + `business_knowledge/seeds`；**未联网、未调用模型、未做嵌入**。',
    ]
    if result.get('skipped'):
        lines += ['', '被跳过的语料：']
        for item in result['skipped']:
            lines.append(f"- `{item['name']}` → {item['reason']}")
    lines += [
        '', '## 1. 指标定义', '',
        '- **基线** = 按条目原顺序填充，第一条放不下即停止；不压缩、不去重、'
        '不做多样性约束。',
        '- **选择器** = 词面打分排序 → 贪心 + MMR-lite → 按字符预算填充 '
        '→ 超长条目抽取式压缩。',
        '- **唯一保留** = 归一化后不同文本的保留条数 / 语料唯一条数；'
        '重复条目（两个站点转载同一句）不重复计数。',
        '- **关键词覆盖** = 问题关键词（CJK 2-gram / 英文词 / 数字）在保留文本中'
        '按字面出现的比例。',
        '- **用量** = `len("\\n".join(渲染行))`，包含来源标注；两条策略用同一格式，'
        '所以差异只来自排序/压缩/多样性。',
        '- 两条策略使用同一预算规则（放不下即停）与同一时效参照日。', '',
        '### 打分权重（常量，见 `research/context_selector.py`）', '',
        '| 分量 | 权重 | 说明 |', '| --- | --- | --- |',
        f"| keyword | {SCORE_WEIGHTS['keyword']:.2f} | 问题关键词在条目文本中的覆盖率 |",
        f"| entity | {SCORE_WEIGHTS['entity']:.2f} | 实体（书名号/引号/英文词/数字）重叠 |",
        f"| type | {SCORE_WEIGHTS['type']:.2f} | 机制/约束 1.0 > 陈述 0.7 > 需求 0.6 "
        '> 案例 0.4 > 模板 0.2 > 噪声 0.0 |',
        f"| recency | {SCORE_WEIGHTS['recency']:.2f} | 30 天内满分，365 天后 "
        f"{RECENCY_FLOOR}，中间线性 |",
        f"| stage | {SCORE_WEIGHTS['stage']:.2f} | 阶段精确命中 1.0 / unknown 0.5 / 错配 0 |",
        f"| source_rarity | {SCORE_WEIGHTS['source_rarity']:.2f} | 来源条目越少略加分 |",
        '',
        f'MMR：λ={DIVERSITY_LAMBDA}；同一来源占比上限 {MAX_SOURCE_SHARE}，'
        f'同一知识包上限 {MAX_KB_SHARE}（仅多来源/多知识包时生效）。', '',
    ]
    for block in result.get('corpora') or []:
        _render_corpus(block, lines)
    lines += [
        '## 局限（必须与数字一起读）', '',
        '1. **不是语义模型**：没有嵌入、没有向量相似度、没有模型打分。'
        '关键词是 2-gram，同义表达（「流量扶持」vs「曝光倾斜」）不会被识别，'
        '而「首页」会同时命中「首页推荐」与「首页活动」。',
        '2. **关键词/实体打分有偏**：覆盖率奖励「字面重复多」的条目，'
        '长条目更容易命中；实体只认书名号/引号/英文词/数字，代词与简称不会被归一。',
        '3. **类型权重依赖 kind**：结构化数据应显式给 kind；缺省时 '
        '`infer_kind` 用词表猜测（例如含「仅」就判成约束），猜测会错。',
        '4. **抽取式压缩会丢约束句**：压缩只保留首句 + 含关键词的句子，'
        '不含关键词的免责声明/约束会被整句丢掉——这是关键词选句的固有风险，'
        '生产使用应提高阈值或对约束句单独保护。',
        '5. **保留率是条目口径**：一条 15 字的页脚和一条 300 字的机制都记 1 条；'
        '因此同时看唯一保留、关键词覆盖与用量，不能只看保留率。',
        '6. **占比上限可能让预算用不完**：多样性优先于填满；'
        '当剩余条目都被上限挡住时会提前停止（`cap_blocked`）。',
        '7. **字符预算 ≠ token 预算**：`CHARS_PER_TOKEN` 只是粗换算。',
        '8. **合成语料不是真实样本**：它的结论只能说明实现行为，不能外推到真实运营。',
        '',
        '## 复现', '',
        '```bash',
        'python -X utf8 -m research.context_selector \\',
        f'  --out {DEFAULT_OUT_DIR}',
        '',
        'python -m unittest research.tests.test_context_selector',
        'python -m compileall -q research/context_selector.py',
        '```',
    ]
    return '\n'.join(lines) + '\n'


def write_evaluation(result: Mapping[str, Any], out_dir: str | Path) -> tuple[Path, Path]:
    """写出 ``selector.json`` + ``report.md``（目录不存在时创建）。"""
    folder = Path(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    json_path = folder / 'selector.json'
    markdown_path = folder / 'report.md'
    atomic_write_json(json_path, dict(result))
    atomic_write_text(markdown_path, render_report(result))
    return json_path, markdown_path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='V4.17 动态上下文选择：离线对比演示（无模型、无联网）')
    parser.add_argument('--out', default=DEFAULT_OUT_DIR, help='输出目录')
    parser.add_argument('--root', default=None, help='仓库根目录（默认按模块位置推断）')
    parser.add_argument('--budgets', default=','.join(str(item) for item in DEFAULT_BUDGETS),
                        help='字符预算，逗号分隔')
    parser.add_argument('--as-of', default=SYNTHETIC_AS_OF, help='时效参照日 YYYY-MM-DD')
    args = parser.parse_args(argv)
    try:
        budgets = _parse_budgets(args.budgets)
        result = run_demo(args.root, args.out, budgets=budgets, as_of=args.as_of)
    except SelectionError as exc:
        print(f'参数或输入无效：{exc}', file=sys.stderr)
        return 2
    print(f"语料 {len(result.get('corpora') or [])} 组，"
          f"跳过 {len(result.get('skipped') or [])} 组")
    for block in result.get('corpora') or []:
        for row in block.get('rows') or []:
            print(f"  {block.get('name'):<16} 预算 {row['budget_chars']:>5}："
                  f"基线唯一保留 {_fmt(row['baseline']['unique_retention'])}"
                  f" / 关键词 {_fmt(row['baseline']['keyword_coverage'])}；"
                  f"选择器 {_fmt(row['selector']['unique_retention'])}"
                  f" / {_fmt(row['selector']['keyword_coverage'])}"
                  f"（Δ {row['delta']['keyword_coverage']:+.3f}）")
    artifacts = result.get('artifacts') or {}
    print(f"报告：{artifacts.get('markdown')}")
    print(f"数据：{artifacts.get('json')}")
    return 0


__all__ = [
    'CHARS_PER_TOKEN', 'DIVERSITY_LAMBDA', 'DEFAULT_BUDGETS', 'DEFAULT_OUT_DIR',
    'KINDS', 'KIND_WEIGHTS', 'MAX_ITEM_CHARS', 'MAX_KB_SHARE', 'MAX_SOURCE_SHARE',
    'SCHEMA', 'SCORE_WEIGHTS', 'SHARE_MIN_SELECTED', 'STRATEGY_BASELINE',
    'STRATEGY_SELECTOR', 'Compressed', 'Item', 'Selection', 'SelectionError',
    'SelectedItem', 'baseline_select', 'budget_from_tokens', 'compare',
    'compress_text', 'content_terms', 'dedupe_key', 'entities_of', 'infer_kind',
    'knowledge_seed_items', 'live_pack_items', 'main', 'normalize_text',
    'parse_date', 'question_terms', 'recency_score', 'render_line', 'render_report',
    'run_demo', 'score_item', 'select', 'split_sentences', 'stage_match',
    'synthetic_items', 'write_evaluation',
]

if __name__ == '__main__':
    raise SystemExit(main())
