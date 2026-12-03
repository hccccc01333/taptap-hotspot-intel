"""可编程 Fake Provider：测试路由、降级与证据适配，不触碰网络。

它同时是「供应商未接入」时的默认替身：``available()`` 如实报告状态，
调用结果由测试脚本预设，绝不假装访问过互联网。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .base import CAPABILITIES, ProviderResult, unavailable


@dataclass
class FakeProvider:
    name: str = 'fake'
    capabilities: tuple[str, ...] = CAPABILITIES
    enabled: bool = True
    reason: str = 'ok'
    search_results: tuple[dict[str, Any], ...] = ()
    fetch_text: str = ''
    fetch_title: str = ''
    ocr_text: str = ''
    fail_with: str = ''
    cost: dict[str, int] = field(default_factory=dict)
    calls: list[str] = field(default_factory=list)

    def available(self) -> tuple[bool, str]:
        return self.enabled, (self.reason if not self.enabled else 'ok')

    def _result(self, capability: str, *, url: str = '', title: str = '',
                text: str = '') -> ProviderResult:
        self.calls.append(capability)
        if not self.enabled:
            return unavailable(self.name, capability, self.reason)
        if self.fail_with:
            return ProviderResult(provider=self.name, capability=capability,
                                  status='failed', error=self.fail_with)
        return ProviderResult(provider=self.name, capability=capability,
                              status='ok', url=url, title=title, text=text,
                              items=(self.search_results if capability == 'search' else ()),
                              cost=dict(self.cost))

    def search(self, query: str, *, limit: int = 5) -> ProviderResult:
        items = self.search_results[:limit]
        return ProviderResult(provider=self.name, capability='search', status='ok',
                              items=items, cost=dict(self.cost))

    def fetch(self, url: str) -> ProviderResult:
        return self._result('fetch', url=url, title=self.fetch_title or url,
                            text=self.fetch_text)

    def ocr(self, image: Any) -> ProviderResult:
        return self._result('ocr', text=self.ocr_text)


__all__ = ['FakeProvider']
