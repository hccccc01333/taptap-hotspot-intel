"""P0-3 多来源事件研究命令行：合并既有证据，可选用 DeepSeek Fetch 补充来源。

示例::

    # 只合并既有事件包证据（离线，不产生网络调用）
    python -X utf8 scripts/v4_multisource_research.py \
        --evidence data/.../evidence.json data/.../evidence.json \
        --out docs_local/evaluations/v4.08-multisource-20261204

    # 额外抓取 2~4 个页面作为来源（每个 URL 一次 Fetch，不重试，总调用 ≤4）
    python -X utf8 scripts/v4_multisource_research.py \
        --evidence data/.../evidence.json \
        --fetch https://example.com/a https://example.com/b \
        --event-id evt_demo --out data/v4/multisource/evt_demo

输出固定为 ``merge.json`` + ``report.md``；抓取失败原样写入 ``merge.json.run``，
不重试、不用空正文冒充来源。脚本不改研究循环，也不调用模型做判断。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from acquisition.providers.deepseek import DeepSeekProvider  # noqa: E402
from research.multisource import (  # noqa: E402
    MIN_SENTENCE_CHARS,
    MultisourceError,
    merge_sources,
    write_merge,
)

MIN_FETCH_URLS = 2
MAX_FETCH_URLS = 4


def _load_evidence(paths: Sequence[str]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for raw in paths:
        path = Path(raw)
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except OSError as exc:
            raise SystemExit(f'读取证据失败: {path}: {exc}') from exc
        except ValueError as exc:
            raise SystemExit(f'证据不是合法 JSON: {path}: {exc}') from exc
        if not isinstance(payload, dict):
            raise SystemExit(f'证据文件必须是 JSON 对象: {path}')
        records.append(payload)
    return records


def _fetch_sources(urls: Sequence[str], *,
                   event_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """逐 URL 调用一次 Fetch；失败原样记录，不重试、不伪造来源。"""
    provider = DeepSeekProvider()
    available, reason = provider.available()
    if not available:
        raise SystemExit(f'--fetch 需要 DeepSeek 凭证：{reason}')

    memory = {'event_id': event_id} if event_id else None
    sources: list[dict[str, Any]] = []
    attempts: list[dict[str, Any]] = []
    for url in urls:
        result = provider.fetch(url)
        chars = len(result.text) if result.status == 'ok' else 0
        attempts.append({'url': url, 'status': result.status, 'chars': chars,
                         'error': result.error or ''})
        print(f'[fetch] {result.status} {url} {chars} chars'
              + (f' error={result.error}' if result.error else ''))
        if result.status == 'ok' and result.text.strip():
            sources.append({'url': url, 'title': result.title or '',
                            'body': result.text, 'published_at': '',
                            'memory': memory})
    return sources, attempts


def _run_metadata(evidence_paths: Sequence[str], fetch_urls: Sequence[str],
                  attempts: Sequence[dict[str, Any]]) -> dict[str, Any]:
    return {
        'evidence_files': [Path(path).as_posix() for path in evidence_paths],
        'fetch_urls': list(fetch_urls),
        'fetch_attempts': list(attempts),
        'network_calls': len(attempts),
        'note': 'Fetch 每个 URL 只调用一次，不重试；失败与空正文不生成来源。',
    }


def main(argv: Sequence[str] | None = None) -> int:
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')

    parser = argparse.ArgumentParser(
        description='确定性多来源事件合并：句面印证 + 数字/日期冲突候选')
    parser.add_argument('--evidence', nargs='+', default=[], metavar='JSON',
                        help='事件包 evidence.json 或扁平来源 JSON；可多个')
    parser.add_argument('--fetch', nargs='+', default=[], metavar='URL',
                        help='用 DeepSeekProvider 抓取 2~4 个页面作为来源；每个 URL 一次调用')
    parser.add_argument('--out', required=True, metavar='DIR',
                        help='输出目录（写入 merge.json 与 report.md）')
    parser.add_argument('--event-id', default='',
                        help='可选：写入 --fetch 来源 memory 的事件 id')
    parser.add_argument('--min-sentence-chars', type=int,
                        default=MIN_SENTENCE_CHARS, metavar='N',
                        help=f'分句最短字符数（默认 {MIN_SENTENCE_CHARS}）')
    args = parser.parse_args(argv)

    if not args.evidence and not args.fetch:
        parser.error('至少提供 --evidence 或 --fetch')
    if args.fetch and not MIN_FETCH_URLS <= len(args.fetch) <= MAX_FETCH_URLS:
        parser.error(f'--fetch 需要 {MIN_FETCH_URLS}~{MAX_FETCH_URLS} 个 URL，'
                     f'得到 {len(args.fetch)} 个')
    if args.min_sentence_chars < 1:
        parser.error('--min-sentence-chars 必须为正整数')

    records = _load_evidence(args.evidence)
    attempts: list[dict[str, Any]] = []
    if args.fetch:
        fetched, attempts = _fetch_sources(args.fetch, event_id=args.event_id)
        records.extend(fetched)

    if len(records) < 2:
        raise SystemExit(f'可用来源不足 2 个（得到 {len(records)} 个）；'
                         '请补充 --evidence 或让 --fetch 至少成功 2 个')

    try:
        merge = merge_sources(records, min_sentence_chars=args.min_sentence_chars)
    except MultisourceError as exc:
        raise SystemExit(f'合并失败：{exc}') from exc
    merge['run'] = _run_metadata(args.evidence, args.fetch, attempts)

    try:
        merge_path, report_path = write_merge(merge, args.out)
    except OSError as exc:
        raise SystemExit(f'写出失败: {args.out}: {exc}') from exc

    coverage = merge['coverage']
    print(f"来源: {coverage['source_count']}（host {coverage['host_count']}）"
          f" | 句子组: {coverage['sentence_count']}"
          f" | corroborated: {coverage['corroborated_count']}"
          f" | single-source: {coverage['single_source_count']}"
          f" | 冲突候选: {coverage['conflict_candidate_count']}")
    print(f'merge: {merge_path.as_posix()}')
    print(f'report: {report_path.as_posix()}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
