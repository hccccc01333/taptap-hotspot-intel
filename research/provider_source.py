"""Provider 驱动的研究来源（L2 简化版）：用 HTTP 正文源替代浏览器。

它把 :class:`acquisition.providers.tool_router.ToolRouter` 的 ``fetch`` 包装成
:class:`acquisition.model.PageDriver`，于是研究循环可以「零改动」地跑 HTTP 来源：

- 证据仍是 ``verified=False``，绑定内容哈希版本（不是浏览器页面快照）；
- 抓取失败（不可用/超时/空正文）抛出 ``ProviderSourceError``，由 harness 记为
  ``open_failed``，不伪造页面；
- 预算、降级、尝试链由 ToolRouter 负责，本层不重复实现。

它与浏览器来源并列，不是替代：动态页面仍需 Playwright；HTTP 来源适合静态文章/公告。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from acquisition.model import (
    ZERO_COST,
    Observation,
    PageView,
    Region,
    ResearchGoal,
)

from acquisition.providers.tool_router import ToolCall, ToolRouter


class ProviderSourceError(RuntimeError):
    """HTTP 来源不可用或抓取失败；调用方应记为 open_failed。"""


@dataclass
class ProviderDriver:
    """把一次 provider fetch 当作单页 DOM 页面回放。

    :param url: 要抓取的公开页面
    :param router: 共享的 :class:`ToolRouter`（预算与降级在它那里）
    """

    url: str
    router: ToolRouter
    backend: str = 'http'
    timeout: float | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.router, ToolRouter):
            raise TypeError('router 必须是 ToolRouter')
        if not str(self.url or '').startswith('https://'):
            raise ValueError('url 必须是公开 https 页面')
        self._call: ToolCall | None = None
        self._view: PageView | None = None

    # ------------------------------------------------------------------ 入口
    @property
    def call(self) -> ToolCall | None:
        return self._call

    def open(self, goal: ResearchGoal) -> PageView:
        if not isinstance(goal, ResearchGoal):
            raise TypeError('goal 必须是 ResearchGoal')
        call = self.router.fetch(self.url)
        self._call = call
        if not call.ok:
            raise ProviderSourceError(call.reason or 'provider fetch 失败')
        evidence = call.evidence
        if evidence is None or not evidence.text.strip():
            raise ProviderSourceError('provider 返回空正文')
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
                           note='provider 来源：HTTP 正文，未重新渲染页面')

    def locate(self, view: PageView, goal: ResearchGoal) -> Observation:
        return Observation(action='locate', page_version=view.page_version,
                           candidates=tuple(region.region_id for region in view.regions),
                           cost=ZERO_COST, note='provider 来源只有一个正文区域')

    def extract(self, view: PageView, region: Region, method: str) -> Observation:
        # 策略层通常选 dom；HTTP 来源把同一正文按请求的通道返回。
        if method not in ('dom', 'http'):
            return Observation(action='extract', page_version=view.page_version,
                               region_id=region.region_id, role=region.role,
                               extraction=method, text='', cost=ZERO_COST,
                               note=f'provider 来源只有 HTTP 正文，不支持 {method}')
        return Observation(action='extract', page_version=view.page_version,
                           region_id=region.region_id, role=region.role,
                           extraction=method, text=region.text, cost=ZERO_COST,
                           bbox=region.bbox,
                           capture_id=(self._call.evidence.capture_id
                                       if self._call and self._call.evidence else None),
                           note='provider 来源：HTTP 正文，未经独立核验')

    def interact(self, view: PageView, region: Region) -> Observation:
        return Observation(action='interact', page_version=view.page_version,
                           region_id=region.region_id, role=region.role,
                           cost=ZERO_COST, view=view,
                           note='provider 来源是静态正文，交互不改变内容')

    def close(self) -> None:
        self._view = None


def provider_driver_factory(router: ToolRouter):
    """构造 ``driver_factory(source)``，供 ResearchRunner 使用。"""

    def factory(source: Any) -> ProviderDriver:
        return ProviderDriver(url=source.url, router=router)

    return factory


__all__ = ['ProviderDriver', 'ProviderSourceError', 'provider_driver_factory']
