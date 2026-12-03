"""V4.05 最小 TapTap 业务知识：游戏名索引（只读、可复查）。

它解决一个很小但实际的问题：同一个游戏在多个事件里出现时，系统此前没有任何
「这家游戏我见过」的记忆。本模块从既有取证快照与交付包的**标题**里抽取
《》内的游戏名，建立「游戏 → 事件 / 来源 / 时间」索引。

边界（必须说清）：

- 只从**标题**抽取，不从正文抽取——正文常提到别的游戏，会把索引污染成噪音；
- 索引只记录「这个游戏名在这些事件标题里出现过」，不代表游戏关系、品类、
  热度或业务价值；
- 它是只读产物，不参与事实判定，也不改变研究计划；接入主链前需要先有对照。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

from acquisition.model import now_iso

KNOWLEDGE_SCHEMA = 'research-game-index-v0.1'

#: 书名号内的名称；限制长度避免把整段引文当成书名。
_GAME_RE = re.compile(r'《([^》\n]{1,40})》')
#: 明确不是游戏名的常见书名号用法（平台/奖项/活动/文档）。
_NON_GAME_SUFFIXES = ('奖', '榜', '公告', '规则', '活动', '说明', '协议', '条款', '指南')


def extract_games(text: str, *, use_seed: bool = False) -> tuple[str, ...]:
    """从标题里抽取游戏名（去重保序）。

    默认只认《》书名号（排除「《某活动公告》」这类非游戏书名号）；
    ``use_seed=True`` 时再用种子词典补上不带书名号的写法（人工词典，会过时）。
    """
    names: list[str] = []
    for match in _GAME_RE.finditer(str(text or '')):
        name = match.group(1).strip()
        if not name or name in names:
            continue
        if any(name.endswith(suffix) for suffix in _NON_GAME_SUFFIXES):
            continue
        names.append(name)
    if use_seed:
        from .games import known_games  # noqa: PLC0415 - 可选依赖，避免默认加载

        for name in known_games(text):
            if name not in names:
                names.append(name)
    return tuple(names)


def normalize_game(name: str) -> str:
    """游戏名归一：去空白、大小写无关。"""
    return re.sub(r'\s+', '', str(name or '')).casefold()


def same_series(a: str, b: str, *, min_prefix: int = 4) -> bool:
    """判断两个书名号名称是否同一系列（大小写无关、允许共同前缀）。

    例如「使命召唤：现代战争3」与「使命召唤：现代战争4」同系列；
    「THE FINALS」与「The Finals」大小写不同但同一游戏。
    """
    left, right = normalize_game(a), normalize_game(b)
    if not left or not right:
        return False
    if left == right:
        return True
    prefix = 0
    for x, y in zip(left, right):
        if x != y:
            break
        prefix += 1
    return prefix >= min_prefix


@dataclass(frozen=True)
class GameRecord:
    name: str
    events: tuple[str, ...]
    sources: tuple[str, ...]
    first_seen: str
    last_seen: str

    @property
    def event_count(self) -> int:
        return len(self.events)

    def as_dict(self) -> dict[str, Any]:
        return {'name': self.name, 'events': list(self.events),
                'sources': list(self.sources),
                'first_seen': self.first_seen, 'last_seen': self.last_seen,
                'event_count': self.event_count}


@dataclass(frozen=True)
class GameIndex:
    created_at: str
    games: tuple[GameRecord, ...]
    source_files: int
    skipped: tuple[dict[str, str], ...] = ()
    schema: str = KNOWLEDGE_SCHEMA

    def find(self, name: str) -> GameRecord | None:
        for record in self.games:
            if record.name == name:
                return record
        return None

    def as_dict(self) -> dict[str, Any]:
        return {'schema': self.schema, 'created_at': self.created_at,
                'source_files': self.source_files,
                'games': [item.as_dict() for item in self.games],
                'skipped': list(self.skipped),
                'note': '只从标题抽取游戏名；不代表关系、品类、热度或业务价值'}


def _event_from_file(path: Path) -> dict[str, str] | None:
    """从 evidence.json 或 delivery.json 里取 event_id/title/url/published_at。"""
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    event = payload.get('event')
    if isinstance(event, dict):
        return {'event_id': str(event.get('event_id') or path.parent.name),
                'title': str(event.get('title') or ''),
                'url': str(event.get('url') or ''),
                'published_at': str(event.get('published_at') or '')}
    return None


def collect_events(paths: Iterable[Path]) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """按 event_id 去重收集事件元数据；同一事件取标题最长的一份。"""
    best: dict[str, dict[str, str]] = {}
    skipped: list[dict[str, str]] = []
    for path in paths:
        item = _event_from_file(path)
        if item is None:
            skipped.append({'path': str(path), 'reason': '不是可识别的事件文件'})
            continue
        event_id = item['event_id']
        current = best.get(event_id)
        if current is None or len(item['title']) > len(current['title']):
            best[event_id] = item
    return list(best.values()), skipped


def build_game_index(paths: Sequence[Path] | Iterable[Path]) -> GameIndex:
    """扫描事件文件，构建游戏名索引（只读）。"""
    files = [Path(item) for item in paths]
    events, skipped = collect_events(files)
    buckets: dict[str, dict[str, Any]] = {}
    for event in events:
        games = extract_games(event['title'], use_seed=True)
        for name in games:
            bucket = buckets.setdefault(name, {'events': [], 'sources': [],
                                               'first_seen': '', 'last_seen': ''})
            if event['event_id'] not in bucket['events']:
                bucket['events'].append(event['event_id'])
            if event['url'] and event['url'] not in bucket['sources']:
                bucket['sources'].append(event['url'])
            stamp = event['published_at']
            if stamp:
                if not bucket['first_seen'] or stamp < bucket['first_seen']:
                    bucket['first_seen'] = stamp
                if not bucket['last_seen'] or stamp > bucket['last_seen']:
                    bucket['last_seen'] = stamp
    records = tuple(
        GameRecord(name=name, events=tuple(bucket['events']),
                   sources=tuple(bucket['sources']),
                   first_seen=bucket['first_seen'], last_seen=bucket['last_seen'])
        for name, bucket in sorted(buckets.items()))
    return GameIndex(created_at=now_iso(), games=records, source_files=len(files),
                     skipped=tuple(skipped))


def collect_default_paths(root: str | Path) -> list[Path]:
    """默认扫描：``<root>`` 下所有 evidence.json 与 delivery.json。"""
    base = Path(root)
    paths = sorted(base.rglob('evidence.json')) + sorted(base.rglob('delivery.json'))
    return paths


def load_game_index(path: str | Path) -> GameIndex:
    """从 ``index.json`` 还原索引（供规划器做离线来源发现）。"""
    path = Path(path)
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f'无法读取游戏索引: {exc}') from exc
    if not isinstance(payload, dict):
        raise ValueError('游戏索引必须是 JSON 对象')
    games: list[GameRecord] = []
    for item in payload.get('games') or ():
        if not isinstance(item, dict) or not item.get('name'):
            continue
        games.append(GameRecord(
            name=str(item['name']),
            events=tuple(str(value) for value in (item.get('events') or ())),
            sources=tuple(str(value) for value in (item.get('sources') or ())),
            first_seen=str(item.get('first_seen') or ''),
            last_seen=str(item.get('last_seen') or '')))
    return GameIndex(created_at=str(payload.get('created_at') or ''),
                     games=tuple(games),
                     source_files=int(payload.get('source_files') or 0),
                     skipped=tuple(item for item in (payload.get('skipped') or ())
                                   if isinstance(item, dict)))


__all__ = ['KNOWLEDGE_SCHEMA', 'GameIndex', 'GameRecord', 'build_game_index',
           'collect_default_paths', 'collect_events', 'extract_games',
           'load_game_index', 'normalize_game', 'same_series']
