"""跨平台事件追踪：DeepSeek Search + Fetch 生成一条可复核的时间线（V4.11 第一版）。

用法::

    python -X utf8 scripts/v4_cross_platform_trace.py \
      --event "明日方舟 制作组通讯70期" \
      --event "蓝色星原 旅迹测试" \
      --platforms taptap,bilibili,xiaohongshu,douyin,media \
      --out docs_local/evaluations/v4.11-cross-platform-20261204

边界（与 ``docs/V4.11-跨平台事件追踪.md`` 一致）：

- **只做公开检索**：不登录、不绕限制、不解析登录墙内容；
- **平台按结果 host 归属**，不按 query 归属；四个 UGC 平台之外的公开网页归 ``media``；
- 每个平台固定 2 条 query，每个事件最多 Fetch 2 个页面；单事件调用上限默认 12，
  脚本硬上限 24，整个运行默认总预算 24（``--total-budget``）；
- 抓不到正文的条目只记标题与摘要，note 标注「未见正文」，**不补造正文**；
- URL 必须是无参数无片段的 https：只清跟踪参数，仍带必要参数时按契约跳过并写进
  ``run.json``，不臆造页面身份；
- 搜索结果里的 ``date`` 才可能作为发布时间；正文里的日期（活动/直播/发放时间）
  不反推为发布时间；
- 输出只写到 ``--out``；``docs_local/`` 不入库，不 commit、不 push。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from acquisition.model import now_iso  # noqa: E402
from acquisition.providers.base import ProviderResult, failed  # noqa: E402
from acquisition.providers.deepseek import DeepSeekProvider  # noqa: E402
from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402
from research.cross_platform import (  # noqa: E402
    MAX_TITLE_CHARS,
    PLATFORM_LABELS,
    PLATFORMS,
    CrossPlatformError,
    TimelineObservation,
    build_timeline,
    content_digest,
    infer_signal_type,
    normalize_platform,
    platform_of_url,
    tracking_query_clean,
    url_key,
    validate_published_at,
    write_outputs,
)

SCHEMA = 'v4-cross-platform-trace-v0.1'
#: 每个平台的检索词。2 条/平台 = 单事件 10 次 Search。
QUERY_TEMPLATES: dict[str, tuple[str, ...]] = {
    'taptap': ('{event} site:taptap.cn', '{event} 玩家 讨论 site:taptap.cn'),
    'bilibili': ('{event} site:bilibili.com', '{event} 视频 site:bilibili.com'),
    'xiaohongshu': ('{event} site:xiaohongshu.com', '{event} 笔记 site:xiaohongshu.com'),
    'douyin': ('{event} site:douyin.com', '{event} 视频 site:douyin.com'),
    'media': ('{event} 公告', '{event} 新闻 报道'),
}
DEFAULT_PLATFORMS = PLATFORMS
SEARCH_LIMIT = 8
MAX_FETCH_PER_EVENT = 2
DEFAULT_MAX_CALLS_PER_EVENT = 12
HARD_MAX_CALLS_PER_EVENT = 24
DEFAULT_TOTAL_BUDGET = 24
HARD_TOTAL_BUDGET = 96
DEFAULT_PAUSE_SECONDS = 0.5
#: Fetch 优先抓这些站点的正文：官方公告与 wiki 通常有可解析正文。
FETCH_PREFERRED_HOSTS = ('ak.hypergryph.com', 'hypergryph.com', 'wiki.biligame.com',
                         'prts.wiki', 'www.taptap.cn', 'taptap.cn')

_DATE_PATTERNS = (
    re.compile(r'^(?P<y>\d{4})[-/](?P<m>\d{1,2})[-/](?P<d>\d{1,2})$'),
    re.compile(r'^(?P<y>\d{4})年(?P<m>\d{1,2})月(?P<d>\d{1,2})日$'),
)


class ScriptError(RuntimeError):
    """配置错误：不消耗任何网络调用。"""


@dataclass
class CallBudget:
    """一次运行（或一个事件）的网络调用预算；``begin`` 超出即返回 ``None``。"""

    limit: int
    calls: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.limit < 0:
            raise ScriptError('预算不能为负')

    @property
    def used(self) -> int:
        return len(self.calls)

    @property
    def remaining(self) -> int:
        return max(0, self.limit - self.used)

    def begin(self, capability: str, detail: str) -> dict[str, Any] | None:
        if self.used >= self.limit:
            return None
        entry: dict[str, Any] = {'seq': self.used + 1, 'capability': capability,
                                 'detail': detail, 'status': 'not_called'}
        self.calls.append(entry)
        return entry


@dataclass
class Candidate:
    """一条通过检索得到的候选；抓取成功后原地升级 digest。"""

    platform: str
    url: str
    title: str
    published_at: str | None
    signal_type: str
    digest: str
    digest_basis: str
    body_chars: int = 0
    fetched: bool = False
    queries: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# --------------------------------------------------------------------- 小工具
def _slug(text: str) -> str:
    cleaned = re.sub(r'[^\w\u4e00-\u9fff]+', '-', str(text or '').strip()).strip('-')
    return cleaned or 'event'


def _safe_search(provider: Any, query: str, limit: int) -> ProviderResult:
    try:
        return provider.search(query, limit=limit)
    except Exception as exc:  # 供应商已自捕获；这里兜底假 provider / 客户端异常
        return failed('deepseek', 'search', f'{type(exc).__name__}: {exc}')


def _safe_fetch(provider: Any, url: str) -> ProviderResult:
    try:
        return provider.fetch(url)
    except Exception as exc:
        return failed('deepseek', 'fetch', f'{type(exc).__name__}: {exc}')


def _clean_url(raw: Any) -> tuple[str | None, str]:
    """清跟踪参数与片段；仍带参数、非 https 或不可解析时返回原因。"""
    text = str(raw or '').strip()
    if not text:
        return None, '搜索结果缺少 url'
    cleaned = tracking_query_clean(text)
    if not cleaned:
        return None, 'url 为空'
    if '?' in cleaned:
        query = urlsplit(cleaned).query
        return None, f'URL 带必要查询参数（{query}），按契约不进入时间线'
    if urlsplit(cleaned).scheme.lower() != 'https':
        return None, f'URL 不是 https（{urlsplit(cleaned).scheme or "空 scheme"}）'
    return cleaned, ''


def _coerce_published_at(raw: Any) -> tuple[str | None, str]:
    """把搜索结果的 ``date`` 规整成契约可接受的 ISO 字符串；失败按缺失处理。"""
    text = '' if raw is None else str(raw).strip()
    if not text:
        return None, '搜索结果未提供发布时间'
    for pattern in _DATE_PATTERNS:
        match = pattern.match(text)
        if match:
            return (f"{int(match['y']):04d}-{int(match['m']):02d}-{int(match['d']):02d}", '')
    try:
        return validate_published_at(text), ''
    except CrossPlatformError:
        pass
    try:
        return validate_published_at(text.replace(' ', 'T', 1)), '发布时间无时区，按 +08:00 解释'
    except CrossPlatformError:
        return None, f'搜索结果 date 无法解析（{text}），按缺失处理'


def _basis_note(candidate: Candidate) -> str:
    if candidate.fetched:
        return f'已抓取正文（{candidate.body_chars} 字符），digest 基于正文'
    if candidate.digest_basis == 'body':
        return (f'搜索结果含正文（{candidate.body_chars} 字符），未额外抓取，'
                'digest 基于正文')
    if candidate.digest_basis == 'summary':
        return '未见正文，仅标题与摘要，digest 基于摘要'
    return '未见正文，且无摘要，digest 基于标题'


def _collect(raw: Any, query_platform: str, query: str,
             candidates: dict[str, Candidate], skipped: list[dict[str, str]]) -> None:
    if not isinstance(raw, Mapping):
        skipped.append({'url': '', 'query': query, 'reason': '搜索结果不是对象'})
        return
    url, reason = _clean_url(raw.get('url'))
    if url is None:
        skipped.append({'url': str(raw.get('url') or ''), 'query': query, 'reason': reason})
        return
    key = url_key(url)
    if key in candidates:
        candidates[key].queries.append(query)
        return
    title = ' '.join(str(raw.get('title') or '').split())
    notes: list[str] = []
    if len(title) > MAX_TITLE_CHARS:
        title = title[:MAX_TITLE_CHARS - 1] + '…'
        notes.append('标题超长已截断')
    summary = ' '.join(str(raw.get('summary') or raw.get('snippet') or '').split())
    body = str(raw.get('content') or '')
    published, date_note = _coerce_published_at(raw.get('date'))
    if date_note:
        notes.append(date_note)
    platform = platform_of_url(url)
    if platform != query_platform:
        notes.append(f'检索来自{PLATFORM_LABELS[query_platform]}查询，'
                     f'站点按 host 归为{PLATFORM_LABELS[platform]}')
    if not title:
        notes.append('搜索结果未提供标题')
    if body.strip():
        basis, body_chars = 'body', len(body.strip())
    elif summary:
        basis, body_chars = 'summary', 0
    else:
        basis, body_chars = 'title', 0
    candidates[key] = Candidate(
        platform=platform, url=url, title=title, published_at=published,
        signal_type=infer_signal_type(url, title, platform=platform),
        digest=content_digest(body or summary or title or url),
        digest_basis=basis, body_chars=body_chars, queries=[query], notes=notes)


def _fetch_targets(candidates: Iterable[Candidate], limit: int) -> list[Candidate]:
    def score(candidate: Candidate) -> tuple[int, int, str]:
        host = (urlsplit(candidate.url).hostname or '').lower()
        rank = len(FETCH_PREFERRED_HOSTS)
        for index, domain in enumerate(FETCH_PREFERRED_HOSTS):
            if host == domain or host.endswith('.' + domain):
                rank = index
                break
        return (1 if candidate.digest_basis == 'body' else 0, rank, candidate.url)

    ordered = sorted(candidates, key=score)
    return ordered[:max(0, limit)]


# --------------------------------------------------------------------- 主流程
def trace_event(provider: Any, event: str, *, platforms: Sequence[str], out_dir: str | Path,
                budget: CallBudget, generated_at: str | None = None,
                max_fetch: int = MAX_FETCH_PER_EVENT,
                search_limit: int = SEARCH_LIMIT,
                pause: float = DEFAULT_PAUSE_SECONDS) -> dict[str, Any]:
    """检索一个事件、抓取少量正文、构建时间线并落盘；返回运行摘要。"""
    event_text = str(event or '').strip()
    if not event_text:
        raise ScriptError('event 不能为空')
    resolved: list[str] = []
    for item in platforms:
        platform = normalize_platform(item)
        if platform not in resolved:
            resolved.append(platform)
    if not resolved:
        raise ScriptError('platforms 不能为空')
    stamp = (generated_at or now_iso()).strip()
    started_at = stamp
    directory = Path(out_dir)
    skipped: list[dict[str, str]] = []
    candidates: dict[str, Candidate] = {}
    notes: list[str] = []
    search_items = 0
    queries = [(platform, template.format(event=event_text))
               for platform in resolved for template in QUERY_TEMPLATES[platform]]
    exhausted = False
    for platform, query in queries:
        if exhausted:
            break
        entry = budget.begin('search', query)
        if entry is None:
            exhausted = True
            break
        result = _safe_search(provider, query, search_limit)
        entry.update({'status': result.status, 'items': len(result.items),
                      'error': result.error or '', 'query_platform': platform})
        if result.status != 'ok':
            continue
        search_items += len(result.items)
        for raw in result.items:
            _collect(raw, platform, query, candidates, skipped)
        if pause > 0:
            time.sleep(pause)
    if exhausted:
        notes.append(f'单事件预算 {budget.limit} 次已用尽，剩余检索词未执行')
    targets = _fetch_targets(candidates.values(), min(max_fetch, budget.remaining))
    fetch_attempts: list[dict[str, Any]] = []
    for candidate in targets:
        entry = budget.begin('fetch', candidate.url)
        if entry is None:
            break
        result = _safe_fetch(provider, candidate.url)
        entry.update({'status': result.status, 'chars': len(result.text or ''),
                      'error': result.error or ''})
        if result.status == 'ok' and (result.text or '').strip():
            candidate.digest = content_digest(result.text)
            candidate.digest_basis = 'body'
            candidate.fetched = True
            candidate.body_chars = len(result.text)
            if not candidate.title and result.title:
                candidate.title = ' '.join(result.title.split())[:MAX_TITLE_CHARS]
        else:
            candidate.notes.append(f'正文抓取失败：{result.error or result.status}')
        fetch_attempts.append({'url': candidate.url, 'status': result.status,
                               'fetched': candidate.fetched,
                               'chars': len(result.text or ''),
                               'error': result.error or ''})
        if pause > 0:
            time.sleep(pause)
    observations: list[TimelineObservation] = []
    for candidate in candidates.values():
        note = '；'.join([_basis_note(candidate), *candidate.notes])
        try:
            observations.append(TimelineObservation(
                platform=candidate.platform, url=candidate.url, title=candidate.title,
                observed_at=stamp, published_at=candidate.published_at,
                signal_type=candidate.signal_type, digest=candidate.digest, note=note))
        except CrossPlatformError as exc:
            skipped.append({'url': candidate.url, 'query': '', 'reason': str(exc)})
    timeline = build_timeline(observations, event=event_text, generated_at=stamp)
    json_path, markdown_path = write_outputs(timeline, directory)
    coverage = timeline.coverage
    run = {
        'schema': SCHEMA,
        'event': event_text,
        'platforms': resolved,
        'started_at': started_at,
        'finished_at': now_iso(),
        'queries': [query for _, query in queries],
        'query_platforms': [platform for platform, _ in queries],
        'call_count': budget.used,
        'calls': budget.calls,
        'search_items': search_items,
        'candidate_count': len(candidates),
        'observation_count': coverage['observation_count'],
        'skipped_count': len(skipped),
        'skipped': skipped,
        'fetch_attempts': fetch_attempts,
        'platform_counts': coverage['platform_counts'],
        'platform_labels': coverage['platform_labels'],
        'signal_type_counts': coverage['signal_type_counts'],
        'with_published_at': coverage['with_published_at'],
        'without_published_at': coverage['without_published_at'],
        'first_effective_at': coverage['first_effective_at'],
        'last_effective_at': coverage['last_effective_at'],
        'span_hours': coverage['span_hours'],
        'stages': [{'stage': group.stage, 'label': group.label, 'count': group.count,
                    'reason': group.reason} for group in timeline.stages],
        'notes': notes,
        'timeline_json': str(json_path),
        'report_md': str(markdown_path),
    }
    atomic_write_json(directory / 'run.json', run)
    return run


def _summary_markdown(events: Sequence[Mapping[str, Any]], *, generated_at: str,
                      total_calls: int, out_dir: Path) -> str:
    searches = sum(1 for event in events for call in event['calls']
                   if call['capability'] == 'search')
    fetches = sum(1 for event in events for call in event['calls']
                  if call['capability'] == 'fetch')
    lines = ['# V4.11 跨平台事件追踪：检索运行摘要', '',
             f'- 运行时间：{generated_at}',
             f'- 事件数：{len(events)}',
             f'- 网络调用合计：{total_calls}（Search {searches} / Fetch {fetches}）',
             f'- 输出目录：`{out_dir}`', '',
             '| 事件 | 观察条数 | ' + ' | '.join(PLATFORM_LABELS[item] for item in PLATFORMS)
             + ' | 时间跨度(h) | 调用 |',
             '| --- | --- | ' + ' | '.join('---' for _ in PLATFORMS) + ' | --- | --- |']
    for event in events:
        counts = event['platform_counts']
        cells = [str(counts.get(item, 0)) for item in PLATFORMS]
        lines.append(f"| {event['event']} | {event['observation_count']} | "
                     + ' | '.join(cells)
                     + f" | {event['span_hours']} | {event['call_count']} |")
    lines.extend(['', '## 产物', ''])
    for event in events:
        if event.get('report_md'):
            lines.append(f"- `{event['report_md']}`")
    lines.extend(['', '## 边界', '',
                  '检索召回不等于全量；抓不到正文的条目只记标题与摘要；阶段是启发式候选，'
                  '不判断因果或转化。详见 `docs/V4.11-跨平台事件追踪.md`。', ''])
    return '\n'.join(lines)


def run(provider: Any, events: Sequence[str], *, platforms: Sequence[str],
        out_dir: str | Path, total_budget: int = DEFAULT_TOTAL_BUDGET,
        max_calls_per_event: int = DEFAULT_MAX_CALLS_PER_EVENT,
        max_fetch: int = MAX_FETCH_PER_EVENT, search_limit: int = SEARCH_LIMIT,
        pause: float = DEFAULT_PAUSE_SECONDS, generated_at: str | None = None,
        ) -> dict[str, Any]:
    """对每个事件跑一次追踪，写出 ``summary.json`` / ``summary.md``。"""
    if not events:
        raise ScriptError('至少需要一个 --event')
    if not 1 <= max_fetch <= MAX_FETCH_PER_EVENT:
        raise ScriptError(f'--max-fetch 必须在 1 到 {MAX_FETCH_PER_EVENT} 之间')
    if not 1 <= max_calls_per_event <= HARD_MAX_CALLS_PER_EVENT:
        raise ScriptError(f'--max-calls-per-event 必须在 1 到 {HARD_MAX_CALLS_PER_EVENT} 之间')
    if not 1 <= total_budget <= HARD_TOTAL_BUDGET:
        raise ScriptError(f'--total-budget 必须在 1 到 {HARD_TOTAL_BUDGET} 之间')
    directory = Path(out_dir)
    stamp = (generated_at or now_iso()).strip()
    total = CallBudget(total_budget)
    summaries: list[dict[str, Any]] = []
    for event in events:
        remaining = total.remaining
        if remaining <= 0:
            summaries.append({
                'event': str(event).strip(), 'call_count': 0, 'calls': [],
                'observation_count': 0, 'candidate_count': 0, 'skipped_count': 0,
                'platform_counts': {item: 0 for item in PLATFORMS},
                'signal_type_counts': {}, 'with_published_at': 0,
                'without_published_at': 0, 'first_effective_at': '',
                'last_effective_at': '', 'span_hours': 0.0, 'stages': [],
                'notes': [f'总预算 {total_budget} 次已用尽，本事件未运行'],
                'timeline_json': '', 'report_md': '',
            })
            continue
        budget = CallBudget(min(max_calls_per_event, remaining))
        summary = trace_event(provider, event, platforms=platforms,
                              out_dir=directory / _slug(str(event)),
                              budget=budget, generated_at=stamp, max_fetch=max_fetch,
                              search_limit=search_limit, pause=pause)
        total.calls.extend(budget.calls)
        summaries.append(summary)
    total_calls = sum(item['call_count'] for item in summaries)
    payload = {
        'schema': SCHEMA,
        'generated_at': stamp,
        'platforms': [normalize_platform(item) for item in platforms],
        'total_calls': total_calls,
        'events': [{key: item[key] for key in (
            'event', 'observation_count', 'platform_counts', 'signal_type_counts',
            'with_published_at', 'without_published_at', 'first_effective_at',
            'last_effective_at', 'span_hours', 'call_count', 'candidate_count',
            'skipped_count', 'stages', 'notes', 'timeline_json', 'report_md')}
            for item in summaries],
    }
    atomic_write_json(directory / 'summary.json', payload)
    atomic_write_text(directory / 'summary.md',
                      _summary_markdown(summaries, generated_at=stamp,
                                        total_calls=total_calls, out_dir=directory))
    payload['out'] = str(directory)
    return payload


def _parse_platforms(value: str) -> list[str]:
    parts = [item.strip() for item in str(value or '').split(',') if item.strip()]
    resolved: list[str] = []
    for item in parts:
        platform = normalize_platform(item)
        if platform not in resolved:
            resolved.append(platform)
    return resolved


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--event', action='append', required=True,
                        help='事件关键词；可重复，每个事件一份时间线与运行记录')
    parser.add_argument('--platforms', default=','.join(DEFAULT_PLATFORMS),
                        help='逗号分隔的平台，默认 taptap,bilibili,xiaohongshu,douyin,media')
    parser.add_argument('--out', required=True, help='输出目录（docs_local/ 不入库）')
    parser.add_argument('--max-fetch', type=int, default=MAX_FETCH_PER_EVENT,
                        choices=(1, 2), help='每个事件最多 Fetch 的页面数（1~2）')
    parser.add_argument('--max-calls-per-event', type=int,
                        default=DEFAULT_MAX_CALLS_PER_EVENT,
                        help=f'单事件网络调用上限，默认 {DEFAULT_MAX_CALLS_PER_EVENT}，'
                             f'硬上限 {HARD_MAX_CALLS_PER_EVENT}')
    parser.add_argument('--total-budget', type=int, default=DEFAULT_TOTAL_BUDGET,
                        help=f'本次运行网络调用总预算，默认 {DEFAULT_TOTAL_BUDGET}')
    parser.add_argument('--pause', type=float, default=DEFAULT_PAUSE_SECONDS,
                        help='两次网络调用之间的间隔秒数，默认 0.5')
    args = parser.parse_args(argv)
    try:
        platforms = _parse_platforms(args.platforms)
    except CrossPlatformError as exc:
        print(f'平台参数错误: {exc}', file=sys.stderr)
        return 2
    provider = DeepSeekProvider()
    available, reason = provider.available()
    if not available:
        print(f'DeepSeek 不可用：{reason}；未发起任何网络调用', file=sys.stderr)
        return 2
    try:
        result = run(provider, args.event, platforms=platforms, out_dir=args.out,
                     total_budget=args.total_budget,
                     max_calls_per_event=args.max_calls_per_event,
                     max_fetch=args.max_fetch, pause=args.pause)
    except (ScriptError, OSError, ValueError) as exc:
        print(f'配置或输出错误: {exc}', file=sys.stderr)
        return 2
    print(json.dumps({'out': result['out'], 'total_calls': result['total_calls'],
                      'events': [{key: item[key] for key in (
                          'event', 'observation_count', 'platform_counts',
                          'span_hours', 'call_count')} for item in result['events']]},
                     ensure_ascii=False))
    empty = [item['event'] for item in result['events'] if not item['observation_count']]
    return 1 if empty else 0


if __name__ == '__main__':
    raise SystemExit(main())
