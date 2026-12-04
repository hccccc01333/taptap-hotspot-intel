"""V4.09 上下文事实保留率：预算受限时到底保住了多少已验证事实。

这一层只回答一个问题：**给一个字符预算，事件包里的已验证事实留下了几条、
丢了哪些、为什么丢。** 它把「有效事实召回率」变成可复算的数字，同时把它的
解释边界写死。

做法是确定性的（不联网、不调用模型）：

1. ground truth 是事件包 ``final.parsed.facts``：这些是打包时通过**逐字引文核验**
   才写进 ``facts`` 的条目（见 :mod:`research.pack`），因此可以作为「已验证事实」
   的计数基准；
2. 基线 A：按正文顺序拼接事实，**下一个放不下就截断**（后续事实一条不留）；
3. 改进 B：按「事实类型 + 问题/标题词面重叠」排序，**先按归一化文本去重**，
   再逐条填入预算（放不下的跳过、继续尝试后面的短事实）；
4. 两种策略都输出：保留事实数、保留率、字符用量，以及**逐条被丢弃事实与原因**。

**边界（必须与数字一起读）**

- 保留率是**数量**口径：它不判断事实是否有用、是否回答研究问题、是否互相矛盾。
  同样一条「请在手机上点击确认登录」和一条「版本将于10月24日19:30上线」都记 1 条。
- 因此模块另给**实质事实保留率**：同样两个口径都算，但只数
  ``date/change/number/statement``，把 ``meta``（模板句/免责声明/致谢）与
  ``noise``（页脚/导航/推广）排除。两个数一起看，才能区分「多留了几条」与
  「多留了几条有用的」。
- 保留率**不是语义召回**：没有嵌入、没有相似度、没有模型打分；「排序」只是
  关键词与类型启发式，可能把真正重要的事实排到后面。
- 只压缩**事实**，不压缩证据正文；``quote`` 只用于身份匹配与去重键，不计入预算
  （计入时的用量在包里以 ``facts_chars_with_quote`` 单独给出）。
- 字符预算不是模型 token 预算：这里不做分词、不按 token 折算。
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from acquisition.model import DATE_RE
from context.file_io import atomic_write_json, atomic_write_text

from .model import normalize_text

RECALL_SCHEMA = 'research-context-recall-v0.1'
FINAL_FILE = 'final.json'
EVIDENCE_FILE = 'evidence.json'
REPORT_FILE = 'report.md'
RESULT_FILE = 'recall.json'
#: 默认预算：与任务书一致；现有真实事件包的事实总量远小于这三档。
DEFAULT_BUDGETS = (1000, 2000, 4000)

#: 事实类型（确定性判定，顺序即判定优先级）。
FACT_TYPES = ('date', 'change', 'number', 'statement', 'meta', 'noise')
#: 低价值类型：模板句与页脚导航。它们仍是「已验证事实」，但不是情报增量，
#: 因此单独统计「实质事实保留率」，避免纯数量口径被噪声占位撑高。
LOW_VALUE_TYPES = ('meta', 'noise')
#: 类型权重：日期/变更承载「何时、变了什么」，数量级次之，模板与噪声最低。
_TYPE_WEIGHT = {'date': 3, 'change': 3, 'number': 2,
                'statement': 1, 'meta': 1, 'noise': 0}
#: 问题关键词命中与标题命中的上限：避免长句靠字数堆分。
_QUESTION_HIT_CAP = 6
_HEADLINE_HIT_CAP = 3

_ORDERS = ('body', 'priority')
_FILL_MODES = ('stop', 'skip')

_STRATEGIES: dict[str, dict[str, Any]] = {
    'A': {'order': 'body', 'dedupe': False, 'fill': 'stop',
          'label': '基线 A：正文顺序 + 截止截断'},
    'B': {'order': 'priority', 'dedupe': True, 'fill': 'skip',
          'label': '改进 B：类型/关键词优先 + 去重 + 填充'},
    'B_order_only': {'order': 'priority', 'dedupe': False, 'fill': 'stop',
                     'label': '消融：只换排序（不参与选型）'},
    'B_order_dedupe': {'order': 'priority', 'dedupe': True, 'fill': 'stop',
                       'label': '消融：排序 + 去重（不参与选型）'},
}
#: 报告里作为方案对照的策略。
REPORTED_STRATEGIES = ('A', 'B')
#: 只用于拆解增益来源的消融策略。
ABLATION_STRATEGIES = ('B_order_only', 'B_order_dedupe')

_DROP_REASONS = {
    'budget_reached': '预算不足（截断点：该条及其后全部未进上下文）',
    'budget_exhausted': '预算不足（跳过该条，继续尝试后面的）',
    'after_truncation': '截断点之后，未参与预算判断',
    'duplicate': '与已保留事实归一化后重复（信息已被同一文本覆盖）',
    'duplicate_of_dropped': '重复，但其代表事实没有进预算',
}

#: 页脚/导航/推广片段：整条没有情报价值。只放明确的短语，避免误伤正文。
_NOISE_PREFIXES = ('请在', '点击', 'APP玩家', '扫描', '扫码', '首页', '下载',
                   '登录', '注册', 'Copyright', '©')
_NOISE_PHRASES = ('版权所有', 'ICP备', '沪ICP', '网文许字', '确认登录', '专属福利',
                  '登录抽大奖', '福利领不停', '二维码', '扫码关注', '跳到导航',
                  '下一页', 'WIKI编辑组', '最新编辑', '阅读：', '客服电话', '备案号')
#: 模板句/免责声明/致谢：是真实事实，但通常不是本次事件的信息增量。
_META_PREFIXES = ('*', '以下', '最后', '感谢大家', '注：', '备注：', '说明：',
                  '本文', '本文件', '如需', '更多')
_META_PHRASES = ('不代表', '以此为准', '请以届时', '仅供参考', '以官方公告为准', '不构成')
#: 变更类动词：承载「做了什么改变」。
_CHANGE_RE = re.compile(
    r'开启|上线|发布|公布|宣布|更新|调整|新增|实装|进行|发放|联动|结束|延期|'
    r'取消|修复|回退|登陆|发售|收录|介绍|提供|加入|采用|开放|截止|开始|停止|'
    r'下架|确认|回应|承认|否认|透露')
_NUMBER_RE = re.compile(r'\d')
_TIME_RE = re.compile(r'\d{1,2}\s*[:：]\s*\d{2}')
#: 问句里的疑问成分先剔除，剩下的 2-gram 才算「问题关键词」。
_QUESTION_TOKENS = ('是否', '什么', '哪些', '怎么', '如何', '为什么', '多少',
                    '何时', '哪个', '请问', '？', '?', '吗', '呢', '。')
#: watch_next 里的固定模板，不是研究问题。
_BOILERPLATE_QUESTION_TOKENS = ('无未回答问题', '运营确认')


class PackLoadError(ValueError):
    """事件包无法读取或结构不符合契约（缺 ``final.json``、坏 JSON、无 ``parsed``）。"""


@dataclass(frozen=True)
class FactItem:
    """一条已验证事实；``index`` 是它在 ``final.parsed.facts`` 里的正文顺序。"""

    fact_id: str
    index: int
    text: str
    quote: str
    question_id: str
    section: str
    fact_type: str
    score: int
    question_hits: int
    headline_hits: int
    dedupe_key: str

    def as_dict(self) -> dict[str, Any]:
        return {'fact_id': self.fact_id, 'index': self.index, 'text': self.text,
                'quote': self.quote, 'question_id': self.question_id,
                'section': self.section, 'fact_type': self.fact_type,
                'score': self.score, 'question_hits': self.question_hits,
                'headline_hits': self.headline_hits}


@dataclass(frozen=True)
class FactPack:
    """一个事件包的事实视图：ground truth + 优先级信号。"""

    event_id: str
    pack_dir: Path
    headline: str
    facts: tuple[FactItem, ...]
    questions: tuple[str, ...]
    question_bigrams: frozenset[str]
    headline_bigrams: frozenset[str]
    notes: tuple[str, ...]

    @property
    def facts_chars(self) -> int:
        return sum(len(item.text) for item in self.facts)

    @property
    def facts_chars_with_quote(self) -> int:
        return sum(len(item.text) + len(item.quote) for item in self.facts)

    @property
    def substantive_total(self) -> int:
        """实质事实数（排除模板句与页脚导航）。"""
        return sum(1 for item in self.facts if item.fact_type not in LOW_VALUE_TYPES)

    def type_counts(self) -> dict[str, int]:
        counts = {name: 0 for name in FACT_TYPES}
        for item in self.facts:
            counts[item.fact_type] += 1
        return counts

    def as_dict(self) -> dict[str, Any]:
        return {'event_id': self.event_id, 'pack_dir': str(self.pack_dir),
                'headline': self.headline, 'facts_total': len(self.facts),
                'substantive_total': self.substantive_total,
                'facts_chars': self.facts_chars,
                'facts_chars_with_quote': self.facts_chars_with_quote,
                'fact_types': self.type_counts(),
                'questions': list(self.questions), 'notes': list(self.notes)}


@dataclass(frozen=True)
class Selection:
    """一次预算分配的结果：留下什么、丢掉什么、花了多少字符。"""

    label: str
    order: str
    dedupe: bool
    fill: str
    budget_chars: int
    retained: tuple[FactItem, ...]
    covered_facts: int
    substantive_facts: int
    by_type: dict[str, int]
    dropped: tuple[dict[str, Any], ...]
    used_chars: int
    rendered: str

    @property
    def retained_ids(self) -> tuple[str, ...]:
        return tuple(item.fact_id for item in self.retained)

    def retention(self, facts_total: int) -> float:
        return round(self.covered_facts / facts_total, 4) if facts_total else 0.0

    def substantive_retention(self, substantive_total: int) -> float:
        return (round(self.substantive_facts / substantive_total, 4)
                if substantive_total else 0.0)

    def as_dict(self, *, facts_total: int, substantive_total: int = 0,
                with_dropped: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            'strategy': self.label,
            'order': self.order, 'dedupe': self.dedupe, 'fill': self.fill,
            'budget_chars': self.budget_chars,
            'facts_total': facts_total,
            'retained_facts': self.covered_facts,
            'rendered_facts': len(self.retained),
            'retention': self.retention(facts_total),
            'substantive_total': substantive_total,
            'substantive_retained': self.substantive_facts,
            'substantive_retention': self.substantive_retention(substantive_total),
            'low_value_retained': (self.by_type.get('meta', 0)
                                   + self.by_type.get('noise', 0)),
            'used_chars': self.used_chars,
            'budget_used_ratio': round(self.used_chars / self.budget_chars, 4)
            if self.budget_chars else 0.0,
            'retained_ids': list(self.retained_ids),
            'by_type': dict(self.by_type),
            'rendered': self.rendered,
        }
        if with_dropped:
            payload['dropped'] = list(self.dropped)
            payload['dropped_count'] = len(self.dropped)
        return payload


def _bigrams(text: str) -> frozenset[str]:
    """只保留 CJK 与字母的 2-gram；数字/标点会造成「2026」这类假重叠。"""
    value = unicodedata.normalize('NFKC', str(text or ''))
    value = re.sub(r'[^\u4e00-\u9fffa-zA-Z]', '', value).casefold()
    return frozenset(value[i:i + 2] for i in range(max(0, len(value) - 1)))


def _question_bigrams(questions: Iterable[str]) -> frozenset[str]:
    found: set[str] = set()
    for question in questions:
        value = str(question or '')
        for token in _QUESTION_TOKENS:
            value = value.replace(token, ' ')
        found |= _bigrams(value)
    return frozenset(found)


def _is_noise(text: str) -> bool:
    value = text.strip()
    if not value:
        return True
    if value.startswith(_NOISE_PREFIXES):
        return True
    if any(token in value for token in _NOISE_PHRASES):
        return True
    # 只有标题壳的短片段（例如「【活动福利】」）没有事实含量。
    return len(value) <= 20 and value.startswith('【') and value.endswith('】')


def _is_meta(text: str) -> bool:
    value = text.strip()
    if value.startswith(_META_PREFIXES):
        return True
    return any(token in value for token in _META_PHRASES)


def classify_fact(text: str) -> str:
    """确定性事实类型；只用于排序权重，不是事实质量判定。"""
    value = str(text or '').strip()
    if _is_noise(value):
        return 'noise'
    if _is_meta(value):
        return 'meta'
    if DATE_RE.search(value) or _TIME_RE.search(value):
        return 'date'
    if _CHANGE_RE.search(value):
        return 'change'
    if _NUMBER_RE.search(value):
        return 'number'
    return 'statement'


def score_fact(text: str, *, question_bigrams: frozenset[str],
               headline_bigrams: frozenset[str]) -> tuple[str, int, int, int]:
    """返回 ``(类型, 分数, 问题命中数, 标题命中数)``；分数高者优先。"""
    fact_type = classify_fact(text)
    grams = _bigrams(text)
    question_hits = len(grams & question_bigrams) if question_bigrams else 0
    headline_hits = len(grams & headline_bigrams) if headline_bigrams else 0
    score = (3 * _TYPE_WEIGHT[fact_type]
             + 2 * min(question_hits, _QUESTION_HIT_CAP)
             + min(headline_hits, _HEADLINE_HIT_CAP))
    return fact_type, score, question_hits, headline_hits


def dedupe_key(text: str) -> str:
    """去重键：NFKC + 空白归一 + 去空白 + 小写。

    只处理**完全相同**的事实（含全角/空白差异）；改一个字就不算重复，
    因此近似重复（例如多一个站点后缀）不会被合并——这是刻意的保守取舍。
    """
    value = unicodedata.normalize('NFKC', str(text or ''))
    value = normalize_text(value)
    return re.sub(r'\s+', '', value).casefold()


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except OSError as exc:
        raise PackLoadError(f'读取失败 {path}: {exc}') from exc
    except ValueError as exc:
        raise PackLoadError(f'JSON 无效 {path}: {exc}') from exc


def _question_texts(parsed: Mapping[str, Any]) -> tuple[str, ...]:
    candidates: list[str] = []
    unknowns = parsed.get('unknowns')
    if isinstance(unknowns, list):
        candidates.extend(str(item) for item in unknowns if item is not None)
    intelligence = parsed.get('intelligence')
    if isinstance(intelligence, Mapping):
        watch = intelligence.get('watch_next')
        if isinstance(watch, list):
            candidates.extend(str(item) for item in watch if item is not None)
    chosen: list[str] = []
    for item in candidates:
        text = normalize_text(item)
        if not text or text in chosen:
            continue
        if any(token in text for token in _BOILERPLATE_QUESTION_TOKENS):
            continue
        chosen.append(text)
    return tuple(chosen)


def _sections_index(parsed: Mapping[str, Any]) -> dict[str, tuple[str, str]]:
    """``quote`` / ``text`` → ``(section, question_id)``；引自 ``intelligence.sections``。"""
    index: dict[str, tuple[str, str]] = {}
    intelligence = parsed.get('intelligence')
    if not isinstance(intelligence, Mapping):
        return index
    sections = intelligence.get('sections')
    if not isinstance(sections, Mapping):
        return index
    for section, items in sections.items():
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, Mapping):
                continue
            question_id = str(item.get('question_id') or '')
            for field in ('quote', 'text'):
                value = str(item.get(field) or '').strip()
                if value and value not in index:
                    index[value] = (str(section), question_id)
    return index


def load_fact_pack(pack_dir: str | Path) -> FactPack:
    """读一个事件包目录，产出 ground truth 与排序信号。

    ``final.json`` 缺失/损坏/无 ``parsed`` 时抛 :class:`PackLoadError`——缺输入
    不能悄悄当成「零事实」，否则保留率会变成 0/0 的假象。
    ``evidence.json`` 只用来补 ``event_id``/标题，缺失只记 note，不报错。
    """
    path = Path(pack_dir)
    if not path.exists():
        raise PackLoadError(f'事件包目录不存在: {path}')
    if not path.is_dir():
        raise PackLoadError(f'不是目录: {path}')
    final_path = path / FINAL_FILE
    if not final_path.is_file():
        raise PackLoadError(f'缺少 {FINAL_FILE}: {final_path}')
    payload = _read_json(final_path)
    if not isinstance(payload, Mapping):
        raise PackLoadError(f'{FINAL_FILE} 顶层不是对象: {final_path}')
    parsed = payload.get('parsed')
    if not isinstance(parsed, Mapping):
        raise PackLoadError(f'{FINAL_FILE} 缺少 parsed 对象: {final_path}')

    notes: list[str] = []
    event_id = ''
    headline = normalize_text(str(parsed.get('headline') or ''))
    evidence_path = path / EVIDENCE_FILE
    if evidence_path.is_file():
        try:
            evidence = _read_json(evidence_path)
        except PackLoadError as exc:
            notes.append(f'evidence.json 不可用，已忽略: {exc}')
            evidence = {}
        if isinstance(evidence, Mapping):
            event = evidence.get('event') or {}
            if isinstance(event, Mapping):
                event_id = str(event.get('event_id') or '')
                if not headline:
                    headline = normalize_text(str(event.get('title') or ''))
    else:
        notes.append(f'缺少 {EVIDENCE_FILE}：只用 {FINAL_FILE} 的事实与信号')
    if not event_id:
        event_id = path.name

    raw_facts = parsed.get('facts')
    if raw_facts is None:
        raw_facts = []
        notes.append('pack 没有 facts 字段，按零事实处理')
    if not isinstance(raw_facts, list):
        raise PackLoadError(f'{FINAL_FILE} 的 parsed.facts 不是数组: {final_path}')

    sections = _sections_index(parsed)
    questions = _question_texts(parsed)
    question_grams = _question_bigrams(questions)
    headline_grams = _bigrams(headline)

    facts: list[FactItem] = []
    dropped_empty = 0
    for raw in raw_facts:
        if not isinstance(raw, Mapping):
            dropped_empty += 1
            continue
        text = str(raw.get('text') or '').strip()
        if not text:
            dropped_empty += 1
            continue
        quote = str(raw.get('quote') or '').strip() or text
        section, question_id = sections.get(quote) or sections.get(text) or ('', '')
        fact_type, score, question_hits, headline_hits = score_fact(
            text, question_bigrams=question_grams, headline_bigrams=headline_grams)
        index = len(facts)
        facts.append(FactItem(
            fact_id=f'f{index + 1:02d}', index=index, text=text, quote=quote,
            question_id=question_id, section=section, fact_type=fact_type,
            score=score, question_hits=question_hits, headline_hits=headline_hits,
            dedupe_key=dedupe_key(text)))
    if dropped_empty:
        notes.append(f'{dropped_empty} 条事实没有可用正文，已排除在 ground truth 之外')
    if not facts:
        notes.append('ground truth 为空：保留率按 0 记录，不参与宏平均')
    if not questions:
        notes.append('pack 没有可用研究问题，问题关键词信号为空')

    return FactPack(event_id=event_id, pack_dir=path, headline=headline,
                    facts=tuple(facts), questions=questions,
                    question_bigrams=question_grams,
                    headline_bigrams=headline_grams, notes=tuple(notes))


def _priority_key(item: FactItem) -> tuple[int, int, int]:
    """优先级排序：分数降序 → 同分短者优先 → 正文顺序。

    同分按长度升序是为了让同档事实都能进预算（否则一条长句会把同档其它事实挤掉），
    不是为了让保留率好看：跨档的先后完全由分数决定。
    """
    return (-item.score, len(item.text), item.index)


def _dropped(item: FactItem, reason: str, *, duplicate_of: str = '') -> dict[str, Any]:
    payload = {'fact_id': item.fact_id, 'index': item.index, 'text': item.text,
               'fact_type': item.fact_type, 'score': item.score,
               'chars': len(item.text), 'reason': reason,
               'reason_text': _DROP_REASONS.get(reason, reason)}
    if duplicate_of:
        payload['duplicate_of'] = duplicate_of
    return payload


def allocate(pack: FactPack, *, budget_chars: int, order: str = 'body',
             dedupe: bool = False, fill: str = 'stop',
             label: str = '') -> Selection:
    """在 ``budget_chars`` 个字符内挑事实；算法完全确定性。

    :param order: ``body`` = 正文顺序；``priority`` = 类型/关键词优先。
    :param dedupe: 是否先按 :func:`dedupe_key` 去重（重复项不占预算，但计入覆盖）。
    :param fill: ``stop`` = 第一个放不下的就截断；``skip`` = 跳过它继续填。
    :param budget_chars: 正整数字符预算；0 返回空结果，负数报错。
    """
    if isinstance(budget_chars, bool) or not isinstance(budget_chars, int):
        raise ValueError('budget_chars 必须是整数')
    if budget_chars < 0:
        raise ValueError('budget_chars 不能为负')
    if order not in _ORDERS:
        raise ValueError(f'未知排序方式: {order!r}')
    if fill not in _FILL_MODES:
        raise ValueError(f'未知填充方式: {fill!r}')

    candidates = list(pack.facts) if order == 'body' else sorted(pack.facts, key=_priority_key)

    duplicates: dict[str, list[FactItem]] = {}
    if dedupe:
        unique: list[FactItem] = []
        canonical: dict[str, FactItem] = {}
        for item in candidates:
            first = canonical.get(item.dedupe_key)
            if first is None:
                canonical[item.dedupe_key] = item
                unique.append(item)
            else:
                duplicates.setdefault(first.fact_id, []).append(item)
        candidates = unique

    retained: list[FactItem] = []
    dropped: list[dict[str, Any]] = []
    used = 0
    truncated = False
    for item in candidates:
        if truncated:
            dropped.append(_dropped(item, 'after_truncation'))
            continue
        # 第一条不带分隔符，之后每条前面补一个换行；用量即渲染长度。
        cost = len(item.text) + (1 if retained else 0)
        if used + cost > budget_chars:
            if fill == 'stop':
                truncated = True
                dropped.append(_dropped(item, 'budget_reached'))
            else:
                dropped.append(_dropped(item, 'budget_exhausted'))
            continue
        retained.append(item)
        used += cost

    retained_ids = {item.fact_id for item in retained}
    covered_ids = set(retained_ids)
    for canonical_id, items in duplicates.items():
        covered = canonical_id in retained_ids
        for item in items:
            if covered:
                covered_ids.add(item.fact_id)
            dropped.append(_dropped(item, 'duplicate' if covered
                                    else 'duplicate_of_dropped',
                                    duplicate_of=canonical_id))

    by_type = {name: 0 for name in FACT_TYPES}
    substantive = 0
    for item in pack.facts:
        if item.fact_id in covered_ids:
            by_type[item.fact_type] += 1
            if item.fact_type not in LOW_VALUE_TYPES:
                substantive += 1

    return Selection(label=label or f'{order}|{dedupe}|{fill}', order=order,
                     dedupe=dedupe, fill=fill, budget_chars=budget_chars,
                     retained=tuple(retained), covered_facts=len(covered_ids),
                     substantive_facts=substantive, by_type=by_type,
                     dropped=tuple(dropped), used_chars=used,
                     rendered='\n'.join(item.text for item in retained))


def parse_budgets(value: str | Sequence[int]) -> tuple[int, ...]:
    """``'1000,2000,4000'`` 或整数序列 → 升序去重的正整数元组。"""
    if isinstance(value, str):
        parts = [part.strip() for part in value.replace('，', ',').split(',')]
        items = [part for part in parts if part]
    else:
        items = list(value)
    budgets: list[int] = []
    for item in items:
        try:
            number = int(item)
        except (TypeError, ValueError) as exc:
            raise ValueError(f'预算必须是整数: {item!r}') from exc
        if number <= 0:
            raise ValueError(f'预算必须为正整数: {number}')
        budgets.append(number)
    if not budgets:
        raise ValueError('至少需要一个预算')
    return tuple(sorted(set(budgets)))


def _select(pack: FactPack, budget_chars: int, name: str) -> Selection:
    spec = _STRATEGIES[name]
    return allocate(pack, budget_chars=budget_chars, order=spec['order'],
                    dedupe=spec['dedupe'], fill=spec['fill'], label=name)


def evaluate_pack(pack: FactPack, *, budgets: Sequence[int] = DEFAULT_BUDGETS) -> dict[str, Any]:
    """单包 × 多预算的 A/B 实测（含消融诊断）。"""
    facts_total = len(pack.facts)
    substantive_total = pack.substantive_total
    rows: list[dict[str, Any]] = []
    for budget in budgets:
        entry: dict[str, Any] = {'budget_chars': budget,
                                 'has_facts': facts_total > 0}
        for name in REPORTED_STRATEGIES:
            entry[name] = _select(pack, budget, name).as_dict(
                facts_total=facts_total, substantive_total=substantive_total)
        entry['ablation'] = {
            name: _select(pack, budget, name).as_dict(
                facts_total=facts_total, substantive_total=substantive_total,
                with_dropped=False)
            for name in ABLATION_STRATEGIES}
        entry['delta_retention'] = round(
            entry['B']['retention'] - entry['A']['retention'], 4)
        entry['delta_retained'] = entry['B']['retained_facts'] - entry['A']['retained_facts']
        entry['delta_substantive_retention'] = round(
            entry['B']['substantive_retention'] - entry['A']['substantive_retention'], 4)
        entry['delta_substantive_retained'] = (
            entry['B']['substantive_retained'] - entry['A']['substantive_retained'])
        rows.append(entry)
    return {**pack.as_dict(), 'events': rows}


def _summarize(packs: Sequence[Mapping[str, Any]],
               budgets: Sequence[int]) -> dict[str, Any]:
    with_facts = [pack for pack in packs if pack.get('facts_total')]
    by_budget: list[dict[str, Any]] = []
    for budget in budgets:
        block: dict[str, Any] = {'budget_chars': budget, 'packs': len(packs),
                                 'packs_with_facts': len(with_facts),
                                 'facts_total': sum(pack.get('facts_total') or 0
                                                    for pack in packs),
                                 'substantive_total': sum(
                                     pack.get('substantive_total') or 0 for pack in packs)}
        for name in REPORTED_STRATEGIES:
            retained = 0
            substantive = 0
            used = 0
            ratios: list[float] = []
            substantive_ratios: list[float] = []
            by_type = {type_name: 0 for type_name in FACT_TYPES}
            for pack in packs:
                row = next((item for item in pack['events']
                            if item['budget_chars'] == budget), None)
                if row is None:
                    continue
                selection = row[name]
                retained += selection['retained_facts']
                substantive += selection['substantive_retained']
                used += selection['used_chars']
                for type_name, count in (selection.get('by_type') or {}).items():
                    if type_name in by_type:
                        by_type[type_name] += count
                if pack.get('facts_total'):
                    ratios.append(selection['retention'])
                if pack.get('substantive_total'):
                    substantive_ratios.append(selection['substantive_retention'])
            facts_total = block['facts_total']
            substantive_total = block['substantive_total']
            block[name] = {
                'retained_facts': retained,
                'micro_retention': round(retained / facts_total, 4) if facts_total else 0.0,
                'macro_retention': round(sum(ratios) / len(ratios), 4) if ratios else 0.0,
                'substantive_retained': substantive,
                'substantive_micro_retention': (
                    round(substantive / substantive_total, 4)
                    if substantive_total else 0.0),
                'substantive_macro_retention': (
                    round(sum(substantive_ratios) / len(substantive_ratios), 4)
                    if substantive_ratios else 0.0),
                'low_value_retained': by_type.get('meta', 0) + by_type.get('noise', 0),
                'used_chars': used,
                'by_type': by_type,
            }
        block['delta_macro_retention'] = round(
            block['B']['macro_retention'] - block['A']['macro_retention'], 4)
        block['delta_retained'] = block['B']['retained_facts'] - block['A']['retained_facts']
        block['delta_substantive_macro_retention'] = round(
            block['B']['substantive_macro_retention']
            - block['A']['substantive_macro_retention'], 4)
        block['delta_substantive_retained'] = (
            block['B']['substantive_retained'] - block['A']['substantive_retained'])
        by_budget.append(block)
    return {
        'packs_total': len(packs),
        'packs_with_facts': len(with_facts),
        'packs_without_facts': len(packs) - len(with_facts),
        'facts_total': sum(pack.get('facts_total') or 0 for pack in packs),
        'substantive_total': sum(pack.get('substantive_total') or 0 for pack in packs),
        'low_value_total': sum((pack.get('fact_types') or {}).get('meta', 0)
                               + (pack.get('fact_types') or {}).get('noise', 0)
                               for pack in packs),
        'max_pack_facts_chars': max((pack.get('facts_chars') or 0 for pack in packs),
                                    default=0),
        'max_pack_facts_chars_with_quote': max(
            (pack.get('facts_chars_with_quote') or 0 for pack in packs), default=0),
        'by_budget': by_budget,
    }


def evaluate_packs(pack_dirs: Iterable[str | Path], *,
                   budgets: str | Sequence[int] = DEFAULT_BUDGETS) -> dict[str, Any]:
    """多包 × 多预算的汇总结果（不含时间戳，同一输入得到同一结构）。"""
    budget_list = parse_budgets(budgets)
    packs: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    for entry in pack_dirs:
        try:
            pack = load_fact_pack(entry)
        except PackLoadError as exc:
            skipped.append({'path': str(entry), 'reason': str(exc)})
            continue
        packs.append(evaluate_pack(pack, budgets=budget_list))
    return {
        'schema': RECALL_SCHEMA,
        'budgets': list(budget_list),
        'strategies': {name: dict(_STRATEGIES[name]) for name in REPORTED_STRATEGIES},
        'ablations': {name: dict(_STRATEGIES[name]) for name in ABLATION_STRATEGIES},
        'summary': _summarize(packs, budget_list),
        'packs': packs,
        'skipped': skipped,
        'note': ('预算受限下的已验证事实保留度量：ground truth = final.parsed.facts；'
                 '只计数量，不判断事实是否有用；不是语义召回；未联网、未调用模型。'),
    }


def _short(text: str, limit: int = 28) -> str:
    value = str(text or '').replace('\n', ' ')
    return value if len(value) <= limit else value[:limit] + '…'


def _render_method(lines: list[str]) -> None:
    lines += [
        '## 2. 方法', '',
        '| 策略 | 排序 | 去重 | 放不下时 |', '| --- | --- | --- | --- |',
    ]
    for name in REPORTED_STRATEGIES:
        spec = _STRATEGIES[name]
        lines.append(f"| **{name}**（{spec['label']}） | {spec['order']} | "
                     f"{'是' if spec['dedupe'] else '否'} | {spec['fill']} |")
    for name in ABLATION_STRATEGIES:
        spec = _STRATEGIES[name]
        lines.append(f"| _{name}_（{spec['label']}） | {spec['order']} | "
                     f"{'是' if spec['dedupe'] else '否'} | {spec['fill']} |")
    lines += [
        '',
        '### 2.1 优先级打分（改进 B）', '',
        '```text',
        'score = 3 × 类型权重 + 2 × min(问题关键词命中, 6) + min(标题词面命中, 3)',
        '排序键 = (-score, 长度升序, 正文顺序)',
        '```',
        '',
        '类型权重（确定性判定，顺序即优先级：噪声 → 模板 → 日期 → 变更 → 数字 → 陈述）：',
        '',
        '| 类型 | 判定 | 权重 |', '| --- | --- | --- |',
    ]
    rules = {
        'date': '命中 `DATE_RE` 或 `HH:MM`', 'change': '命中变更类动词',
        'number': '含阿拉伯数字', 'statement': '其余可读陈述',
        'meta': '模板句/免责声明/致谢', 'noise': '页脚、导航、推广',
    }
    for name in FACT_TYPES:
        lines.append(f'| `{name}` | {rules[name]} | {_TYPE_WEIGHT[name]} |')
    lines += [
        '',
        '问题关键词取自包内 `unknowns` / `intelligence.watch_next`（剔除固定模板），'
        '先去掉疑问成分再取 2-gram；标题词面命中同样只取 CJK/字母 2-gram，'
        '不取数字（否则「2026」会把无关新闻算成相关）。',
        '',
        '同分时按长度升序，是为了让同档事实都有机会进预算；跨档先后完全由分数决定。',
        '',
    ]


def _render_summary_table(result: Mapping[str, Any], lines: list[str]) -> None:
    summary = result.get('summary') or {}
    lines += [
        '## 3. 汇总（按预算）', '',
        f"- 事件包：{summary.get('packs_total', 0)} 个（有事实 "
        f"{summary.get('packs_with_facts', 0)}，零事实 "
        f"{summary.get('packs_without_facts', 0)}）",
        f"- 已验证事实合计：{summary.get('facts_total', 0)}，其中实质事实 "
        f"{summary.get('substantive_total', 0)}、模板/导航 "
        f"{summary.get('low_value_total', 0)}",
        f"- 单包事实字符上限：{summary.get('max_pack_facts_chars', 0)}"
        f"（含引文 {summary.get('max_pack_facts_chars_with_quote', 0)}）",
        '',
        '### 3.1 数量口径（主口径：保留条数 / 全部已验证事实）', '',
        '| 预算 | A 保留 | A 微观 | A 宏均 | B 保留 | B 微观 | B 宏均 | Δ保留 | Δ宏均 |',
        '| --- | --- | --- | --- | --- | --- | --- | --- | --- |',
    ]
    for block in summary.get('by_budget') or []:
        a = block['A']
        b = block['B']
        lines.append(
            f"| {block['budget_chars']} | {a['retained_facts']} | "
            f"{a['micro_retention']:.3f} | {a['macro_retention']:.3f} | "
            f"{b['retained_facts']} | {b['micro_retention']:.3f} | "
            f"{b['macro_retention']:.3f} | {block['delta_retained']:+d} | "
            f"{block['delta_macro_retention']:+.3f} |")
    lines += ['',
              '### 3.2 实质口径（排除模板句与页脚导航）', '',
              '| 预算 | A 实质保留 | A 实质率 | A 宏均 | B 实质保留 | B 实质率 | B 宏均 | Δ实质 | Δ宏均 | A 低价值占位 | B 低价值占位 |',
              '| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |']
    for block in summary.get('by_budget') or []:
        a = block['A']
        b = block['B']
        lines.append(
            f"| {block['budget_chars']} | {a['substantive_retained']} | "
            f"{a['substantive_micro_retention']:.3f} | "
            f"{a['substantive_macro_retention']:.3f} | "
            f"{b['substantive_retained']} | {b['substantive_micro_retention']:.3f} | "
            f"{b['substantive_macro_retention']:.3f} | "
            f"{block['delta_substantive_retained']:+d} | "
            f"{block['delta_substantive_macro_retention']:+.3f} | "
            f"{a['low_value_retained']} | {b['low_value_retained']} |")
    lines += ['',
              '微观 = 全部事实合计口径；宏均 = 先算单包保留率再取平均（不计零事实/零实质包）。',
              '「低价值占位」= 保留的事实里 `meta` + `noise` 的条数：它们占预算但不提供情报增量。',
              '']


def _render_pack_section(pack: Mapping[str, Any], budgets: Sequence[int],
                         lines: list[str]) -> None:
    type_counts = pack.get('fact_types') or {}
    present = [(name, count) for name, count in type_counts.items() if count]
    lines += [f"### {pack.get('event_id')}", '',
              f"- 目录：`{pack.get('pack_dir')}`",
              f"- 标题：{pack.get('headline') or '—'}",
              f"- 事实：{pack.get('facts_total')} 条 / {pack.get('facts_chars')} 字符"
              f"（含引文 {pack.get('facts_chars_with_quote')}）",
              '- 类型分布：' + ('、'.join(f'{name}={count}' for name, count in present)
                              if present else '无')]
    if pack.get('questions'):
        lines.append('- 研究问题：' + '；'.join(pack['questions']))
    for note in pack.get('notes') or []:
        lines.append(f'- 备注：{note}')
    lines += ['', '| 预算 | A 保留 | A 保留率 | A 实质 | A 用量 | B 保留 | B 保留率 | B 实质 | B 用量 | 消融(只换排序) | 消融(排序+去重) |',
              '| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |']
    for row in pack.get('events') or []:
        if row['budget_chars'] not in budgets:
            continue
        a, b = row['A'], row['B']
        substantive_total = row['B']['substantive_total']
        lines.append(
            f"| {row['budget_chars']} | {a['retained_facts']}/{a['facts_total']} | "
            f"{a['retention']:.3f} | "
            f"{a['substantive_retained']}/{substantive_total} | "
            f"{a['used_chars']} | "
            f"{b['retained_facts']}/{b['facts_total']} | {b['retention']:.3f} | "
            f"{b['substantive_retained']}/{substantive_total} | "
            f"{b['used_chars']} | "
            f"{row['ablation']['B_order_only']['retained_facts']} | "
            f"{row['ablation']['B_order_dedupe']['retained_facts']} |")
    if not pack.get('facts_total'):
        lines += ['', '_该包没有已验证事实：保留率记 0，不参与宏平均；这不代表预算不够。_']
    lines.append('')

    for row in pack.get('events') or []:
        if row['budget_chars'] not in budgets or not pack.get('facts_total'):
            continue
        for name in REPORTED_STRATEGIES:
            dropped = row[name].get('dropped') or []
            if not dropped:
                continue
            lines.append(f"预算 {row['budget_chars']} — {name} 丢弃 {len(dropped)} 条：")
            for item in dropped:
                lines.append(f"- `{item['fact_id']}`[{item['fact_type']}]"
                             f"({item['chars']}字) {_short(item['text'])} "
                             f"→ {item['reason_text']}")
            lines.append('')


def render_report(result: Mapping[str, Any]) -> str:
    """Markdown 报告：指标定义、方法、汇总、逐包实测、被丢弃事实、局限。"""
    budgets = list(result.get('budgets') or [])
    summary = result.get('summary') or {}
    lines = [
        '# V4.09 上下文事实保留率（预算受限时的已验证事实保留）', '',
        '> 保留率 = 预算内保留的已验证事实数 / 全部已验证事实数。',
        '> 这是**事实保留**度量：不是语义召回、不是相关性判断、不是事实价值评估。', '',
        '## 0. 运行信息', '',
        f"- 事件包：{summary.get('packs_total', 0)} 个（跳过 "
        f"{len(result.get('skipped') or [])} 个）",
        f"- 预算（字符）：{', '.join(str(item) for item in budgets)}",
        '- 数据来源：既有事件包 `final.json` / `evidence.json`；**未联网、未调用模型**。',
    ]
    run = result.get('run')
    if isinstance(run, Mapping) and run:
        lines.append(f"- 命令：`{run.get('command') or '—'}`")
        if run.get('generated_at'):
            lines.append(f"- 生成时间：{run['generated_at']}")
    if result.get('skipped'):
        lines += ['', '被跳过的事件包：', '']
        for item in result['skipped']:
            lines.append(f"- `{item['path']}` → {item['reason']}")
    lines += ['', '## 1. 指标定义', '',
              '- **ground truth**：事件包 `final.parsed.facts`。打包时只有引文能在主来源正文里',
              '  **逐字命中**的条目才会写进 `facts`（见 `research/pack.py`），因此这里把它当作',
              '  「已验证事实」的计数基准。',
              '- **保留率（主口径）** = `covered_facts / facts_total`。去重时，重复条目不占预算但',
              '  **计入覆盖**（同一文本保留一次即代表信息仍在）；分母始终是全部已验证事实。',
              '- **实质事实保留率（辅助口径）** = `substantive_covered / substantive_total`，',
              '  只数 `date/change/number/statement`，把 `meta`（模板句、免责声明、致谢）与',
              '  `noise`（页脚、导航、推广）排除。它们同样是「已验证事实」，但不是情报增量；',
              '  两个口径一起看，才能区分「多留了几条」和「多留了几条**有用的**」。',
              '- **用量** = `len("\\n".join(保留事实文本))`，即实际塞进上下文的字符数。',
              '- 预算按**事实条目的文本**计，不含 `quote`；把引文也塞进上下文时的总量见',
              '  「含引文」列。',
              '']
    _render_method(lines)
    _render_summary_table(result, lines)
    lines += ['## 4. 逐包实测', '']
    for pack in result.get('packs') or []:
        _render_pack_section(pack, budgets, lines)
    lines += [
        '## 5. 局限（必须与数字一起读）', '',
        '1. **不是语义召回**：没有嵌入、没有相似度、没有模型打分；「保留」只表示这条',
        '   事实的文本进了上下文，不表示它回答了任何研究问题。',
        '2. **数量口径有长度偏置**：一条 15 字的标题和一条 80 字的实质公告都记 1 条。',
        '   按长度排序可以轻松把保留率做高，本模块刻意不采用纯长度排序；代价是紧预算下',
        '   B 的条数可能低于 A（用实质口径与低价值占位列一起看才完整）。',
        '3. **两个口径都不是事实质量判定**：`meta`/`noise` 是正则与词表判定，',
        '   「模板句」也可能是运营要引用的免责声明；实质口径只是把「噪声占位」这件事',
        '   变成可比较的数字，不宣布哪条事实更有价值。',
        '4. **ground truth 本身可能含噪声**：`parsed.facts` 里混有页脚、导航、侧栏推荐',
        '   （例如「请在手机上点击确认登录」）。这些条目同样计入分母与分子，因此保留率',
        '   高不等于上下文有用。',
        '5. **排序是启发式**：事实类型靠正则/词表，问题关键词靠 2-gram 重叠；改一个字就',
        '   可能改变分类与顺序，也可能把重要事实排到后面（关键词偏置）。',
        '6. **去重只处理完全重复**：全角/空白/大小写差异会被合并；多一个站点后缀',
        '   （如 `_3DM单机`）不算重复，仍占两份预算。',
        '7. **零事实包不参与宏平均**：保留率记 0 只表示没有可保留的事实，不是召回失败。',
        '8. **字符预算 ≠ token 预算**：中文与英文的 token 折算不同，本报告不做换算。',
        '',
        '## 6. 复现', '',
        '```bash',
        'python -X utf8 scripts/context_recall_eval.py \\',
        '  --packs <pack_dir_1> <pack_dir_2> ... \\',
        '  --budgets 1000,2000,4000 \\',
        '  --out docs_local/evaluations/<run>',
        '',
        'python -m unittest research.tests.test_context_recall',
        'python -m compileall -q research/context_recall.py scripts/context_recall_eval.py',
        '```',
    ]
    return '\n'.join(lines) + '\n'


def write_evaluation(result: Mapping[str, Any], out_dir: str | Path, *,
                     run: Mapping[str, Any] | None = None) -> tuple[Path, Path]:
    """写出 ``recall.json`` + ``report.md``；``run`` 只记录本次输入，不参与判定。"""
    folder = Path(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    payload = dict(result)
    if run:
        payload['run'] = dict(run)
    json_path = folder / RESULT_FILE
    markdown_path = folder / REPORT_FILE
    atomic_write_json(json_path, payload)
    atomic_write_text(markdown_path, render_report(payload))
    return json_path, markdown_path


__all__ = [
    'ABLATION_STRATEGIES', 'DEFAULT_BUDGETS', 'EVIDENCE_FILE', 'FACT_TYPES',
    'FINAL_FILE', 'FactItem', 'FactPack', 'LOW_VALUE_TYPES', 'PackLoadError',
    'RECALL_SCHEMA', 'REPORT_FILE', 'REPORTED_STRATEGIES', 'RESULT_FILE',
    'Selection', 'allocate', 'classify_fact', 'dedupe_key', 'evaluate_pack',
    'evaluate_packs', 'load_fact_pack', 'parse_budgets', 'render_report',
    'score_fact', 'write_evaluation',
]
