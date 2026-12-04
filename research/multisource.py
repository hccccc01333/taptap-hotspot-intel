"""确定性的多来源事件合并与对照（P0-3）。

本模块只做三件可复核的事：

1. **归一化**：URL 去 query/fragment、host 小写并去掉常见的 ``www.`` 前缀；
   正文空白压缩；标题只压缩空白，不改写措辞。
2. **句面印证**：按换行与中文句末标点分句，用「NFKC + 去空白 + 去标点」后
   的句面作为匹配键；同一句面至少出现在 **2 个不同 host** 才算
   ``corroborated``。同一 host 的多篇文章只算一个 host。
3. **冲突候选**：把同一句里的日期/数字替换成占位符得到「主谓骨架」，同一骨架
   下不同来源给出不同日期/数字时，列为 ``conflict_candidates``。

边界（写进输出与文档，不用模型兜底）：

- 这是**词面匹配**：字面相同不等于语义等价，也不等于事实为真；
- 冲突候选只是**待人工核对的候选**，模块不裁决哪一侧正确；
- 模块不访问网络、不调用模型、不修改研究循环；来源权威性不在本模块判断。

输入既可以是 ``research`` 事件包里的 ``evidence.json``（读取 ``event`` /
``article``），也可以是扁平字典::

    {"url": "...", "title": "...", "body": "...", "published_at": ""}
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

from acquisition.model import DATE_RE
from context.file_io import atomic_write_json, atomic_write_text

SCHEMA = 'research-multisource-merge-v0.1'
MIN_SOURCES = 2
#: 句子最短字符数（含标点）；低于它的导航、按钮、编号不参与句面印证。
MIN_SENTENCE_CHARS = 10
#: 冲突候选的统一提醒语；下游展示不得删掉这句话。
CONFLICT_NOTE = '这是待人工核对的候选，不是事实判断；不裁决哪一侧正确。'

#: 按换行与中文句末标点切分；英文句点不切（避免拆开小数、缩写与 URL）。
_SENTENCE_RE = re.compile(r'[^。！？!?；;…\r\n]+[。！？!?；;…]*')
_WS_RE = re.compile(r'\s+')
_NUMBER_RE = re.compile(r'\d+(?:\.\d+)?%?')


class MultisourceError(ValueError):
    """来源数据不满足合并契约。"""


@dataclass(frozen=True)
class NormalizedSource:
    """一个已归一化的来源。

    ``body`` 是空白压缩后的正文，用于输出；``raw_body`` 保留换行，用于分句。
    两者都不做语义改写。
    """

    source_id: str
    url: str
    host: str
    title: str
    body: str
    published_at: str
    memory: Any = None
    raw_body: str = ''

    def as_dict(self) -> dict[str, Any]:
        return {
            'source_id': self.source_id,
            'url': self.url,
            'host': self.host,
            'title': self.title,
            'published_at': self.published_at,
            'memory': self.memory,
            'body_chars': len(self.body),
            'raw_body_chars': len(self.raw_body),
        }


@dataclass(frozen=True)
class _AtomProfile:
    """句子的主谓骨架与日期/数字原子；只用于冲突候选。"""

    skeleton: str
    dates: tuple[str, ...]
    numbers: tuple[str, ...]


def _text(value: Any, field: str) -> str:
    if value is None:
        return ''
    if not isinstance(value, str):
        raise MultisourceError(f'{field} 必须是字符串或 null')
    return value


def _nfkc(value: str) -> str:
    return unicodedata.normalize('NFKC', str(value or ''))


def compress_whitespace(text: Any) -> str:
    """合并连续空白并去掉首尾空白；不改动文字、标点与全半角。"""
    return _WS_RE.sub(' ', str(text or '')).strip()


def normalize_url(url: Any) -> str:
    """去掉 query/fragment，规范 scheme/host；host 去掉 ``www.`` 前缀。"""
    text = str(url or '').strip()
    if not text:
        raise MultisourceError('来源缺少 url')
    if any(char.isspace() for char in text):
        raise MultisourceError(f'url 不能包含空白字符: {text!r}')
    if text.startswith('//'):
        text = 'https:' + text
    try:
        parts = urlsplit(text)
        host = (parts.hostname or '').lower().rstrip('.')
        port = parts.port
    except ValueError as exc:
        raise MultisourceError(f'url 无法解析: {text!r}') from exc
    scheme = parts.scheme.lower()
    if scheme not in ('http', 'https'):
        raise MultisourceError(f'url 必须是 HTTP/HTTPS 地址: {text!r}')
    if not host:
        raise MultisourceError(f'url 缺少 host: {text!r}')
    if parts.username is not None or parts.password is not None:
        raise MultisourceError('url 不能携带用户名或密码')
    if host.startswith('www.'):
        host = host[4:]
    default_port = 443 if scheme == 'https' else 80
    netloc = host if port in (None, default_port) else f'{host}:{port}'
    # 只保留 path；query 与 fragment 按契约丢弃。
    return urlunsplit((scheme, netloc, parts.path or '/', '', ''))


def extract_host(url: Any) -> str:
    """取归一化后的 host；与 :func:`normalize_url` 使用同一规则。"""
    return (urlsplit(normalize_url(url)).hostname or '').lower()


def sentence_key(text: Any) -> str:
    """句面匹配键：NFKC 后去掉空白、标点与格式控制字符。

    不做同义词、分词、大小写或语序变换；大小写差异仍视为不同句面。
    """
    value = _nfkc(str(text or ''))
    kept: list[str] = []
    for char in value:
        if char.isspace():
            continue
        category = unicodedata.category(char)
        if category.startswith('P') or category in ('Cf', 'Cc'):
            continue
        kept.append(char)
    return ''.join(kept)


def extract_sentences(text: Any, *,
                      min_chars: int = MIN_SENTENCE_CHARS) -> tuple[str, ...]:
    """按换行 + 中文句末标点分句，保留句末标点并做长度过滤。

    同一来源内归一化后重复的句子只保留第一次出现，避免标题/正文重复
    虚增句子数。``min_chars`` 统计的是压缩空白后的字符数。
    """
    if isinstance(min_chars, bool) or not isinstance(min_chars, int) or min_chars < 1:
        raise MultisourceError('min_chars 必须是正整数')
    seen: set[str] = set()
    sentences: list[str] = []
    for match in _SENTENCE_RE.finditer(str(text or '')):
        sentence = compress_whitespace(match.group(0))
        if len(sentence) < min_chars:
            continue
        if sum(1 for char in sentence if char.isalnum()) < 4:
            continue
        key = sentence_key(sentence)
        if not key or key in seen:
            continue
        seen.add(key)
        sentences.append(sentence)
    return tuple(sentences)


def normalize_source(record: Mapping[str, Any], *,
                     source_id: str = 'source_1') -> NormalizedSource:
    """把事件包证据或扁平来源字典归一化为 :class:`NormalizedSource`。

    事件包形态读取 ``event`` / ``article``；扁平形态读取顶层
    ``url/title/body/published_at/memory``。缺失正文或非法 URL 直接报错，
    不制造空来源。``--fetch`` 生成的来源也走同一函数。
    """
    if not isinstance(record, Mapping):
        raise MultisourceError('来源必须是 JSON 对象/映射')
    article = record.get('article')
    event = record.get('event')
    if article is not None:
        if not isinstance(article, Mapping):
            raise MultisourceError('article 必须是 JSON 对象')
        body_raw = article.get('body')
        url_raw = article.get('url') or (event.get('url') if isinstance(event, Mapping) else '')
        title_raw = article.get('title') or (event.get('title') if isinstance(event, Mapping) else '')
        published_raw = record.get('published_at')
        if not published_raw:
            published_raw = article.get('published_at')
        if not published_raw and isinstance(event, Mapping):
            published_raw = event.get('published_at')
        memory = record.get('memory')
        if memory is None and isinstance(event, Mapping) and event.get('event_id'):
            memory = {'event_id': str(event['event_id'])}
    else:
        body_raw = record.get('body')
        url_raw = record.get('url')
        title_raw = record.get('title')
        published_raw = record.get('published_at')
        memory = record.get('memory')

    body_text = _text(body_raw, 'body')
    body = compress_whitespace(body_text)
    if not body:
        raise MultisourceError('来源正文为空')
    if memory is not None:
        try:
            json.dumps(memory, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise MultisourceError('memory 必须可序列化为 JSON') from exc
    clean_id = str(source_id or '').strip()
    if not clean_id:
        raise MultisourceError('source_id 不能为空')
    return NormalizedSource(
        source_id=clean_id,
        url=normalize_url(url_raw),
        host=extract_host(url_raw),
        title=compress_whitespace(_text(title_raw, 'title')),
        body=body,
        published_at=compress_whitespace(_text(published_raw, 'published_at')),
        memory=memory,
        raw_body=body_text,
    )


def _strip_for_skeleton(text: str) -> str:
    kept: list[str] = []
    for char in _nfkc(text):
        if char.isspace():
            continue
        category = unicodedata.category(char)
        if category.startswith('P') or category in ('Cf', 'Cc'):
            continue
        kept.append(char)
    return ''.join(kept)


def _compact_atom(text: str) -> str:
    return re.sub(r'\s+', '', _nfkc(text))


def _scan_plain(segment: str, pieces: list[str], numbers: list[str]) -> None:
    cursor = 0
    for match in _NUMBER_RE.finditer(segment):
        pieces.append(_strip_for_skeleton(segment[cursor:match.start()]))
        pieces.append('#N#')
        numbers.append(_compact_atom(match.group(0)))
        cursor = match.end()
    pieces.append(_strip_for_skeleton(segment[cursor:]))


def _atom_profile(text: str) -> _AtomProfile:
    """把日期/数字替换为占位符；日期优先，避免把日期拆成多个数字。"""
    value = _nfkc(text)
    dates: list[str] = []
    numbers: list[str] = []
    pieces: list[str] = []
    cursor = 0
    for match in DATE_RE.finditer(value):
        _scan_plain(value[cursor:match.start()], pieces, numbers)
        pieces.append('#D#')
        dates.append(_compact_atom(match.group(0)))
        cursor = match.end()
    _scan_plain(value[cursor:], pieces, numbers)
    return _AtomProfile(skeleton=''.join(pieces),
                        dates=tuple(sorted(set(dates))),
                        numbers=tuple(sorted(set(numbers))))


def _conflict_kind(items: Sequence[tuple[Mapping[str, Any], _AtomProfile]]) -> str:
    has_date = any(profile.dates for _, profile in items)
    has_number = any(profile.numbers for _, profile in items)
    if has_date and has_number:
        return 'mixed'
    return 'date' if has_date else 'number'


def _find_conflicts(records: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    grouped: dict[str, list[tuple[Mapping[str, Any], _AtomProfile]]] = {}
    for record in records:
        profile = _atom_profile(str(record['text']))
        if not profile.dates and not profile.numbers:
            continue
        grouped.setdefault(profile.skeleton, []).append((record, profile))

    conflicts: list[dict[str, Any]] = []
    for skeleton, items in grouped.items():
        if len(items) < 2:
            continue
        by_source: dict[str, set[tuple[tuple[str, ...], tuple[str, ...]]]] = {}
        for record, profile in items:
            by_source.setdefault(str(record['source_id']), set()).add(
                (profile.dates, profile.numbers))
        if len(by_source) < 2:
            continue
        # 保守判定：只有两个来源的取值集合完全不相交才算冲突；
        # 一侧给出更完整的日期/数字集合时，视为信息量差异，不报冲突。
        sets = list(by_source.values())
        disjoint = any(
            not (left & right)
            for index, left in enumerate(sets)
            for right in sets[index + 1:]
        )
        if not disjoint:
            continue

        ordered: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
        seen: set[tuple[tuple[str, ...], tuple[str, ...]]] = set()
        for _, profile in items:
            signature = (profile.dates, profile.numbers)
            if signature not in seen:
                seen.add(signature)
                ordered.append(signature)

        values: list[dict[str, Any]] = []
        for signature in ordered:
            sources: list[dict[str, Any]] = []
            for record, profile in items:
                if (profile.dates, profile.numbers) != signature:
                    continue
                sources.append({
                    'source_id': record['source_id'],
                    'host': record['host'],
                    'url': record['url'],
                    'sentence_id': record['sentence_id'],
                    'text': record['text'],
                })
            values.append({'dates': list(signature[0]),
                           'numbers': list(signature[1]),
                           'sources': sources})

        conflicts.append({
            'kind': _conflict_kind(items),
            'skeleton': skeleton,
            'source_count': len(by_source),
            'hosts': sorted({str(record['host']) for record, _ in items}),
            'values': values,
            'note': CONFLICT_NOTE,
        })
    return conflicts


def _fingerprint(sources: Sequence[NormalizedSource]) -> str:
    payload = [{
        'url': source.url,
        'title': source.title,
        'body': source.raw_body,
        'published_at': source.published_at,
        'memory': source.memory,
    } for source in sources]
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                           separators=(',', ':'), default=str)
    return 'sha256:' + hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def merge_sources(sources: Iterable[Mapping[str, Any] | NormalizedSource], *,
                  min_sentence_chars: int = MIN_SENTENCE_CHARS) -> dict[str, Any]:
    """合并 2..N 个来源，返回可 JSON 序列化的 ``merge.json`` 结构。

    输出只包含确定性字段：同一输入（顺序相同）得到同一结构，不含时间戳。
    """
    if isinstance(sources, (str, bytes, Mapping)):
        raise MultisourceError('sources 必须是来源序列，不是单个字符串/映射')
    try:
        items = list(sources)
    except TypeError as exc:
        raise MultisourceError('sources 必须是可迭代的来源序列') from exc
    if len(items) < MIN_SOURCES:
        raise MultisourceError(f'至少需要 {MIN_SOURCES} 个来源，得到 {len(items)} 个')

    normalized: list[NormalizedSource] = []
    seen_ids: set[str] = set()
    for index, item in enumerate(items, start=1):
        if isinstance(item, NormalizedSource):
            source = item
        elif isinstance(item, Mapping):
            provided = item.get('source_id')
            if provided is not None and not isinstance(provided, str):
                raise MultisourceError(f'source_{index} 的 source_id 必须是字符串')
            source = normalize_source(item, source_id=provided or f'source_{index}')
        else:
            raise MultisourceError(f'第 {index} 个来源必须是映射或 NormalizedSource')
        if source.source_id in seen_ids:
            raise MultisourceError(f'来源 id 重复: {source.source_id!r}')
        seen_ids.add(source.source_id)
        normalized.append(source)

    records: list[dict[str, Any]] = []
    source_entries: list[dict[str, Any]] = []
    for source in normalized:
        sentences = extract_sentences(source.raw_body or source.body,
                                      min_chars=min_sentence_chars)
        entry = source.as_dict()
        entry['sentence_count'] = len(sentences)
        source_entries.append(entry)
        for index, sentence in enumerate(sentences, start=1):
            records.append({
                'sentence_id': f'{source.source_id}:s{index:03d}',
                'source_id': source.source_id,
                'host': source.host,
                'url': source.url,
                'text': sentence,
                'key': sentence_key(sentence),
            })

    groups: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        groups.setdefault(str(record['key']), []).append(record)

    corroborated: list[dict[str, Any]] = []
    single_source: list[dict[str, Any]] = []
    same_host_only = 0
    for items_in_group in groups.values():
        hosts = sorted({str(record['host']) for record in items_in_group})
        texts = [str(record['text']) for record in items_in_group]
        entry = {
            'text': texts[0],
            'match': 'exact' if len(set(texts)) == 1 else 'normalized',
            'host_count': len(hosts),
            'hosts': hosts,
            'source_count': len(items_in_group),
            'sources': [{
                'source_id': record['source_id'],
                'host': record['host'],
                'url': record['url'],
                'sentence_id': record['sentence_id'],
                'text': record['text'],
            } for record in items_in_group],
        }
        if len(hosts) >= 2:
            corroborated.append(entry)
        else:
            single_source.append(entry)
            if len(items_in_group) >= 2:
                same_host_only += 1

    conflicts = _find_conflicts(records)
    all_hosts = sorted({source.host for source in normalized})
    coverage = {
        'source_count': len(normalized),
        'host_count': len(all_hosts),
        'hosts': all_hosts,
        'sentence_count': len(groups),
        'sentence_instances': len(records),
        'corroborated_count': len(corroborated),
        'single_source_count': len(single_source),
        'same_host_only_count': same_host_only,
        'conflict_candidate_count': len(conflicts),
        'min_sentence_chars': min_sentence_chars,
    }
    return {
        'schema': SCHEMA,
        'fingerprint': _fingerprint(normalized),
        'coverage': coverage,
        'sources': source_entries,
        'corroborated': corroborated,
        'single_source': single_source,
        'conflict_candidates': conflicts,
        'notes': [
            '句面印证是词面匹配（NFKC、去空白、去标点后完全相同），不是语义等价判断。',
            '同一 host 的多篇文章只算一个 host，不构成跨来源印证。',
            '冲突候选只表示同一主谓骨架下数字/日期不同，需要人工核对原文，不是事实判断。',
            '本模块不访问网络、不调用模型，也不判断来源权威性或跨来源真相。',
        ],
    }


def _md_cell(value: Any) -> str:
    return compress_whitespace(str(value or '')).replace('|', r'\|')


def _quote(text: Any) -> str:
    lines = str(text or '').splitlines() or ['']
    return '\n'.join(f'> {line}' for line in lines)


def render_report(merge: Mapping[str, Any]) -> str:
    """把合并结构渲染成供人阅读的 ``report.md``（不做额外判断）。"""
    coverage = merge['coverage']
    sources = merge.get('sources') or []
    lines = [
        '# 多来源事件合并报告', '',
        '> 本报告由 `research/multisource.py` 确定性生成：只做词面匹配（不是语义等价判断）',
        '> 与数字/日期对照，不裁决事实、不宣称跨来源真相。', '',
    ]

    run = merge.get('run') or {}
    if run:
        lines += ['## 0. 本次运行', '']
        evidence_files = run.get('evidence_files') or []
        if evidence_files:
            lines.append('- 证据文件：')
            lines += [f'  - `{path}`' for path in evidence_files]
        fetch_urls = run.get('fetch_urls') or []
        if fetch_urls:
            lines.append(f'- Fetch 目标：{len(fetch_urls)} 个；网络调用 {run.get("network_calls", 0)} 次（不重试）')
            for attempt in run.get('fetch_attempts') or []:
                detail = f'（{attempt.get("error")}）' if attempt.get('error') else ''
                lines.append(f'  - `{attempt.get("url")}`：{attempt.get("status")}，'
                             f'{attempt.get("chars", 0)} 字符{detail}')
        lines.append('')

    lines += [
        '## 1. 覆盖统计', '',
        '| 指标 | 数值 |', '| --- | --- |',
        f"| 来源数 | {coverage['source_count']} |",
        f"| host 数 | {coverage['host_count']} |",
        f"| 句子数（归一化后句面组） | {coverage['sentence_count']} |",
        f"| 句子实例数（逐来源分句） | {coverage.get('sentence_instances', 0)} |",
        f"| 跨来源印证（≥2 host） | {coverage['corroborated_count']} |",
        f"| 单来源句面 | {coverage['single_source_count']} |",
        f"| 其中：仅同 host 多篇 | {coverage.get('same_host_only_count', 0)} |",
        f"| 冲突候选 | {coverage['conflict_candidate_count']} |",
        f"| 分句最短字符数 | {coverage.get('min_sentence_chars', MIN_SENTENCE_CHARS)} |",
        '',
        '**计数口径**：句子数按「NFKC + 去空白 + 去标点」后的句面分组统计；'
        '同一句面在同一来源内重复只计一次。`corroborated_count + single_source_count = sentence_count`。',
        '',
        '## 2. 来源', '',
        '| ID | host | 标题 | published_at | 句数 | 正文字符 | URL |',
        '| --- | --- | --- | --- | ---: | ---: | --- |',
    ]
    for source in sources:
        lines.append(
            f"| {_md_cell(source.get('source_id'))} | {_md_cell(source.get('host'))} | "
            f"{_md_cell(source.get('title'))} | {_md_cell(source.get('published_at')) or '—'} | "
            f"{source.get('sentence_count', 0)} | {source.get('body_chars', 0)} | "
            f"{_md_cell(source.get('url'))} |")
    lines.append('')

    corroborated = merge.get('corroborated') or []
    lines += [f'## 3. 跨来源印证（{len(corroborated)}）', '',
              '判定：同一句面出现在 **≥2 个不同 host**。同一 host 多篇不计。', '']
    if not corroborated:
        lines += ['无。没有句面同时出现在两个及以上不同 host。', '']
    for index, item in enumerate(corroborated, start=1):
        lines += [f'### 3.{index} host 数 {item["host_count"]}｜匹配方式 {item["match"]}', '',
                  _quote(item['text']), '']
        for source in item['sources']:
            lines.append(f"- `{source['source_id']}` — {source['host']} — {source['url']}")
        lines.append('')

    single = merge.get('single_source') or []
    lines += [f'## 4. 单来源句面（{len(single)}）', '',
              '只出现在一个 host 的句面；保留清单，不据此推断真假。', '']
    if not single:
        lines += ['无。', '']
    for item in single:
        lines.append(f"- {item['text']}")
        for source in item['sources']:
            lines.append(f"  - `{source['source_id']}`（{source['host']}）{source['url']}")
    lines.append('')

    conflicts = merge.get('conflict_candidates') or []
    lines += [f'## 5. 冲突候选（{len(conflicts)}）', '',
              f'> {CONFLICT_NOTE}', '']
    if not conflicts:
        lines += ['无。没有发现「同一主谓骨架、不同日期/数字」的组合；'
                  '这不代表来源之间没有语义冲突。', '']
    for index, item in enumerate(conflicts, start=1):
        lines += [f'### 5.{index} {item["kind"]} 不一致｜{item["source_count"]} 个来源', '',
                  f'- 主谓骨架（日期/数字已占位）：`{item["skeleton"]}`',
                  f"- 涉及 host：{', '.join(item['hosts'])}", '']
        for value_index, value in enumerate(item['values'], start=1):
            label = f'值 {value_index}'
            pieces = []
            if value['dates']:
                pieces.append('日期：' + '、'.join(value['dates']))
            if value['numbers']:
                pieces.append('数字：' + '、'.join(value['numbers']))
            lines.append(f"- **{label}** {'；'.join(pieces)}")
            for source in value['sources']:
                lines.append('  - 原文：')
                lines.append('    ' + _quote(source['text']).replace('\n', '\n    '))
                lines.append(f"  - 来源：`{source['source_id']}` — {source['host']} — {source['url']}")
        lines += ['', f"> 提醒：{item['note']}", '']

    lines += ['## 6. 局限（必须与结论一起阅读）', '',
              '- **词面不等于语义**：句面相同只证明字面一致，可能是官方通稿、转载或模板；'
              '句面不同也不代表事实冲突。',
              '- **印证不等于独立**：多个 host 可能互相转载；本模块不判断来源独立性、'
              '权威性或首发时间。',
              '- **冲突候选不是裁决**：只比较同一主谓骨架下的日期/数字，改写句、'
              '中文数字（如「十月」）和不同统计口径都可能漏报或误报。',
              '- **分句是启发式**：按换行与中文句末标点切分；无标点的长段落可能被合并，'
              '短于阈值的句子会被过滤。',
              '- **URL 归一化有损**：丢弃 query 与 fragment，可能把同一页面的不同标签页'
              '视为同一 URL；host 去掉 `www.` 只是常见同站归一。',
              '- 本报告不回答「哪个来源更可信」，也不宣称跨来源真相。', '',
              '> 生成方式：确定性代码；未调用模型、未联网（除脚本显式 `--fetch` 外）。']
    return '\n'.join(lines) + '\n'


def write_merge(merge: Mapping[str, Any], out_dir: str | Path) -> tuple[Path, Path]:
    """写出 ``merge.json`` 与 ``report.md``，返回两个路径。"""
    folder = Path(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    merge_path = folder / 'merge.json'
    report_path = folder / 'report.md'
    atomic_write_json(merge_path, dict(merge))
    atomic_write_text(report_path, render_report(merge))
    return merge_path, report_path


__all__ = ['CONFLICT_NOTE', 'MIN_SENTENCE_CHARS', 'MIN_SOURCES', 'MultisourceError',
           'NormalizedSource', 'SCHEMA', 'compress_whitespace', 'extract_host',
           'extract_sentences', 'merge_sources', 'normalize_source', 'normalize_url',
           'render_report', 'sentence_key', 'write_merge']
