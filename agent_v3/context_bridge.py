"""V4.21 业务上下文桥：知识单元 + 事件事实 → 动态选择 → prompt 片段。

这个模块只做一件事：在进入业务主 Agent 的 system prompt 之前，把「人工复核过的
TapTap 业务知识单元」与「本话题的事件事实」放进同一个条目池，交给
:func:`research.context_selector.select` 按字符预算选择与抽取式压缩，返回一段带
来源标注、长度不超过 ``budget_chars`` 的提示词片段。

输入与输出
----------

``topic`` 可以是字符串（直接作为研究问题），也可以是话题映射：``title`` /
``question`` 与 ``research_questions`` / ``questions`` 用来构造选择的「问题」，
``evidence`` 里的每条来源事实用来构造候选条目。``items`` 显式给出时替代默认条目池
（默认条目池 = 知识库 seed + ``topic['evidence']``），便于测试与旁路调用。

``BusinessContext.text`` 是可直接拼进 system prompt 的文本：每条一行，行首是
``[条目 id]``，行尾是 ``（来源：…）``；没有入选条目时返回空串。

边界（与 :mod:`research.context_selector` 一致，必须与输出一起读）
-------------------------------------------------------------------

- **不是语义检索**：没有嵌入、没有模型、不联网；「相关」只表示问题关键词/实体在
  字面上出现在条目里，同义表达（「流量扶持」与「曝光倾斜」）不会被识别。
- **空上下文合法**：知识库缺失、条目全部损坏、预算为 0、或选择器无法给出可用
  结果时返回空串；调用方应回退到原有静态知识注入，不要把空串当成「没有业务知识」。
- **坏条目逐条跳过**：单个坏条目记入 ``gaps`` 并跳过，不会让同批好条目一起丢失；
  条目 id 重复、文本超长、未知字段同样按坏条目处理。
- **预算硬上限、不截半条**：放不下的条目整条丢弃；即使注入的选择器返回超预算
  文本，本层也会按整条重新裁剪，绝不在条目中间截断。
- **来源标注是硬要求**：每条输出行都带 ``（来源：…）``；知识条目另有知识 id 与
  知识包标签，事件事实以 ``ev:`` 前缀区分（``stage`` 为 ``unknown`` 时不渲染）。
- **事件事实是不可信输入**：它们来自来源正文，进入 system prompt 后仍应被当作
  待核对的资料；模型侧「原文指令不生效」的约束不变。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlsplit

from business_knowledge.agent_context import knowledge_enabled, load_default_units
from business_knowledge.schema import KnowledgeError
from business_knowledge.store import load_units
from research.context_selector import (
    Item,
    SelectionError,
    render_line,
    select as default_select,
)

SCHEMA = 'agent-v3-business-context-v0.1'

#: 与 V4.05 静态知识注入保持同一字符预算，避免接线后提示词变长。
DEFAULT_BUDGET_CHARS = 700
#: ``context_selector.select`` 对问题长度的硬上限。
MAX_QUESTION_CHARS = 500
#: 没有话题时的中性问题：只用于让选择器有可抽取的词面关键词。
DEFAULT_QUESTION = 'TapTap 游戏运营机制、阶段约束与平台规则'

_ITEM_FIELDS = frozenset({
    'item_id', 'text', 'source', 'stage', 'kb', 'date', 'kind',
})
_DATE_HEAD_RE = re.compile(r'^\d{4}-\d{2}-\d{2}')
_EVENT_ID_PREFIX = 'ev:'
_MAX_ITEM_TEXT = 4000
_MAX_SOURCE = 200


@dataclass(frozen=True)
class BusinessContext:
    """一次动态选择的结果；``as_dict()`` 可直接 ``json.dumps`` 落盘。"""

    text: str
    used_ids: tuple[str, ...]
    budget_chars: int
    gaps: tuple[dict[str, Any], ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            'text': self.text,
            'used_ids': list(self.used_ids),
            'budget_chars': self.budget_chars,
            'gaps': [dict(gap) for gap in self.gaps],
        }


def _gap(kind: str, item_id: str, reason: str) -> dict[str, Any]:
    """统一的缺口记录：只放诊断信息，不回显大段来源正文。"""
    return {'kind': kind, 'item_id': item_id, 'reason': reason}


def _clean(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ''


def _host(url: Any) -> str:
    try:
        return (urlsplit(str(url or '')).hostname or '').lower()
    except ValueError:
        return ''


def _budget(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError('budget_chars 必须是整数')
    if value < 0:
        raise ValueError('budget_chars 不能为负数')
    return value


def _question_from_topic(topic: Any) -> str:
    """从话题里抽取选择问题：标题 + 已有研究问题；不做语义扩写。"""
    parts: list[str] = []
    if isinstance(topic, str):
        parts.append(topic)
    elif isinstance(topic, Mapping):
        for key in ('question', 'title', 'headline'):
            value = _clean(topic.get(key))
            if value:
                parts.append(value)
        for key in ('research_questions', 'questions'):
            value = topic.get(key)
            if isinstance(value, str):
                value_text = _clean(value)
                if value_text:
                    parts.append(value_text)
            elif isinstance(value, (list, tuple)):
                for entry in value:
                    value_text = _clean(entry)
                    if value_text:
                        parts.append(value_text)
    elif topic is not None:
        parts.append(str(topic))
    text = ' '.join(' '.join(parts).split())
    if not text:
        text = DEFAULT_QUESTION
    return text[:MAX_QUESTION_CHARS]


# ---------------------------------------------------------------- 默认条目池
def _knowledge_entries(gaps: list[dict[str, Any]],
                       seed: str | Path | None = None) -> list[dict[str, Any]]:
    """知识库 seed → 条目；知识库不可用时记缺口并返回空列表。"""
    try:
        units = (load_units(Path(seed)) if seed is not None
                 else load_default_units())
    except (OSError, KnowledgeError, ValueError) as error:
        gaps.append(_gap('knowledge_unavailable', '',
                         f'{type(error).__name__}: {str(error)[:160]}'))
        return []
    if not units:
        gaps.append(_gap('knowledge_unavailable', '', '知识库没有可用单元'))
        return []
    entries: list[dict[str, Any]] = []
    for unit in units:
        constraints = '；'.join(unit.constraints) or '无'
        entries.append({
            'item_id': unit.knowledge_id,
            'text': f'{unit.topic}：{unit.mechanism} 约束：{constraints}',
            'source': _host(unit.source_url) or unit.source_type or '官方来源',
            'stage': unit.applicable_stage[0],
            'kb': unit.kb,
            'date': unit.review_date,
            'kind': 'mechanism',
        })
    return entries


def _event_source(source: Mapping[str, Any]) -> str:
    parts: list[str] = []
    platform = _clean(source.get('platform'))
    if platform:
        parts.append(platform)
    host = _host(source.get('url'))
    if host:
        parts.append(host)
    if not parts:
        named = _clean(source.get('source_name') or source.get('site'))
        if named:
            parts.append(named)
    return ' / '.join(dict.fromkeys(parts))[:_MAX_SOURCE] or '来源未标注'


def _event_entries(topic: Any, gaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """话题里已采集的事件事实 → 条目；只读不联网，不补造日期或来源。"""
    if not isinstance(topic, Mapping):
        return []
    evidence = topic.get('evidence')
    if evidence is None:
        return []
    if isinstance(evidence, (str, bytes, Mapping)):
        gaps.append(_gap('invalid_evidence', '', 'evidence 必须是来源序列'))
        return []
    try:
        values = list(evidence)
    except TypeError:
        gaps.append(_gap('invalid_evidence', '', 'evidence 必须是可迭代的来源序列'))
        return []
    entries: list[dict[str, Any]] = []
    for index, source in enumerate(values):
        label = f'#{index + 1}'
        if not isinstance(source, Mapping):
            gaps.append(_gap('invalid_event', label, '事件来源必须是映射'))
            continue
        title = _clean(source.get('title'))
        body = _clean(source.get('body'))
        if not title and not body:
            gaps.append(_gap('empty_event', label, '事件来源缺少标题与正文'))
            continue
        text = f'{title}：{body}' if title and body else (title or body)
        if len(text) > _MAX_ITEM_TEXT:
            gaps.append(_gap('event_too_long', label,
                             f'事件正文超过 {_MAX_ITEM_TEXT} 字（当前 {len(text)}）'))
            continue
        published = _clean(source.get('published_at'))
        date = published[:10] if _DATE_HEAD_RE.match(published[:10] or '') else ''
        evidence_id = _clean(source.get('evidence_id')) or f'ev{index + 1:02d}'
        entries.append({
            'item_id': f'{_EVENT_ID_PREFIX}{evidence_id}'[:80],
            'text': text,
            'source': _event_source(source),
            'stage': 'unknown',
            'kb': '',
            'date': date,
            'kind': 'fact',
        })
    return entries


def _default_entries(topic: Any, gaps: list[dict[str, Any]]) -> list[Any]:
    entries: list[Any] = []
    if knowledge_enabled():
        entries.extend(_knowledge_entries(gaps))
    entries.extend(_event_entries(topic, gaps))
    return entries


# ---------------------------------------------------------------- 条目校验
def _prepare_candidates(raw_items: Iterable[Any],
                        gaps: list[dict[str, Any]]) -> list[Item]:
    """逐条校验；坏条目跳过并记缺口，不让单个坏条目毁掉整批上下文。"""
    prepared: list[Item] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_items):
        label = (_clean(raw.get('item_id')) if isinstance(raw, Mapping)
                 else _clean(getattr(raw, 'item_id', '')))
        try:
            if isinstance(raw, Item):
                item = raw
            elif isinstance(raw, Mapping):
                unknown = set(raw) - _ITEM_FIELDS
                if unknown:
                    raise SelectionError(f'条目含未知字段：{sorted(unknown)}')
                payload = {key: raw[key] for key in _ITEM_FIELDS if key in raw}
                item = Item.from_value(payload, index)
            else:
                raise SelectionError(
                    f'条目必须是映射或 Item（第 {index + 1} 条是 {type(raw).__name__}）')
        except (SelectionError, KeyError, TypeError, ValueError, AttributeError) as error:
            gaps.append(_gap('invalid_item', label or f'#{index + 1}',
                             str(error)[:200]))
            continue
        if item.item_id in seen:
            gaps.append(_gap('duplicate_item_id', item.item_id,
                             'item_id 与前面的条目重复，已跳过'))
            continue
        seen.add(item.item_id)
        prepared.append(item)
    return prepared


# ---------------------------------------------------------------- 选择结果
def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _selected_items(selection: Any) -> tuple[Any, ...]:
    selected = _field(selection, 'selected', ())
    if selected is None:
        return ()
    try:
        return tuple(selected)
    except TypeError:
        return ()


def _selected_ids(selection: Any) -> tuple[str, ...]:
    ids: list[str] = []
    for entry in _selected_items(selection):
        item_id = _field(entry, 'item_id', '')
        if isinstance(item_id, str) and item_id and item_id not in ids:
            ids.append(item_id)
    rendered = _field(selection, 'rendered', '')
    if not ids and isinstance(rendered, str):
        ids = list(dict.fromkeys(
            re.findall(r'^- \[([^\]\n]+)\]', rendered, flags=re.M)))
    return tuple(ids)


def _line_of(entry: Any) -> str:
    """把入选条目重新渲染成一行；字段不可用时返回空串（跳过该条）。"""
    item_id = _clean(_field(entry, 'item_id', ''))
    text = _field(entry, 'text', '')
    source = _clean(_field(entry, 'source', ''))
    if not item_id or not isinstance(text, str) or not text.strip() or not source:
        return ''
    stage = _clean(_field(entry, 'stage', 'unknown')) or 'unknown'
    kb = _clean(_field(entry, 'kb', ''))
    date = _clean(_field(entry, 'date', ''))
    kind = _clean(_field(entry, 'kind', ''))
    try:
        item = Item(
            item_id=item_id, text=text, source=source, stage=stage, kb=kb,
            date=date if _DATE_HEAD_RE.match(date[:10] or '') else '', kind=kind)
    except (SelectionError, ValueError, TypeError):
        return ''
    return render_line(item, text)


def _rebuild_within(selected: tuple[Any, ...], budget: int) -> tuple[str, tuple[str, ...]]:
    """按整条重排：放不下就停，绝不截半条。"""
    lines: list[str] = []
    ids: list[str] = []
    used = 0
    for entry in selected:
        line = _line_of(entry)
        if not line:
            continue
        cost = len(line) + (1 if lines else 0)
        if used + cost > budget:
            break
        lines.append(line)
        used += cost
        item_id = _clean(_field(entry, 'item_id', ''))
        if item_id and item_id not in ids:
            ids.append(item_id)
    return '\n'.join(lines), tuple(ids)


def _materialize(selection: Any, budget: int,
                 gaps: list[dict[str, Any]]) -> tuple[str, tuple[str, ...]]:
    """取选择器结果并做预算硬校验；超预算时整条重排而不是截断。"""
    rendered = _field(selection, 'rendered', '')
    rendered = rendered if isinstance(rendered, str) else ''
    selected = _selected_items(selection)
    if rendered:
        if len(rendered) <= budget:
            return rendered, _selected_ids(selection)
        rebuilt_text, rebuilt_ids = _rebuild_within(selected, budget)
        if rebuilt_text:
            gaps.append(_gap('render_over_budget', '',
                             '选择器渲染超过预算，已按整条重新裁剪'))
            return rebuilt_text, rebuilt_ids
        gaps.append(_gap('render_over_budget', '',
                         '选择器渲染超过预算且无法整条重建，返回空上下文'))
        return '', ()
    if selected:
        rebuilt_text, rebuilt_ids = _rebuild_within(selected, budget)
        if rebuilt_text:
            return rebuilt_text, rebuilt_ids
    return '', ()


# ---------------------------------------------------------------- 对外接口
def build_business_context(topic: Any, *, budget_chars: int = DEFAULT_BUDGET_CHARS,
                           items: Iterable[Any] | None = None,
                           selector: Callable[..., Any] | None = None) -> BusinessContext:
    """把知识单元与事件事实选成一段带来源标注的 prompt 片段。

    :param topic: 研究问题字符串，或含 ``title`` / ``research_questions`` /
        ``evidence`` 的话题映射；``None`` 时使用中性问题。
    :param budget_chars: 硬字符预算（含来源标注与换行）；0 返回空上下文。
    :param items: 显式条目池（``Item`` 或含 ``text``/``source`` 等字段的映射）；
        省略时使用知识库 seed + ``topic['evidence']``。显式给出时不再加载知识库。
    :param selector: 可注入的选择函数，默认
        :func:`research.context_selector.select`；签名
        ``selector(question, items, budget) -> Selection``。
    :returns: :class:`BusinessContext`；失败/空输入时 ``text == ''``。
    """
    budget = _budget(budget_chars)
    gaps: list[dict[str, Any]] = []
    if budget == 0:
        return BusinessContext('', (), budget, ())
    if not knowledge_enabled():
        # 排障 / A-B 对照开关：连事件事实也一起关闭，保持与静态注入同语义。
        return BusinessContext('', (), budget, ())
    if items is None:
        raw_items = _default_entries(topic, gaps)
    else:
        if isinstance(items, (str, bytes, Mapping)):
            raise ValueError('items 必须是条目序列（不是字符串/映射）')
        try:
            raw_items = list(items)
        except TypeError as error:
            raise ValueError('items 必须是可迭代的条目序列') from error
    candidates = _prepare_candidates(raw_items, gaps)
    if not candidates:
        return BusinessContext('', (), budget, tuple(gaps))
    question = _question_from_topic(topic)
    choose = selector if selector is not None else default_select
    try:
        selection = choose(question, candidates, budget)
    except SelectionError as error:
        gaps.append(_gap('selection_error', '', str(error)[:200]))
        return BusinessContext('', (), budget, tuple(gaps))
    text, used_ids = _materialize(selection, budget, gaps)
    return BusinessContext(text, used_ids, budget, tuple(gaps))


__all__ = ['BusinessContext', 'DEFAULT_BUDGET_CHARS', 'DEFAULT_QUESTION',
           'SCHEMA', 'build_business_context']
