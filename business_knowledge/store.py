"""业务知识库的 JSONL 读写、检索与上下文渲染。

- 存储格式是一行一个 ``KnowledgeUnit``（UTF-8 JSONL），便于 diff、评审与增量追加；
- ``load_units`` 逐行解析并整库校验（id 唯一、契约合法），坏行直接报错而不是跳过；
- ``render_context`` 只渲染与当前阶段相关的前 N 条，长度有上限，避免把知识库整库塞进提示词；
- 本层不联网、不读页面，只处理已经人工复核过的结构化知识。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Sequence

from context.file_io import atomic_write_text

from .schema import (KnowledgeError, KnowledgeUnit, STAGES, validate_units)


def parse_units(text: str, *, source: str = '<memory>') -> tuple[KnowledgeUnit, ...]:
    """解析 JSONL 文本（空行忽略），并做整库校验。"""
    units: list[KnowledgeUnit] = []
    for number, line in enumerate(str(text).splitlines(), start=1):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except ValueError as exc:
            raise KnowledgeError(f'{source} 第 {number} 行不是 JSON：{exc}') from exc
        try:
            units.append(KnowledgeUnit.from_dict(payload))
        except KnowledgeError as exc:
            raise KnowledgeError(f'{source} 第 {number} 行不合法：{exc}') from exc
    validate_units(units)
    return tuple(units)


def load_units(path: str | Path) -> tuple[KnowledgeUnit, ...]:
    path = Path(path)
    if not path.is_file():
        raise KnowledgeError(f'知识库文件不存在：{path}')
    return parse_units(path.read_text(encoding='utf-8'), source=str(path))


def save_units(path: str | Path, units: Sequence[KnowledgeUnit]) -> Path:
    """原子写入 JSONL；写入前再校验一次整库。"""
    validate_units(units)
    lines = [json.dumps(unit.as_dict(), ensure_ascii=False, sort_keys=True)
             for unit in units]
    path = Path(path)
    atomic_write_text(path, '\n'.join(lines) + ('\n' if lines else ''))
    return path


def select_units(units: Iterable[KnowledgeUnit], *, stage: str | None = None,
                 kb: str | None = None,
                 domain: str | None = None) -> tuple[KnowledgeUnit, ...]:
    """按阶段 / 知识包 / 领域过滤，保持原顺序。"""
    if stage is not None and stage not in STAGES:
        raise KnowledgeError(f'未知运营阶段：{stage!r}')
    selected: list[KnowledgeUnit] = []
    for unit in units:
        if stage is not None and stage not in unit.applicable_stage:
            continue
        if kb is not None and unit.kb != kb:
            continue
        if domain is not None and unit.domain != domain:
            continue
        selected.append(unit)
    return tuple(selected)


def render_context(units: Iterable[KnowledgeUnit], *, stage: str | None = None,
                   limit: int = 8, max_chars: int = 1600) -> str:
    """渲染成紧凑的上下文块（给模型读，不是给人读的长文）。

    每行包含 id / 阶段 / 机制 / 约束 / 来源，长度受 ``max_chars`` 限制；
    超出时继续追加会让总长超过上限的条目一律不追加（不会截断半条知识）。
    """
    if limit <= 0:
        raise ValueError('limit 必须为正整数')
    if max_chars <= 0:
        raise ValueError('max_chars 必须为正整数')
    chosen = select_units(units, stage=stage)[:limit]
    if not chosen:
        return ''
    header = 'TapTap 业务知识（人工复核过的官方来源摘要；不是平台内部数据）：'
    lines: list[str] = [header]
    for unit in chosen:
        constraints = '；'.join(unit.constraints) if unit.constraints else '无'
        line = (f'- [{unit.knowledge_id}][{unit.kb}][{"/".join(unit.applicable_stage)}] '
                f'{unit.topic}：{unit.mechanism} 约束：{constraints} '
                f'（来源：{unit.source_ref or unit.source_url}，复核 {unit.review_date}）')
        candidate = '\n'.join(lines + [line])
        if len(candidate) > max_chars:
            break
        lines.append(line)
    if len(lines) == 1:
        return ''
    return '\n'.join(lines)


def describe(units: Iterable[KnowledgeUnit]) -> dict[str, Any]:
    """给 CLI / 报告用的统计摘要。"""
    counts = validate_units(units)
    return {'schema': 'taptap-business-knowledge-summary-v0.1', **counts}


__all__ = ['describe', 'load_units', 'parse_units', 'render_context', 'save_units',
           'select_units']
