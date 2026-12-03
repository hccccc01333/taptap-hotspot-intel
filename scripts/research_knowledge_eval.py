"""TapTap 业务知识索引：从既有事件标题抽取游戏名，输出只读索引。

用法::

    python -X utf8 scripts/research_knowledge_eval.py \
        --root docs_local/evaluations \
        --extra data/v4/deliveries \
        --out docs_local/evaluations/research-knowledge-20261202
"""
from __future__ import annotations

import argparse
import sys
from datetime import timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402
from research.knowledge import (  # noqa: E402
    build_game_index,
    collect_default_paths,
    collect_events,
    extract_games,
)

TZ = timezone(timedelta(hours=8))


def render_markdown(index: dict[str, Any], events: Sequence[dict[str, str]]) -> str:
    games = index['games']
    multi = [item for item in games if item['event_count'] > 1]
    named_events = sum(1 for event in events if extract_games(event['title'], use_seed=True))
    lines = ['# 游戏知识索引（只读，本地）', '',
             f"- 生成时间：{index['created_at']}",
             f"- 扫描文件：{index['source_files']}；去重事件：{len(events)}",
             f"- 有游戏名的事件：{named_events} / {len(events)}",
             f"- 游戏名数：{len(games)}；跨多事件的游戏：{len(multi)}",
             '- **只从标题抽取**；不代表游戏关系、品类、热度或业务价值。',
             '', '## 跨多个事件的游戏', '',
             '| 游戏 | 事件数 | 事件 | 首次 | 最近 |', '| --- | --- | --- | --- | --- |']
    for item in sorted(multi, key=lambda row: (-row['event_count'], row['name'])):
        lines.append(f"| {item['name']} | {item['event_count']} | "
                     f"{', '.join(item['events'])} | {item['first_seen'] or '—'} | "
                     f"{item['last_seen'] or '—'} |")
    lines += ['', '## 全部游戏名', '']
    lines.append('、'.join(item['name'] for item in games) or '（无）')
    lines += ['', '## 口径', '',
              '- 索引只记录「名字在标题里出现过」，不是实体消歧，也没有合并同义名；',
              '- 正文提到的其他游戏不计入（避免噪音）；',
              '- 只读产物，不参与事实判定，也不改变研究计划。']
    return '\n'.join(lines) + '\n'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='游戏知识索引（只读）')
    parser.add_argument('--root', required=True, help='取证快照根目录')
    parser.add_argument('--extra', default='', help='额外目录（如交付包）')
    parser.add_argument('--out', required=True)
    args = parser.parse_args(argv)

    paths = collect_default_paths(args.root)
    if args.extra:
        paths += collect_default_paths(args.extra)
    if not paths:
        print('没有找到 evidence.json / delivery.json', file=sys.stderr)
        return 2
    index = build_game_index(paths)
    events, _ = collect_events(paths)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    payload = index.as_dict()
    payload['events_total'] = len(events)
    payload['events_with_games'] = sum(1 for event in events if extract_games(event['title'], use_seed=True))
    atomic_write_json(out_dir / 'index.json', payload)
    atomic_write_text(out_dir / 'README.md', render_markdown(payload, events))
    print(f"事件 {len(events)}，游戏名 {len(payload['games'])}，"
          f"有游戏名的事件 {payload['events_with_games']}/{len(events)}；"
          f"索引：{out_dir / 'index.json'}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
