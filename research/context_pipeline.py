"""V4.37 上下文与事件主链接线：事件包 → 上下文包 + 事件引擎产物。

这一层把两件已有能力从「迁移/评测轮里的旁路步骤」接进 **V4 端到端主链**
（``scripts/v4_e2e_run.py``：``research.cli`` 子进程 → 交付）：

- :mod:`research.context_selector` 回答「给定问题与字符预算，事件包里哪几条
  事实/引文进上下文、按什么顺序渲染」；
- :mod:`research.event_engine` 回答「这些观察里有哪些实体、哪些同事件候选、
  哪些冲突/不确定候选」。

对外两个确定性函数（离线、不联网、不调用模型）::

    bundle = build_context_bundle(pack_dir, question, budget_chars=1200)
    summary = enrich_event(pack_dir, event_dir / 'event-engine.json')

``bundle`` 的固定键是 ``text`` / ``used_ids`` / ``budget`` / ``dropped``，
另带 ``event_ids`` / ``packs``（含 sha256）/ ``items_total`` / ``used_chars`` /
``dropped_reasons`` 等审计字段；``summary`` 是给运行清单用的摘要，引擎产物
本身写的是 :mod:`research.event_engine` 的原始 schema（不掺入本模块的字段）。

**边界（必须与数字一起读）**

- ``text`` 是**词面渲染**：每行 ``- [item_id] 正文（来源：host；日期）``；
  没有嵌入、没有模型改写、没有语义摘要。入选条目不等于「回答了问题」，
  落选条目不等于「不相关」（可能只是预算/多样性约束，见 ``dropped[].reason``）。
- 预算按**字符**计（含来源标注与换行），不是 token；``budget`` 是上限不是用量。
- 事件引擎是规则法：``same_event`` 是候选分组，``conflicts`` 是待人工核对候选，
  **不裁决事实**。单事件包也能跑，此时只有 1 个观察、1 个分组、0 条两两关系。
- ``pack_dir`` 既可以直接指向 ``final.json`` 所在的包，也可以指向包含多个子包的
  父目录（多来源）；父目录模式下坏子包会被跳过并记 note，不中断整轮。
- 两个产物的**输入契约不同**：上下文包的事实来自 ``final.json``（缺/坏 → 跳过该包），
  事件引擎的观察来自 ``evidence.json``（url + 非空正文 + 合法发布时间）。所以同一个
  包可能出现在 ``event-engine.json`` 里、却不在 ``context-bundle.json`` 里——这是
  契约差异，不是漏算（父目录模式的 ``notes`` 会写明跳过了谁）。
- 坏输入（缺 ``final.json``、坏 JSON、空正文、非法 ``published_at``）**抛
  :class:`ContextPipelineError`**：不写半成品、不伪造日期或来源；调用方
  （``scripts/v4_e2e_run.py``）只把它记成 warning，不阻断交付。
- 输出不含时间戳：同一输入得到逐字节相同的 JSON（幂等、可 diff）。

命令行只做一次真实事件包的离线演示（写 ``context-bundle.json`` /
``event-engine.json`` / ``pipeline.json`` / ``report.md``）::

    python -X utf8 -m research.context_pipeline \
        --pack data/v4/e2e/20261204/e2e_ark70_20261204/pack \
        --out docs_local/evaluations/v4.37-context-pipeline
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

from context.file_io import atomic_write_json, atomic_write_text

from .context_recall import (EVIDENCE_FILE, FINAL_FILE, FactPack, PackLoadError,
                             load_fact_pack)
from .context_selector import Item, SelectionError, dedupe_key, select
from .event_engine import (EventEngineError, analyze_observations,
                           parse_published_at)

#: 本模块产物 schema；结构变化必须换版本号。
SCHEMA = 'research-context-pipeline-v0.1'
#: 上下文包文件名（由调用方决定写到哪个目录）。
CONTEXT_FILE = 'context-bundle.json'
#: 事件引擎产物文件名（``enrich_event`` 的默认建议名，实际由 out_path 决定）。
ENGINE_FILE = 'event-engine.json'
#: 离线演示的汇总与报告文件名。
SUMMARY_FILE = 'pipeline.json'
REPORT_FILE = 'report.md'

#: 默认字符预算：≈ 750 token 的粗换算（见 ``context_selector.CHARS_PER_TOKEN``）。
DEFAULT_BUDGET_CHARS = 1200
#: 预算上限（防御异常输入；真实事件包远低于该值）。
MAX_BUDGET_CHARS = 200_000
#: 事件没有运营阶段标注时的中性取值（``STAGES`` 内的 ``unknown``）。
DEFAULT_STAGE = 'unknown'
#: 事实类型（``context_recall.FACT_TYPES``）→ 上下文条目类型（``KIND_WEIGHTS``）。
#: 只做保守映射：``meta``/``noise`` 保留低权重，其余一律按陈述事实处理；
#: 不把任何事实硬抬成 ``mechanism``/``constraint``（那需要结构化依据）。
FACT_KIND_MAP: dict[str, str] = {
    'date': 'fact',
    'change': 'fact',
    'number': 'fact',
    'statement': 'fact',
    'meta': 'meta',
    'noise': 'noise',
}

#: 命令行演示默认值（只用于本模块的离线演示，不是生产默认）。
DEFAULT_PACK_DIR = 'data/v4/e2e/20261204/e2e_ark70_20261204/pack'
DEFAULT_OUT_DIR = 'docs_local/evaluations/v4.37-context-pipeline'
DEFAULT_QUESTION = '《明日方舟》制作组通讯#70期'
#: 预算敏感性探针（同一 pack、同一问题、不同预算），只用于解释边界。
PROBE_BUDGETS = (300, 600, 1200)

_DATE_HEAD_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')

_BOUNDARIES = (
    '上下文是词面选择 + 原样渲染：没有嵌入、没有语义摘要、没有模型改写。',
    ('入选条目不等于「回答了问题」，落选条目不等于「不相关」；'
     'dropped 里每条都带 reason。'),
    '预算按字符计（含来源标注与换行），不是 token 预算。',
    ('事件引擎是规则法：same_event 是候选分组，conflicts/uncertain 是待人工核对候选，'
     '不裁决事实、不宣称真值。'),
    ('单事件包也会跑引擎，但只有 1 个观察、1 个分组、0 条两两关系；'
     '这不是「已验证事件唯一」。'),
    ('上下文包读 final.json、事件引擎读 evidence.json：同一个包可能只进其中一个产物，'
     '这是输入契约差异，不是漏算。'),
    '本模块不改 prompt、不改权重、不改知识库、不发布；产物只落在调用方指定目录。',
)


class ContextPipelineError(ValueError):
    """事件包目录、问题、预算或输出契约不合法；坏输入不产生半成品。"""


# ================================================================ 基础工具
def _sha256(path: Path) -> str:
    """文件 sha256；不存在或不可读时返回空串（不伪造摘要）。"""
    try:
        return 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ''


def _host(url: str) -> str:
    """URL → host（去掉 ``www.``）；解析不出 host 时返回空串（不臆造来源）。"""
    text = (url or '').strip()
    if not text:
        return ''
    try:
        parts = urlsplit(text)
        host = (parts.hostname or '').lower().rstrip('.')
    except ValueError:
        return ''
    if not host:
        return ''
    if host.startswith('www.'):
        host = host[len('www.'):]
    return host


def _date_text(published: str) -> str:
    """``published_at`` → ``YYYY-MM-DD``；不是日期前缀时返回空串（不臆造）。"""
    text = str(published or '').strip()
    head = text[:10]
    if not _DATE_HEAD_RE.match(head):
        return ''
    try:
        date.fromisoformat(head)
    except ValueError:
        return ''
    return head


def _add_notes(target: list[str], values: Iterable[str]) -> None:
    """追加去重后的备注（保持首次出现顺序）。"""
    for value in values:
        text = str(value or '').strip()
        if text and text not in target:
            target.append(text)


def _question_arg(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContextPipelineError('question 必须是非空字符串')
    return value.strip()


def _budget_arg(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ContextPipelineError(
            f'budget_chars 必须是整数（当前 {type(value).__name__}）')
    if value < 0:
        raise ContextPipelineError('budget_chars 不能为负')
    if value > MAX_BUDGET_CHARS:
        raise ContextPipelineError(f'budget_chars 不能大于 {MAX_BUDGET_CHARS}')
    return value


# ================================================================ 事件包装载
@dataclass(frozen=True, eq=False)
class _PackSource:
    """一个事件包的取证元数据；正文只用于事件引擎，不写进上下文包产物。"""

    pack_dir: Path
    event_id: str
    url: str
    title: str
    body: str
    published_at: str
    source: str
    date: str
    notes: tuple[str, ...]
    evidence_sha256: str
    final_sha256: str

    def as_dict(self) -> dict[str, Any]:
        return {
            'pack_dir': str(self.pack_dir),
            'event_id': self.event_id,
            'url': self.url,
            'title': self.title,
            'published_at': self.published_at,
            'source': self.source,
            'date': self.date,
            'body_chars': len(self.body),
            'evidence_sha256': self.evidence_sha256,
            'final_sha256': self.final_sha256,
        }


def _is_pack_dir(path: Path) -> bool:
    return (path / FINAL_FILE).is_file() or (path / EVIDENCE_FILE).is_file()


def _resolve_pack_dirs(pack_dir: str | Path) -> tuple[tuple[Path, ...], bool]:
    """返回 ``(包目录序列, 是否直接指向单个包)``。

    直接指向一个包时错误一律上抛（调用方要的正是这个包）；指向父目录时
    只把「看起来是事件包」的子目录当作候选，坏子包由调用方跳过并记 note。
    """
    try:
        path = Path(pack_dir)
    except TypeError as exc:
        raise ContextPipelineError(f'pack_dir 不是路径：{pack_dir!r}') from exc
    if not path.exists():
        raise ContextPipelineError(f'事件包目录不存在：{path}')
    if not path.is_dir():
        raise ContextPipelineError(f'不是目录：{path}')
    if _is_pack_dir(path):
        return (path,), True
    try:
        children = tuple(sorted(child for child in path.iterdir()
                                 if child.is_dir() and _is_pack_dir(child)))
    except OSError as exc:
        raise ContextPipelineError(f'无法读取目录：{path}：{exc}') from exc
    if not children:
        raise ContextPipelineError(
            f'目录下没有事件包（缺 {FINAL_FILE} / {EVIDENCE_FILE}）：{path}')
    return children, False


def _load_pack_source(pack_dir: Path) -> _PackSource:
    """读 ``evidence.json`` 的取证字段；缺失/损坏只记 note，不臆造 URL 与日期。"""
    notes: list[str] = []
    evidence: Mapping[str, Any] = {}
    evidence_path = pack_dir / EVIDENCE_FILE
    if evidence_path.is_file():
        try:
            payload = json.loads(evidence_path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            notes.append(f'evidence.json 不可用，已按缺失处理：{exc}')
        else:
            if isinstance(payload, Mapping):
                evidence = payload
            else:
                notes.append('evidence.json 顶层不是对象，已按缺失处理')
    else:
        notes.append(f'缺少 {EVIDENCE_FILE}：来源与发布时间留空（不臆造）')

    event = evidence.get('event')
    if not isinstance(event, Mapping):
        event = {}
    article = evidence.get('article')
    if not isinstance(article, Mapping):
        article = {}

    url = str(article.get('url') or event.get('url') or '').strip()
    title = str(article.get('title') or event.get('title') or '').strip()
    body = article.get('body') if isinstance(article.get('body'), str) else ''
    published = str(event.get('published_at') or article.get('published_at') or '').strip()
    event_id = str(event.get('event_id') or '').strip()
    if not event_id:
        event_id = pack_dir.name
        notes.append(f'evidence 缺少 event_id，用目录名 {event_id!r}')

    date_text = _date_text(published)
    if not published:
        notes.append('没有发布时间：时效分取中性值（不臆造日期）')
    elif not date_text:
        notes.append(f'发布时间 {published!r} 不是 YYYY-MM-DD 前缀：上下文不写日期')

    return _PackSource(
        pack_dir=pack_dir, event_id=event_id, url=url, title=title, body=body,
        published_at=published, source=_host(url) or event_id, date=date_text,
        notes=tuple(notes), evidence_sha256=_sha256(evidence_path),
        final_sha256=_sha256(pack_dir / FINAL_FILE))


@dataclass(frozen=True)
class _ItemBuild:
    items: tuple[Item, ...]
    notes: tuple[str, ...]


def _fact_items(pack: FactPack, info: _PackSource, *, order: int) -> _ItemBuild:
    """事实 + 引文 → ``context_selector.Item``。

    ``quote`` 只在**归一化后与事实不同**时才单独成条：真实事件包里两者多为
    逐字相同，重复成条只会白占预算（这里提前跳过，并记 note）。
    """
    items: list[Item] = []
    notes: list[str] = []
    seen: set[str] = set()
    duplicates = 0
    for fact in pack.facts:
        kind = FACT_KIND_MAP.get(fact.fact_type, 'fact')
        for suffix, raw in (('', fact.text), ('q', fact.quote or '')):
            text = str(raw or '').strip()
            if not text:
                continue
            key = dedupe_key(text)
            if key in seen:
                duplicates += 1
                continue
            seen.add(key)
            try:
                items.append(Item(
                    item_id=f'p{order}-{fact.fact_id}{suffix}', text=text,
                    source=info.source, stage=DEFAULT_STAGE, kb='', date=info.date,
                    kind=kind))
            except SelectionError as exc:
                raise ContextPipelineError(
                    f'事实 {fact.fact_id} 不是合法上下文条目：{exc}') from exc
    if duplicates:
        notes.append(f'{duplicates} 条引文/事实归一化后与已生成条目重复，未重复成条')
    return _ItemBuild(items=tuple(items), notes=tuple(notes))


# ================================================================ 上下文包
def build_context_bundle(pack_dir: str | Path, question: str, *,
                         budget_chars: int = DEFAULT_BUDGET_CHARS) -> dict[str, Any]:
    """把事件包的事实/引文渲染成受预算约束的上下文包（只返回，不写文件）。

    :param pack_dir: 事件包目录，或包含多个子包的父目录。
    :param question: 研究问题（非空字符串）；关键词由
        :func:`research.context_selector.question_terms` 抽取。
    :param budget_chars: 字符预算（含来源标注与换行）；``0`` 允许（空选择）。
    :returns: ``{text, used_ids, budget, dropped, ...}``；空 pack 返回空结果，
        坏 pack 抛 :class:`ContextPipelineError`。
    """
    question_text = _question_arg(question)
    budget = _budget_arg(budget_chars)
    dirs, single = _resolve_pack_dirs(pack_dir)
    notes: list[str] = []
    packs: list[dict[str, Any]] = []
    items: list[Item] = []
    for order, path in enumerate(dirs, start=1):
        info = _load_pack_source(path)
        try:
            pack = load_fact_pack(path)
        except PackLoadError as exc:
            if single:
                raise ContextPipelineError(f'事件包不可用：{exc}') from exc
            notes.append(f'跳过事件包 {path}：{exc}')
            continue
        _add_notes(notes, info.notes)
        _add_notes(notes, pack.notes)
        built = _fact_items(pack, info, order=order)
        _add_notes(notes, built.notes)
        items.extend(built.items)
        packs.append({**info.as_dict(), 'facts_total': len(pack.facts),
                      'fact_types': pack.type_counts(),
                      'items_generated': len(built.items)})
    if not packs:
        raise ContextPipelineError(f'没有可用事件包：{pack_dir}')

    try:
        selection = select(question_text, items, budget)
    except SelectionError as exc:
        raise ContextPipelineError(f'上下文选择失败：{exc}') from exc

    note_lines = list(notes)
    if selection.note:
        note_lines.append(selection.note)
    return {
        'schema': SCHEMA,
        'strategy': selection.strategy,
        'question': question_text,
        'event_ids': [pack['event_id'] for pack in packs],
        'pack_dirs': [pack['pack_dir'] for pack in packs],
        'packs': packs,
        'budget': budget,
        'text': selection.rendered,
        'used_ids': [item.item_id for item in selection.selected],
        'used_chars': selection.used_chars,
        'text_chars': len(selection.rendered),
        'budget_used_ratio': selection.budget_used_ratio(),
        'items_total': selection.items_total,
        'retained_items': selection.retained_items,
        'as_of': selection.as_of,
        'keywords': list(selection.keywords),
        'keyword_coverage': round(selection.keyword_coverage, 4),
        'entity_coverage': round(selection.entity_coverage, 4),
        'dropped': list(selection.dropped),
        'dropped_reasons': selection.dropped_reason_counts(),
        'notes': note_lines,
    }


# ================================================================ 事件引擎
def _record_problem(info: _PackSource) -> str:
    """观察契约检查：url + 非空正文 + 可解析发布时间；返回问题描述（空 = 可用）。"""
    if not info.url:
        return 'evidence 缺少 url（事件引擎需要可校验的 URL，不伪造观察）'
    if not info.body.strip():
        return 'evidence 缺少正文（article.body 为空，不伪造观察）'
    try:
        parse_published_at(info.published_at)
    except EventEngineError as exc:
        return f'published_at 不合法：{exc}'
    return ''


def enrich_event(pack_dir: str | Path, out_path: str | Path) -> dict[str, Any]:
    """把事件包证据变成观察，跑事件引擎并写出 ``out_path``（单事件也跑）。

    :param pack_dir: 事件包目录，或包含多个子包的父目录（多来源）。
    :param out_path: 输出 JSON 文件路径；内容是 ``event_engine`` 的原始 schema。
    :returns: 给运行清单用的摘要（观察数、分组、关系计数、冲突数、warning）。
    :raises ContextPipelineError: 没有可用观察、上传观察非法、写出失败前置检查失败。
    """
    out_file = Path(out_path)
    if out_file.is_dir():
        raise ContextPipelineError(f'out_path 是目录，需要文件路径：{out_file}')
    dirs, single = _resolve_pack_dirs(pack_dir)
    notes: list[str] = []
    records: list[dict[str, Any]] = []
    packs: list[dict[str, Any]] = []
    for path in dirs:
        info = _load_pack_source(path)
        _add_notes(notes, info.notes)
        problem = _record_problem(info)
        if problem:
            if single:
                raise ContextPipelineError(f'事件包 {path} 不能作为观察：{problem}')
            notes.append(f'跳过事件包 {path}：{problem}')
            continue
        records.append({
            'observation_id': info.event_id,
            'url': info.url,
            'title': info.title,
            'body': info.body,
            'published_at': info.published_at,
            'platform': None,
        })
        packs.append(info.as_dict())
    if not records:
        raise ContextPipelineError(
            '没有可用观察：事件引擎需要 url + 非空正文 + 合法 published_at（不伪造）')

    try:
        result = analyze_observations(records)
    except EventEngineError as exc:
        raise ContextPipelineError(f'事件引擎分析失败：{exc}') from exc
    payload = result.as_dict()
    atomic_write_json(out_file, payload)

    coverage = payload['coverage']
    return {
        'schema': SCHEMA,
        'engine_schema': payload.get('schema'),
        'out_path': str(out_file),
        'pack_dirs': [pack['pack_dir'] for pack in packs],
        'packs': packs,
        'observation_count': coverage['observation_count'],
        'group_count': coverage['group_count'],
        'groups': [{'event_id': group['event_id'], 'size': group['size'],
                    'observation_ids': group['observation_ids'],
                    'games': group['games'], 'shared_games': group['shared_games'],
                    'published_span': group['published_span']}
                   for group in payload['groups']],
        'relation_counts': {
            'same_event': coverage['same_event_pairs'],
            'related': coverage['related_pairs'],
            'unrelated': coverage['unrelated_pairs'],
        },
        'entity_counts': coverage['entity_counts'],
        'conflict_count': coverage['conflict_count'],
        'uncertain_count': coverage['uncertain_count'],
        'warnings': notes,
    }


# ================================================================ 离线演示
ROOT = Path(__file__).resolve().parents[1]


def _resolve_relative(base: Path, value: str | Path) -> Path:
    path = Path(value)
    return path if path.is_absolute() else base / path


def run_demo(root: str | Path | None = None, *, pack: str | Path | None = None,
             question: str = DEFAULT_QUESTION,
             budget_chars: int = DEFAULT_BUDGET_CHARS,
             out_dir: str | Path = DEFAULT_OUT_DIR) -> dict[str, Any]:
    """用真实事件包离线跑一次，写出 bundle / engine / summary / report。"""
    base = Path(root).resolve() if root is not None else ROOT
    pack_path = _resolve_relative(base, pack or DEFAULT_PACK_DIR)
    out_path = _resolve_relative(base, out_dir)

    bundle = build_context_bundle(pack_path, question, budget_chars=budget_chars)
    atomic_write_json(out_path / CONTEXT_FILE, bundle)
    engine = enrich_event(pack_path, out_path / ENGINE_FILE)

    probes: list[dict[str, Any]] = []
    for probe_budget in sorted({*PROBE_BUDGETS, budget_chars}):
        probe = build_context_bundle(pack_path, question, budget_chars=probe_budget)
        probes.append({
            'budget_chars': probe_budget,
            'used_chars': probe['used_chars'],
            'text_chars': probe['text_chars'],
            'items_total': probe['items_total'],
            'retained_items': probe['retained_items'],
            'used_ids': probe['used_ids'],
            'dropped_reasons': probe['dropped_reasons'],
            'keyword_coverage': probe['keyword_coverage'],
        })

    summary: dict[str, Any] = {
        'schema': SCHEMA,
        'command': ('python -X utf8 -m research.context_pipeline --pack {} --out {}'
                    ' --question {} --budget {}').format(
                        pack_path, out_path, question, budget_chars),
        'root': str(base),
        'pack_dir': str(pack_path),
        'question': question,
        'budget_chars': budget_chars,
        'artifacts': {
            'context_bundle': str(out_path / CONTEXT_FILE),
            'event_engine': str(out_path / ENGINE_FILE),
            'summary': str(out_path / SUMMARY_FILE),
            'report': str(out_path / REPORT_FILE),
        },
        'bundle': {key: bundle[key] for key in (
            'event_ids', 'pack_dirs', 'budget', 'used_chars', 'text_chars',
            'budget_used_ratio', 'items_total', 'retained_items', 'used_ids',
            'as_of', 'keywords', 'keyword_coverage', 'entity_coverage',
            'dropped_reasons')},
        'bundle_dropped': bundle['dropped'],
        'bundle_notes': bundle['notes'],
        'engine': engine,
        'probes': probes,
        'boundaries': list(_BOUNDARIES),
    }
    atomic_write_json(out_path / SUMMARY_FILE, summary)
    atomic_write_text(out_path / REPORT_FILE, render_report(summary, bundle))
    return summary


def _fmt(value: Any) -> str:
    return f'{value:.3f}' if isinstance(value, float) else str(value)


def render_report(summary: Mapping[str, Any], bundle: Mapping[str, Any]) -> str:
    """把一次演示渲染成 Markdown（只写算出来的数字，不补判断）。"""
    block = summary.get('bundle') or {}
    engine = summary.get('engine') or {}
    lines = [
        '# V4.37 上下文包 + 事件引擎（真实事件包离线产物）', '',
        '> 由 `research/context_pipeline.py` 确定性生成：无模型、无联网、无嵌入。',
        '> 上下文是词面选择 + 原样渲染；事件引擎是规则法候选，不是事实判决。', '',
        '## 0. 运行', '',
        f"- 事件包：`{summary.get('pack_dir')}`",
        f"- 问题：{summary.get('question')}",
        f"- 预算（字符）：{summary.get('budget_chars')}",
        f"- 命令：`{summary.get('command')}`", '',
        '## 1. 产物', '',
    ]
    for name, path in (summary.get('artifacts') or {}).items():
        lines.append(f'- `{name}` → `{path}`')
    lines += [
        '', '## 2. 上下文包', '',
        f"- 事实包：{len(block.get('pack_dirs') or [])} 个；"
        f"事件：{'、'.join(block.get('event_ids') or []) or '无'}",
        f"- 条目：生成 {block.get('items_total')} 条，入选 "
        f"{block.get('retained_items')} 条",
        f"- 用量：{block.get('used_chars')} / {block.get('budget')} 字符"
        f"（{_fmt(block.get('budget_used_ratio'))}，含来源标注）",
        f"- 关键词覆盖：{_fmt(block.get('keyword_coverage'))}（词面口径）",
        f"- 入选 id：{'、'.join(block.get('used_ids') or []) or '无'}",
        f"- 丢弃原因：{_render_counts(block.get('dropped_reasons') or {})}", '',
        '```text', str(bundle.get('text') or '（空）'), '```', '',
    ]
    dropped = summary.get('bundle_dropped') or []
    if dropped:
        lines += ['丢弃明细：', '']
        for item in dropped:
            lines.append(f"- `{item.get('item_id')}` → {item.get('reason')}"
                         f"（{item.get('reason_text')}）")
        lines.append('')
    notes = summary.get('bundle_notes') or []
    if notes:
        lines += ['备注：', '']
        lines += [f'- {note}' for note in notes]
        lines.append('')

    lines += [
        '## 3. 事件引擎', '',
        f"- 观察：{engine.get('observation_count')} 条；分组："
        f"{engine.get('group_count')} 个",
        f"- 两两关系：same_event {engine.get('relation_counts', {}).get('same_event')}"
        f" / related {engine.get('relation_counts', {}).get('related')}"
        f" / unrelated {engine.get('relation_counts', {}).get('unrelated')}",
        f"- 冲突候选：{engine.get('conflict_count')}；不确定候选："
        f"{engine.get('uncertain_count')}",
        f"- 实体计数：{_render_counts(engine.get('entity_counts') or {})}",
        f"- 引擎产物：`{engine.get('out_path')}`（schema "
        f"`{engine.get('engine_schema')}`）", '',
    ]
    for group in engine.get('groups') or []:
        lines.append(f"- `{group.get('event_id')}`：{group.get('size')} 条 "
                     f"（{'、'.join(group.get('observation_ids') or [])}）；"
                     f"游戏 {'、'.join(group.get('games') or []) or '—'}")
    lines.append('')

    lines += ['## 4. 预算探针（同一 pack、同一问题）', '',
              '| 预算 | 入选 | 用量 | 关键词覆盖 | 丢弃原因 |',
              '| ---: | ---: | ---: | ---: | --- |']
    for probe in summary.get('probes') or []:
        lines.append(
            f"| {probe.get('budget_chars')} | {probe.get('retained_items')}/"
            f"{probe.get('items_total')} | {probe.get('used_chars')} | "
            f"{_fmt(probe.get('keyword_coverage'))} | "
            f"{_render_counts(probe.get('dropped_reasons') or {})} |")
    lines.append('')

    lines += ['## 5. 边界', '']
    lines += [f'- {item}' for item in summary.get('boundaries') or []]
    lines += ['', '> 复现：见 `docs/V4.37-上下文与事件主链接线.md`。']
    return '\n'.join(lines) + '\n'


def _render_counts(counts: Mapping[str, Any]) -> str:
    return '、'.join(f'{name}({value})' for name, value in counts.items()) or '无'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='python -m research.context_pipeline',
        description='V4.37 上下文包 + 事件引擎：真实事件包离线演示（不联网、不调用模型）')
    parser.add_argument('--pack', default=DEFAULT_PACK_DIR, help='事件包目录（或含多个子包的父目录）')
    parser.add_argument('--out', default=DEFAULT_OUT_DIR, help='输出目录')
    parser.add_argument('--question', default=DEFAULT_QUESTION, help='研究问题')
    parser.add_argument('--budget', type=int, default=DEFAULT_BUDGET_CHARS,
                        help=f'上下文字符预算（默认 {DEFAULT_BUDGET_CHARS}）')
    parser.add_argument('--root', default=None, help='仓库根目录（默认按模块位置推断）')
    args = parser.parse_args(argv)
    try:
        summary = run_demo(args.root, pack=args.pack, question=args.question,
                           budget_chars=args.budget, out_dir=args.out)
    except ContextPipelineError as exc:
        print(f'输入或产物契约不合法：{exc}', file=sys.stderr)
        return 2
    block = summary['bundle']
    engine = summary['engine']
    print(json.dumps({
        'bundle_text_chars': block['text_chars'],
        'used_chars': block['used_chars'],
        'budget': block['budget'],
        'items': f"{block['retained_items']}/{block['items_total']}",
        'used_ids': block['used_ids'],
        'engine_observations': engine['observation_count'],
        'engine_groups': engine['group_count'],
        'engine_same_event_pairs': engine['relation_counts']['same_event'],
        'context_bundle': summary['artifacts']['context_bundle'],
        'event_engine': summary['artifacts']['event_engine'],
        'report': summary['artifacts']['report'],
    }, ensure_ascii=False))
    return 0


__all__ = [
    'CONTEXT_FILE',
    'DEFAULT_BUDGET_CHARS',
    'DEFAULT_OUT_DIR',
    'DEFAULT_PACK_DIR',
    'DEFAULT_QUESTION',
    'DEFAULT_STAGE',
    'ENGINE_FILE',
    'FACT_KIND_MAP',
    'MAX_BUDGET_CHARS',
    'PROBE_BUDGETS',
    'REPORT_FILE',
    'SCHEMA',
    'SUMMARY_FILE',
    'ContextPipelineError',
    'build_context_bundle',
    'enrich_event',
    'main',
    'render_report',
    'run_demo',
]


if __name__ == '__main__':
    raise SystemExit(main())
