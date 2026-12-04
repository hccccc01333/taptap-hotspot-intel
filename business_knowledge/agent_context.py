"""把业务知识单元渲染成 Agent 提示词可用的上下文块（V4.05.5 最小接线）。

设计约束：

1. **只读本地种子库**，不联网、不读页面；知识库缺失或损坏时返回空串，绝不阻塞 Agent；
2. 默认按「无阶段过滤 + 最多 4 条 + 700 字」注入，避免把整库塞进提示词；调用方可按
   运营阶段（reservation/testing/first_launch/long_term）收窄；
3. 可用环境变量 ``TAPTAP_KNOWLEDGE_CONTEXT=0`` 一键关闭（排障与 A/B 对照用）；
4. 注入的每一行都带来源与复核日期，模型不能把它当成平台内部数据。
"""
from __future__ import annotations

import os
from pathlib import Path

from .schema import KnowledgeError
from .store import load_units, render_context

DEFAULT_SEED = Path(__file__).resolve().parent / 'seeds' / 'taptap-v4.05.1.jsonl'
KB0710_SEED = Path(__file__).resolve().parent / 'seeds' / 'taptap-v4.05.6-kb07-10.jsonl'
DEFAULT_SEEDS = (DEFAULT_SEED, KB0710_SEED)
ENV_FLAG = 'TAPTAP_KNOWLEDGE_CONTEXT'
_OFF_VALUES = ('0', 'off', 'false', 'no', 'disabled')


def load_default_units():
    """加载全部默认知识包（KB01–KB12），按 knowledge_id 去重；缺失文件跳过。"""
    from .schema import KnowledgeUnit
    merged: dict[str, KnowledgeUnit] = {}
    for path in DEFAULT_SEEDS:
        if not Path(path).is_file():
            continue
        for unit in load_units(path):
            merged.setdefault(unit.knowledge_id, unit)
    return tuple(merged[key] for key in sorted(merged))


def knowledge_enabled(value: str | None = None) -> bool:
    """环境变量开关：默认开启，``0/off/false/no/disabled`` 关闭。"""
    if value is None:
        value = os.environ.get(ENV_FLAG, '')
    return str(value).strip().lower() not in _OFF_VALUES


def prompt_context(*, stage: str | None = None, limit: int = 4,
                   max_chars: int = 700, seed: str | Path | None = None,
                   enabled: bool | None = None) -> str:
    """渲染一段可直接拼进 system prompt 的业务知识块；不可用时返回空串。"""
    if enabled is None:
        enabled = knowledge_enabled()
    if not enabled:
        return ''
    path = Path(seed) if seed is not None else DEFAULT_SEED
    try:
        units = load_units(path)
    except (OSError, KnowledgeError):
        return ''
    try:
        return render_context(units, stage=stage, limit=limit, max_chars=max_chars)
    except ValueError:
        return ''


__all__ = ['DEFAULT_SEED', 'DEFAULT_SEEDS', 'ENV_FLAG', 'KB0710_SEED',
           'knowledge_enabled', 'load_default_units', 'prompt_context']
