"""Provider 驱动的研究来源（L2 简化版）：用 HTTP 正文源替代浏览器。

它把 :class:`acquisition.providers.tool_router.ToolRouter` 的 ``fetch`` 包装成
:class:`acquisition.model.PageDriver`，于是研究循环可以「零改动」地跑 HTTP 来源：

- 证据仍是 ``verified=False``，绑定内容哈希版本（不是浏览器页面快照）；
- 抓取失败（不可用/超时/空正文）抛出 ``ProviderSourceError``，由 harness 记为
  ``open_failed``，不伪造页面；
- **取证路径接 :mod:`acquisition.fallback`**：超时 / 5xx / 网络抖动按
  ``FallbackPolicy`` 在单阶段上限内重试，401 / 403 / 404 / 429 等不可重试失败
  只调用一次就降级；调用次数（含重试）受 fallback 预算守卫约束；
- 每次 provider 调用仍由 ``ToolRouter.history`` 记录（provider-calls 语义不变：
  一次尝试一条记录），最终没取得证据时仍抛 ``ProviderSourceError``；
- 只有调用方显式给出 ``fallback_text``（已获正文/人工摘录）时才把 ``summary``
  本地截取阶段接入降级链；其结果是 ``degraded``——**不是成功**：证据 note 与
  receipt note 都写明「降级取证」，`fallback_summary()` 单独留痕，CLI 写进
  ``provider-calls.json``。

它与浏览器来源并列，不是替代：动态页面仍需 Playwright；HTTP 来源适合静态文章/公告。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from acquisition.fallback import (
    FallbackPolicy,
    FallbackRequest,
    FallbackResult,
    FallbackRunner,
)
from acquisition.model import (
    ZERO_COST,
    Observation,
    PageView,
    Region,
    ResearchGoal,
    stable_id,
)
from acquisition.providers.tool_router import ToolCall, ToolRouter


class ProviderSourceError(RuntimeError):
    """HTTP 来源不可用或抓取失败；调用方应记为 open_failed。"""


#: 单来源降级链的缺省边界：fetch 最多 2 次（首次 + 1 次重试）；第 3 次预算留给
#: 本地 ``summary`` 阶段——它不发起 provider 调用，但 FallbackRunner 要求预算未耗尽
#: 才不会在阶段切换处停下。
DEFAULT_MAX_ATTEMPTS_PER_STAGE = 2
DEFAULT_MAX_CALLS = 3
#: 缺省的墙钟上限；应大于 provider 客户端自身的 fetch 超时，避免把正常慢请求判成超时。
DEFAULT_REQUEST_TIMEOUT_S = 120.0
DEFAULT_MAX_ELAPSED_S = 240.0
#: 降级标记：写进 observation note（→ receipt.note / Evidence.note）。
DEGRADED_MARK = '降级取证'


def _short(text: str, limit: int = 140) -> str:
    value = ' '.join(str(text or '').split())
    return value if len(value) <= limit else value[:limit] + '…'


@dataclass
class ProviderDriver:
    """把一次 provider fetch 当作单页 DOM 页面回放。

    :param url: 要抓取的公开页面
    :param router: 共享的 :class:`ToolRouter`（provider-calls 在它那里）
    :param backend: 收据后端名，缺省 ``http``
    :param timeout: 可选的墙钟上限（秒），缺省用 :data:`DEFAULT_REQUEST_TIMEOUT_S`；
        超过即按 timeout 处理，迟到的成功结果不采信
    :param policy: 可选的 :class:`FallbackPolicy`；给出时优先于 ``timeout`` 推导
    :param fallback_text: 已获正文/人工摘录，**只**用于 ``summary`` 本地截取降级；
        为空时不接入 summary 阶段——本层不会用来源标题、note 等非正文内容伪造摘要
    """

    url: str
    router: ToolRouter
    backend: str = 'http'
    timeout: float | None = None
    policy: FallbackPolicy | None = None
    fallback_text: str = ''

    def __post_init__(self) -> None:
        if not isinstance(self.router, ToolRouter):
            raise TypeError('router 必须是 ToolRouter')
        if not str(self.url or '').startswith('https://'):
            raise ValueError('url 必须是公开 https 页面')
        if self.policy is not None and not isinstance(self.policy, FallbackPolicy):
            raise TypeError('policy 必须是 FallbackPolicy 或 None')
        if not isinstance(self.fallback_text, str):
            raise TypeError('fallback_text 必须是字符串')
        if self.timeout is not None and not float(self.timeout) > 0:
            raise ValueError('timeout 必须为正数')
        self._policy = self.policy or self._default_policy()
        # summary 是本地动作，只有显式给了摘录才有意义；否则链上只有 fetch。
        self._stages: tuple[str, ...] = (
            ('fetch', 'summary') if self.fallback_text.strip() else ('fetch',))
        self._request_id = stable_id('fallback_', {'url': self.url,
                                                   'backend': self.backend})
        self._call: ToolCall | None = None
        self._view: PageView | None = None
        self._fallback: FallbackResult | None = None
        self._capture_id = ''
        self._evidence_note = ''

    def _default_policy(self) -> FallbackPolicy:
        timeout = (DEFAULT_REQUEST_TIMEOUT_S if self.timeout is None
                   else float(self.timeout))
        return FallbackPolicy(max_attempts_per_stage=DEFAULT_MAX_ATTEMPTS_PER_STAGE,
                              max_calls=DEFAULT_MAX_CALLS,
                              request_timeout_s=timeout,
                              max_elapsed_s=max(DEFAULT_MAX_ELAPSED_S,
                                                timeout * 2))

    # ------------------------------------------------------------------ 查询
    @property
    def call(self) -> ToolCall | None:
        """本次 open 中最近一次 fetch 的 ToolCall（含失败，供审计）。"""
        return self._call

    @property
    def fallback(self) -> FallbackResult | None:
        """本次 open 的降级链结果；尚未 open 时为 ``None``。"""
        return self._fallback

    @property
    def degraded(self) -> bool:
        """主路径失败、靠后续动作取得证据；``degraded`` 明确不是成功。"""
        return self._fallback is not None and self._fallback.degraded

    @property
    def gaps(self) -> tuple[str, ...]:
        return self._fallback.gaps if self._fallback is not None else ()

    @property
    def notes(self) -> tuple[str, ...]:
        return self._fallback.notes if self._fallback is not None else ()

    # ------------------------------------------------------------------ 入口
    def open(self, goal: ResearchGoal) -> PageView:
        if not isinstance(goal, ResearchGoal):
            raise TypeError('goal 必须是 ResearchGoal')
        request = FallbackRequest(request_id=self._request_id, stages=self._stages,
                                  url=self.url, fallback_text=self.fallback_text)
        recorded = len(self.router.history)
        result = FallbackRunner(self.router, policy=self._policy).run(request)
        self._fallback = result
        # ToolRouter 已记录每次尝试（含重试）；这里只取本次 open 的 fetch 记录做审计。
        last_fetch = next((call for call in reversed(self.router.history[recorded:])
                           if getattr(call, 'capability', '') == 'fetch'), None)
        if last_fetch is not None:
            self._call = last_fetch
        if result.status not in ('ok', 'degraded'):
            raise ProviderSourceError(self._failure_message(result))
        evidence = result.evidence[-1] if result.evidence else None
        if evidence is None or not evidence.text.strip():
            raise ProviderSourceError('provider 返回空正文')
        self._capture_id = evidence.capture_id
        self._evidence_note = str(evidence.note or '')
        text = evidence.text
        height = max(1200, min(60000, len(text) * 4))
        region = Region(region_id='provider_body', role='article_body',
                        bbox=(0, 0, 1440, height), text=text, scroll_y=0)
        view = PageView(page_version=evidence.page_version, url=self.url,
                        title=self.url, viewport=(1440, 1000),
                        scroll_height=height, regions=(region,), dom_text=text)
        self._view = view
        return view

    def inspect(self, view: PageView) -> Observation:
        return Observation(action='inspect', page_version=view.page_version,
                           cost=ZERO_COST,
                           note='provider 来源：HTTP 正文，未重新渲染页面'
                                + self._degradation_note())

    def locate(self, view: PageView, goal: ResearchGoal) -> Observation:
        return Observation(action='locate', page_version=view.page_version,
                           candidates=tuple(region.region_id for region in view.regions),
                           cost=ZERO_COST,
                           note='provider 来源只有一个正文区域'
                                + self._degradation_note())

    def extract(self, view: PageView, region: Region, method: str) -> Observation:
        # 策略层通常选 dom；HTTP 来源把同一正文按请求的通道返回。
        if method not in ('dom', 'http'):
            return Observation(action='extract', page_version=view.page_version,
                               region_id=region.region_id, role=region.role,
                               extraction=method, text='', cost=ZERO_COST,
                               note=f'provider 来源只有 HTTP 正文，不支持 {method}'
                                    + self._degradation_note())
        return Observation(action='extract', page_version=view.page_version,
                           region_id=region.region_id, role=region.role,
                           extraction=method, text=region.text, cost=ZERO_COST,
                           bbox=region.bbox,
                           capture_id=self._capture_id or None,
                           note='provider 来源：HTTP 正文，未经独立核验'
                                + self._degradation_note())

    def interact(self, view: PageView, region: Region) -> Observation:
        return Observation(action='interact', page_version=view.page_version,
                           region_id=region.region_id, role=region.role,
                           cost=ZERO_COST, view=view,
                           note='provider 来源是静态正文，交互不改变内容'
                                + self._degradation_note())

    def close(self) -> None:
        self._view = None

    # ------------------------------------------------------------------ 审计
    def fallback_summary(self) -> dict[str, Any]:
        """本次 open 的降级审计摘要；尚未 open 时返回空字典。

        ``degraded=True`` 时调用方必须按「降级不是成功」处理：它只说明拿到了
        可引用证据，不说明主路径成功，也不改变证据的 ``verified=False``。
        """
        result = self._fallback
        if result is None:
            return {}
        return {'url': self.url, 'backend': self.backend,
                'status': result.status, 'ok': result.ok,
                'degraded': result.degraded,
                'attempts': result.attempt_count,
                'gaps': list(result.gaps), 'notes': list(result.notes),
                'last_error': result.state.last_error,
                'records': [item.as_dict() for item in result.attempts],
                'evidence_ids': [item.capture_id for item in result.evidence],
                'used_capture_id': self._capture_id}

    # ------------------------------------------------------------------ 内部
    def _failure_message(self, result: FallbackResult) -> str:
        reason = result.state.last_error or 'provider fetch 失败'
        if result.status == 'budget_exhausted':
            return f'降级预算耗尽，未取得证据：{reason}'
        gaps = '/'.join(result.gaps) or result.status
        return f'{reason}（降级链未取得证据：{gaps}）'

    def _degradation_note(self) -> str:
        """把降级事实写进 observation note，随 receipt 与 Evidence 落盘。"""
        if not self.degraded:
            return ''
        gaps = '/'.join(self.gaps) or 'degraded'
        detail = self.notes[-1] if self.notes else self._evidence_note
        if detail:
            return (f'；{DEGRADED_MARK}（{gaps}）：{_short(detail)}；'
                    '降级结果不是成功，证据仍为 verified=False')
        return f'；{DEGRADED_MARK}（{gaps}）；降级结果不是成功，证据仍为 verified=False'


def provider_driver_factory(router: ToolRouter, *,
                            policy: FallbackPolicy | None = None,
                            fallback_text: str = ''):
    """构造 ``driver_factory(source)``，供 ResearchRunner 使用。

    ``policy`` / ``fallback_text`` 透传给每个 :class:`ProviderDriver`。工厂保留
    创建过的驱动，``fallback_records()`` 返回每源的降级审计摘要，供 CLI 写进
    ``provider-calls.json``——降级结果必须留痕，不能只活在内存里。
    """

    drivers: list[ProviderDriver] = []

    def factory(source: Any) -> ProviderDriver:
        driver = ProviderDriver(url=source.url, router=router, policy=policy,
                                fallback_text=fallback_text)
        drivers.append(driver)
        return driver

    def fallback_records() -> list[dict[str, Any]]:
        return [record for driver in drivers
                if (record := driver.fallback_summary())]

    factory.drivers = drivers  # type: ignore[attr-defined]
    factory.fallback_records = fallback_records  # type: ignore[attr-defined]
    return factory


__all__ = ['DEGRADED_MARK', 'ProviderDriver', 'ProviderSourceError',
           'provider_driver_factory']
