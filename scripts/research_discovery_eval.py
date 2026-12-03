"""来源发现召回评测（留一法，离线）。

对每个事件：把它自身从历史索引里移除，只凭标题做来源发现，检查能否找到
「自己的 URL」或「同域名的兄弟事件 URL」。这样统计的是发现能力，而不是自证。

指标：
- ``url_hit``：发现结果包含该事件自身的精确 URL（最强，通常需要兄弟事件复用同一 URL）；
- ``host_hit``：发现结果包含同 host 的来源（同站点的其它事件，可接受）；
- ``no_sources``：排除自身后没有可复用来源；
- ``no_game``：标题里没有可识别游戏名。

用法::

    python -X utf8 scripts/research_discovery_eval.py \
        --root docs_local/evaluations --extra data/v4/deliveries \
        --out docs_local/evaluations/research-discovery-20261202
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402
from research.discovery import discover_sources  # noqa: E402
from research.knowledge import (  # noqa: E402
    GameIndex,
    build_game_index,
    collect_default_paths,
    collect_events,
    extract_games,
)
from research.model import ResearchLead  # noqa: E402

TZ = timezone(timedelta(hours=8))
SCHEMA = 'research-discovery-eval-v0.1'


def _host(url: str) -> str:
    return (urlsplit(url).hostname or '').lower()


def filter_index(index: GameIndex, event_id: str, url: str) -> GameIndex:
    """移除目标事件自身（id 与 URL），避免留一法自证。"""
    games = []
    for record in index.games:
        events = tuple(item for item in record.events if item != event_id)
        sources = tuple(item for item in record.sources if item != url)
        if events or sources:
            games.append(replace(record, events=events, sources=sources))
    return GameIndex(created_at=index.created_at, games=tuple(games),
                     source_files=index.source_files)


def render_markdown(report: dict[str, Any]) -> str:
    s = report['summary']
    lines = ['# 来源发现召回评测（留一法，离线）', '',
             f"- 生成时间：{report['generated_at']}",
             f"- 事件数：{report['events']}",
             '- 方法：对每个事件先把它自身从索引移除，再只用标题做来源发现；',
             '- 数据来源：既有事件标题与来源 URL；**未联网检索**。',
             '', '## 汇总', '',
             '| 指标 | 值 |', '| --- | --- |',
             f"| 精确 URL 命中 | {s['url_hit']} / {s['events']} |",
             f"| 同域名命中 | {s['host_hit']} / {s['events']} |",
             f"| 无可用来源 | {s['no_sources']} |",
             f"| 无游戏名 | {s['no_game']} |",
             f"| 平均发现来源数 | {s['mean_sources']} |",
             '', '## 逐事件', '',
             '| 事件 | 标题 | 发现数 | 结果 |', '| --- | --- | --- | --- |']
    for row in report['runs']:
        lines.append(f"| {row['event_id']} | {row['title'][:24]} | {row['sources']} | "
                     f"{row['result']} |")
    lines += ['', '## 口径', '',
              '- 这是**来源复用**的召回，不是互联网搜索能力；',
              '- 同域名命中只说明发现了「同站点的其它事件」，不代表该页面可用；',
              '- 单事件游戏（历史库只有一条）在留一法下必然无来源，属于方法限制。']
    return '\n'.join(lines) + '\n'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='来源发现召回评测（离线）')
    parser.add_argument('--root', required=True)
    parser.add_argument('--extra', default='')
    parser.add_argument('--out', required=True)
    args = parser.parse_args(argv)

    paths = collect_default_paths(args.root)
    if args.extra:
        paths += collect_default_paths(args.extra)
    if not paths:
        print('没有找到事件文件', file=sys.stderr)
        return 2
    events, _ = collect_events(paths)
    index = build_game_index(paths)
    runs: list[dict[str, Any]] = []
    for event in events:
        filtered = filter_index(index, event['event_id'], event['url'])
        lead = ResearchLead(lead_id=f'lead_{event["event_id"]}',
                            title=event['title'] or event['event_id'],
                            source_urls=())
        result = discover_sources(lead, filtered)
        urls = [item.url for item in result.sources]
        url_hit = bool(event['url']) and event['url'] in urls
        host_hit = bool(event['url']) and any(
            _host(url) == _host(event['url']) for url in urls)
        if not extract_games(lead.title, use_seed=True):
            outcome = 'no_game'
        elif not result.sources:
            outcome = 'no_sources'
        elif url_hit:
            outcome = 'url_hit'
        elif host_hit:
            outcome = 'host_hit'
        else:
            outcome = 'other_host'
        runs.append({'event_id': event['event_id'], 'title': lead.title,
                     'url': event['url'], 'sources': len(result.sources),
                     'method': result.method, 'matched_games': list(result.matched_games),
                     'result': outcome, 'discovered': urls[:5]})
    summary = {
        'events': len(runs),
        'url_hit': sum(1 for row in runs if row['result'] == 'url_hit'),
        'host_hit': sum(1 for row in runs if row['result'] in ('url_hit', 'host_hit')),
        'no_sources': sum(1 for row in runs if row['result'] == 'no_sources'),
        'no_game': sum(1 for row in runs if row['result'] == 'no_game'),
        'mean_sources': round(sum(row['sources'] for row in runs) / len(runs), 2)
        if runs else 0.0,
    }
    report = {
        'schema': SCHEMA,
        'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'events': len(runs),
        'summary': summary,
        'runs': runs,
        'note': '留一法来源复用召回：不是互联网搜索能力；同域名命中不代表页面可用',
    }
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out_dir / 'report.json', report)
    atomic_write_text(out_dir / 'README.md', render_markdown(report))
    print(f"事件 {len(runs)}；精确 URL 命中 {summary['url_hit']}，同域名命中 "
          f"{summary['host_hit']}，无来源 {summary['no_sources']}；报告：{out_dir}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
