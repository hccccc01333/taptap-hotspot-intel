"""游戏名种子词典：补上「标题不带书名号」时的识别盲区。

为什么需要它：25 个真实事件里有 18 个标题没有《》游戏名（「蔚蓝档案新学生爆料」
「少前2这波实力惊呆网友了」），导致知识索引覆盖只有 28%、来源发现召回受限、
侧栏判断退化。书名号抽取解决不了这种写法。

做法：一份**人工整理、可复查**的种子词典，从真实事件标题里确认过的游戏名出发，
按别名做子串匹配（最长优先、命中后从文本移除，避免重复）。它不是自动抽取能力：

- 词典是人工资产，会过时，需要持续补充；
- 只收能确认是游戏名的条目（角色名、梗、IP 书名不收）；
- 匹配是子串匹配，可能误命中（例如短别名出现在别的词里），条目因此限制在 ≥3 字。
"""
from __future__ import annotations

from typing import Iterable

#: 种子词典。``canonical`` 是规范名，``aliases`` 是标题里可能出现的写法。
#: 每一条都来自真实事件标题中确认过的写法；新增条目前请先确认不是角色名或梗。
SEED_GAMES: tuple[dict[str, tuple[str, ...]], ...] = (
    {'canonical': 'THE FINALS', 'aliases': ('THE FINALS', 'The Finals')},
    {'canonical': '使命召唤：现代战争4', 'aliases': ('使命召唤：现代战争4', '现代战争4')},
    {'canonical': '初音未来 连线消除', 'aliases': ('初音未来 连线消除', '初音未来连线消除')},
    {'canonical': '蔚蓝档案', 'aliases': ('蔚蓝档案', '碧蓝档案')},
    {'canonical': '燕云十六声', 'aliases': ('燕云十六声',)},
    {'canonical': '少女前线2', 'aliases': ('少女前线2', '少前2')},
    {'canonical': '鹅鸭杀', 'aliases': ('鹅鸭杀',)},
    {'canonical': '星布谷地', 'aliases': ('星布谷地',)},
    {'canonical': '明日方舟：终末地', 'aliases': ('明日方舟：终末地', '终末地')},
    {'canonical': '饥困荒野', 'aliases': ('饥困荒野',)},
    {'canonical': 'Phigros', 'aliases': ('Phigros',)},
    {'canonical': 'TapAim', 'aliases': ('TapAim',)},
    {'canonical': '影之刃零', 'aliases': ('影之刃零',)},
    {'canonical': '异环', 'aliases': ('异环',)},
)

#: 别名最短长度：更短的别名容易误命中普通词。
_MIN_ALIAS_CHARS = 3


def _alias_index() -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for entry in SEED_GAMES:
        canonical = entry['canonical']
        for alias in entry['aliases']:
            if len(alias) >= _MIN_ALIAS_CHARS:
                pairs.append((alias, canonical))
    # 最长别名优先，避免「终末地」抢先匹配「明日方舟：终末地」。
    pairs.sort(key=lambda item: -len(item[0]))
    return pairs


def known_games(text: str) -> tuple[str, ...]:
    """从文本里按种子词典识别游戏名（去重、规范名优先）。"""
    remaining = str(text or '')
    found: list[str] = []
    for alias, canonical in _alias_index():
        if alias.casefold() not in remaining.casefold():
            continue
        if canonical in found:
            continue
        found.append(canonical)
        # 命中后从文本移除该别名（大小写不敏感替换），避免子串重复计数。
        lowered = remaining.casefold()
        position = lowered.find(alias.casefold())
        while position != -1:
            remaining = remaining[:position] + ' ' * len(alias) + remaining[position + len(alias):]
            lowered = remaining.casefold()
            position = lowered.find(alias.casefold())
    return tuple(found)


def merge_games(*groups: Iterable[str]) -> tuple[str, ...]:
    """合并多组游戏名，去重保序。"""
    merged: list[str] = []
    for group in groups:
        for name in group:
            if name and name not in merged:
                merged.append(name)
    return tuple(merged)


__all__ = ['SEED_GAMES', 'known_games', 'merge_games']
