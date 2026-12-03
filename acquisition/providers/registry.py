"""Provider 注册表与选择：按能力、可用性与成本排序，记录选择理由。

它不执行调用，只回答「这个能力现在该用谁、为什么」。真正的调用与失败降级由
:class:`acquisition.providers.tool_router.ToolRouter` 负责。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

from .base import CAPABILITIES, Provider


@dataclass(frozen=True)
class ProviderEntry:
    provider: Provider
    priority: int = 100
    note: str = ''


@dataclass(frozen=True)
class Candidate:
    entry: ProviderEntry
    available: bool
    reason: str

    @property
    def name(self) -> str:
        return self.entry.provider.name


class ProviderRegistry:
    """按能力管理供应商；同一能力可以有多个供应商，按优先级排序。"""

    def __init__(self, entries: Iterable[ProviderEntry] | None = None) -> None:
        self._entries: list[ProviderEntry] = list(entries or ())

    # ------------------------------------------------------------------ 注册
    def register(self, provider: Provider, *, priority: int = 100,
                 note: str = '') -> None:
        if not hasattr(provider, 'available') or not getattr(provider, 'name', ''):
            raise TypeError('provider 必须实现 name / available')
        for capability in provider.capabilities:
            if capability not in CAPABILITIES:
                raise ValueError(f'未知能力: {capability}')
        self._entries.append(ProviderEntry(provider, priority=priority, note=note))

    # ------------------------------------------------------------------ 查询
    def entries(self, capability: str) -> tuple[ProviderEntry, ...]:
        if capability not in CAPABILITIES:
            raise ValueError(f'未知能力: {capability}')
        matched = [entry for entry in self._entries
                   if capability in entry.provider.capabilities]
        return tuple(sorted(matched, key=lambda entry: (entry.priority,
                                                        entry.provider.name)))

    def candidates(self, capability: str) -> tuple[Candidate, ...]:
        result: list[Candidate] = []
        for entry in self.entries(capability):
            try:
                available, reason = entry.provider.available()
            except Exception as exc:  # 供应商自检异常不能拖垮路由
                available, reason = False, f'{type(exc).__name__}: {exc}'
            result.append(Candidate(entry=entry, available=bool(available),
                                    reason=str(reason or ('ok' if available else '不可用'))))
        return tuple(result)

    def available_providers(self, capability: str) -> tuple[Provider, ...]:
        return tuple(item.entry.provider for item in self.candidates(capability)
                     if item.available)

    def describe(self) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for capability in CAPABILITIES:
            for candidate in self.candidates(capability):
                rows.append({'capability': capability,
                             'provider': candidate.name,
                             'available': candidate.available,
                             'reason': candidate.reason,
                             'priority': candidate.entry.priority,
                             'note': candidate.entry.note})
        return rows


def default_registry(providers: Sequence[Provider] = ()) -> ProviderRegistry:
    """构建默认注册表；调用方自行决定注册哪些供应商（不内置任何网络依赖）。"""
    registry = ProviderRegistry()
    for provider in providers:
        registry.register(provider)
    return registry


__all__ = ['Candidate', 'ProviderEntry', 'ProviderRegistry', 'default_registry']
