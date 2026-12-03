"""Provider 抽象：搜索、网页抓取、OCR 等通用能力的统一契约。

设计约束（与 2026-12-02 架构修订一致）：

1. **供应商不写死**。业务层只依赖 :class:`Provider` 协议与 :class:`ProviderResult`，
   具体供应商（DeepSeek、本地 HTTP、Playwright…）各自实现，故障时降级。
2. **结果统一进证据契约**。`ProviderResult.text` 经
   :func:`acquisition.providers.evidence_adapter.to_evidence` 转成
   :class:`acquisition.model.Evidence`，永远是 ``verified=False``。
3. **不宣称能力**。``Provider.available()`` 必须如实返回不可用原因；未配置凭证或
   未联网验证的供应商只能是 ``unavailable``，不能靠「看起来能用」参与路由。

能力名冻结：``search`` / ``fetch`` / ``ocr``。新增能力必须同时更新路由与收据。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, Sequence

CAPABILITIES = ('search', 'fetch', 'ocr')
RESULT_STATUSES = ('ok', 'failed', 'unavailable', 'blocked')


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


@dataclass(frozen=True)
class ProviderResult:
    """一次 provider 调用的统一结果。

    ``text`` 是原始正文（可能为空）；``items`` 只用于 ``search``，每项至少含
    ``title`` 与 ``url``。``cost`` 记录调用次数、字符数与耗时，供预算与成本对照。
    """

    provider: str
    capability: str
    status: str
    url: str = ''
    title: str = ''
    text: str = ''
    items: tuple[dict[str, Any], ...] = ()
    error: str = ''
    cost: dict[str, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        _require(self.capability in CAPABILITIES, f'未知能力: {self.capability}')
        _require(self.status in RESULT_STATUSES, f'未知状态: {self.status}')
        _require(bool(self.provider), 'provider 不能为空')
        _require(isinstance(self.items, tuple), 'items 须为元组')
        _require(isinstance(self.cost, dict), 'cost 须为字典')

    @property
    def ok(self) -> bool:
        return self.status == 'ok'

    def as_dict(self) -> dict[str, Any]:
        return {'provider': self.provider, 'capability': self.capability,
                'status': self.status, 'url': self.url, 'title': self.title,
                'text_chars': len(self.text), 'items': list(self.items),
                'error': self.error, 'cost': dict(self.cost)}


class Provider(Protocol):
    """供应商协议。实现方只需声明能力与如实回答可用性。"""

    name: str
    capabilities: tuple[str, ...]

    def available(self) -> tuple[bool, str]:
        """返回 ``(是否可用, 原因)``；不可用时必须说明原因。"""
        ...

    def search(self, query: str, *, limit: int = 5) -> ProviderResult:
        ...

    def fetch(self, url: str) -> ProviderResult:
        ...

    def ocr(self, image: Any) -> ProviderResult:
        ...


def unavailable(name: str, capability: str, reason: str) -> ProviderResult:
    """构造统一的「不可用」结果，避免各供应商自己编错误格式。"""
    return ProviderResult(provider=name, capability=capability,
                          status='unavailable', error=reason)


def failed(name: str, capability: str, error: str) -> ProviderResult:
    return ProviderResult(provider=name, capability=capability,
                          status='failed', error=error)


def merge_cost(*costs: dict[str, int]) -> dict[str, int]:
    """合并多段成本（调用次数/字符数/耗时）。"""
    total: dict[str, int] = {}
    for cost in costs:
        for key, value in (cost or {}).items():
            if isinstance(value, int):
                total[key] = total.get(key, 0) + value
    return total


__all__ = ['CAPABILITIES', 'RESULT_STATUSES', 'Provider', 'ProviderResult',
           'failed', 'merge_cost', 'unavailable']
