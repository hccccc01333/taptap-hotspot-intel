"""工具路由与降级：在可用供应商之间按优先级尝试，统一记账。

一次调用可能经历多次降级（首选不可用 → 次选失败 → 本地兜底），每次尝试都记录，
最终结果与全部尝试一起返回。预算按能力分别计数，耗尽即停止，不静默超支。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from acquisition.model import Evidence

from .base import CAPABILITIES, ProviderResult, failed
from .evidence_adapter import to_evidence, to_search_candidates
from .registry import Candidate, ProviderRegistry


@dataclass(frozen=True)
class Attempt:
    provider: str
    status: str
    reason: str = ''

    def as_dict(self) -> dict[str, str]:
        return {'provider': self.provider, 'status': self.status,
                'reason': self.reason}


@dataclass(frozen=True)
class ToolCall:
    """一次能力调用的完整记录：最终结果、尝试链、证据与成本。"""

    capability: str
    status: str
    provider: str = ''
    reason: str = ''
    result: ProviderResult | None = None
    attempts: tuple[Attempt, ...] = ()
    evidence: Evidence | None = None
    candidates: tuple[dict[str, Any], ...] = ()
    cost: dict[str, int] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == 'ok'

    def as_dict(self) -> dict[str, Any]:
        return {'capability': self.capability, 'status': self.status,
                'provider': self.provider, 'reason': self.reason,
                'attempts': [item.as_dict() for item in self.attempts],
                'evidence': self.evidence.as_dict() if self.evidence else None,
                'candidates': list(self.candidates),
                'cost': dict(self.cost),
                'result': self.result.as_dict() if self.result else None}


class ToolRouter:
    """按能力路由到可用供应商；失败自动降级；预算按能力计数。"""

    def __init__(self, registry: ProviderRegistry, *,
                 limits: dict[str, int] | None = None) -> None:
        if not isinstance(registry, ProviderRegistry):
            raise TypeError('registry 必须是 ProviderRegistry')
        self.registry = registry
        self.limits = {key: int(value) for key, value in (limits or {}).items()
                       if key in CAPABILITIES}
        self.calls: dict[str, int] = {capability: 0 for capability in CAPABILITIES}
        #: 本次运行的完整调用记录（含失败与预算耗尽），供运行日志与审计使用。
        self.history: list[ToolCall] = []

    # ------------------------------------------------------------------ 入口
    def search(self, query: str, *, limit: int = 5) -> ToolCall:
        return self._call('search', {'query': query, 'limit': limit})

    def fetch(self, url: str) -> ToolCall:
        return self._call('fetch', {'url': url})

    def ocr(self, image: Any) -> ToolCall:
        return self._call('ocr', {'image': image})

    def remaining(self, capability: str) -> int | None:
        """剩余调用次数；未设置上限时返回 ``None``。"""
        limit = self.limits.get(capability)
        if limit is None:
            return None
        return max(0, limit - self.calls.get(capability, 0))

    # ------------------------------------------------------------------ 内部
    def _call(self, capability: str, payload: dict[str, Any]) -> ToolCall:
        call = self._call_once(capability, payload)
        self.history.append(call)
        return call

    def _call_once(self, capability: str, payload: dict[str, Any]) -> ToolCall:
        if capability not in CAPABILITIES:
            raise ValueError(f'未知能力: {capability}')
        remaining = self.remaining(capability)
        if remaining == 0:
            return ToolCall(capability=capability, status='budget_exhausted',
                            reason=f'{capability} 调用预算已用尽')
        candidates = self.registry.candidates(capability)
        if not candidates:
            return ToolCall(capability=capability, status='unavailable',
                            reason=f'没有注册任何 {capability} 供应商')
        attempts: list[Attempt] = []
        for candidate in candidates:
            if not candidate.available:
                attempts.append(Attempt(candidate.name, 'unavailable', candidate.reason))
                continue
            result = self._invoke(candidate, capability, payload)
            self.calls[capability] = self.calls.get(capability, 0) + 1
            attempts.append(Attempt(candidate.name, result.status, result.error))
            if result.ok:
                return self._success(capability, result, tuple(attempts))
            # 失败继续尝试下一个供应商（降级），不重试同一个。
        last = attempts[-1] if attempts else None
        return ToolCall(capability=capability, status='failed',
                        reason=last.reason if last else '全部供应商失败',
                        attempts=tuple(attempts), cost={})

    @staticmethod
    def _invoke(candidate: Candidate, capability: str,
                payload: dict[str, Any]) -> ProviderResult:
        provider = candidate.entry.provider
        try:
            if capability == 'search':
                return provider.search(payload['query'], limit=payload['limit'])
            if capability == 'fetch':
                return provider.fetch(payload['url'])
            return provider.ocr(payload['image'])
        except Exception as exc:  # 供应商异常统一转 failed，不向上抛
            return failed(provider.name, capability, f'{type(exc).__name__}: {exc}')

    def _success(self, capability: str, result: ProviderResult,
                 attempts: tuple[Attempt, ...]) -> ToolCall:
        evidence = to_evidence(result)
        candidates = to_search_candidates(result) if capability == 'search' else ()
        return ToolCall(capability=capability, status='ok', provider=result.provider,
                        attempts=attempts, result=result, evidence=evidence,
                        candidates=candidates, cost=dict(result.cost))


__all__ = ['Attempt', 'ToolCall', 'ToolRouter']
