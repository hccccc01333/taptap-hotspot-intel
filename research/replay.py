"""用真实取证产物回放页面：让研究循环在真实正文上离线运行。

为什么需要这一层：本机网络被代理 fake-IP 接管，真实站点打不开；但仓库里已经有
**真实 TapTap 页面**的取证产物（`docs_local/evaluations/**/evidence.json`）。
回放驱动把那份正文当成页面，重新跑研究循环，用来检查：

- 研究问题模板在真实内容上的覆盖情况；
- 逐字引文抽取与确定性核验在真实文本上的表现；
- 事件包与交付链路在真实正文上的完整度。

它**不重新访问站点**，也不能证明真实采集能力；`page_version` 沿用原始取证记录，
所以证据仍绑定当时的页面快照。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from acquisition.model import (
    ZERO_COST,
    Evidence,
    Observation,
    PageView,
    Region,
    ResearchGoal,
    derive_page_version,
    now_iso,
)

REPLAY_SCHEMA = 'research-replay-event-v0.1'


class ReplayError(ValueError):
    """回放输入不满足最小契约（缺正文、缺事件 id、page_version 非法）。"""


@dataclass(frozen=True)
class ReplayEvent:
    """一份真实取证产物中最小的可回放字段。"""

    event_id: str
    title: str
    url: str
    body: str
    page_version: str
    fetched_at: str = ''
    published_at: str = ''
    source: str = ''
    captures: tuple[dict[str, Any], ...] = ()

    def __post_init__(self) -> None:
        if not self.event_id:
            raise ReplayError('event_id 不能为空')
        if not self.body.strip():
            raise ReplayError('article.body 不能为空')
        if not self.page_version.startswith('sha256:') or len(self.page_version) != 71:
            raise ReplayError(f'page_version 不是合法 sha256：{self.page_version!r}')


def load_replay_event(path: str | Path) -> ReplayEvent:
    """读取 ``evidence.json``，返回可回放事件；不等同于重新访问页面。"""
    path = Path(path)
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReplayError(f'无法读取回放证据 {path}: {exc}') from exc
    if not isinstance(payload, Mapping):
        raise ReplayError('evidence.json 必须是 JSON 对象')
    event = payload.get('event') or {}
    article = payload.get('article') or {}
    acquisition = payload.get('acquisition') or {}
    if not isinstance(event, Mapping) or not isinstance(article, Mapping):
        raise ReplayError('event/article 必须是对象')
    body = str(article.get('body') or '')
    page_version = str(acquisition.get('page_version') or article.get('page_version') or '')
    if not page_version:
        page_version = derive_page_version(body)
    captures = acquisition.get('captures')
    captures = tuple(item for item in captures if isinstance(item, Mapping)) \
        if isinstance(captures, list) else ()
    return ReplayEvent(
        event_id=str(event.get('event_id') or path.parent.name),
        title=str(event.get('title') or article.get('title') or event.get('event_id') or ''),
        url=str(event.get('url') or article.get('url') or ''),
        body=body,
        page_version=page_version,
        fetched_at=str(article.get('fetched_at') or ''),
        published_at=str(event.get('published_at') or ''),
        source=str(event.get('source') or ''),
        captures=captures)


class ReplayDriver:
    """把一份真实正文当作单页 DOM 页面回放。

    只实现 DOM 通道：OCR/VLM 提取返回空文本并注明回放限制，不伪造识别结果。
    交互动作不改变页面（真实页面已固化），因此不产生新页面版本。
    """

    backend = 'playwright'

    def __init__(self, event: ReplayEvent) -> None:
        if not isinstance(event, ReplayEvent):
            raise TypeError('event 必须是 ReplayEvent')
        self.event = event
        self._view = self._build_view()
        self.opened = 0
        self.closed = False

    def _build_view(self) -> PageView:
        height = max(1200, min(60000, len(self.event.body) * 4))
        region = Region(region_id='article', role='article_body',
                        bbox=(0, 0, 1440, height), text=self.event.body,
                        scroll_y=0)
        return PageView(page_version=self.event.page_version, url=self.event.url,
                        title=self.event.title, viewport=(1440, 1000),
                        scroll_height=height, regions=(region,),
                        dom_text=self.event.body)

    # ------------------------------------------------------------ PageDriver
    def open(self, goal: ResearchGoal) -> PageView:
        if not isinstance(goal, ResearchGoal):
            raise TypeError('goal 必须是 ResearchGoal')
        self.opened += 1
        return self._view

    def inspect(self, view: PageView) -> Observation:
        return Observation(action='inspect', page_version=view.page_version,
                           cost=ZERO_COST, note='回放：真实取证产物，未重新访问站点')

    def locate(self, view: PageView, goal: ResearchGoal) -> Observation:
        return Observation(action='locate', page_version=view.page_version,
                           candidates=tuple(region.region_id for region in view.regions),
                           cost=ZERO_COST, note='回放：只有一个正文区域')

    def extract(self, view: PageView, region: Region, method: str) -> Observation:
        if method != 'dom':
            return Observation(action='extract', page_version=view.page_version,
                               region_id=region.region_id, role=region.role,
                               extraction=method, text='', cost=ZERO_COST,
                               note=f'回放驱动只保存 DOM 正文，不支持 {method} 提取')
        return Observation(action='extract', page_version=view.page_version,
                           region_id=region.region_id, role=region.role,
                           extraction='dom', text=region.text, cost=ZERO_COST,
                           bbox=region.bbox, capture_id=f'replay_{self.event.event_id}',
                           note='回放：正文来自既有真实取证产物，未重新访问站点')

    def interact(self, view: PageView, region: Region) -> Observation:
        return Observation(action='interact', page_version=view.page_version,
                           region_id=region.region_id, role=region.role,
                           cost=ZERO_COST, view=view,
                           note='回放页面已固化，交互不改变内容')

    def close(self) -> None:
        self.closed = True


def replay_evidence(path: str | Path, event: ReplayEvent | None = None) -> Evidence:
    """生成一条与原始取证绑定一致的证据（仅用于核验对照，不写入生产）。"""
    event = event or load_replay_event(path)
    return Evidence(capture_id=f'replay_{event.event_id}',
                    page_version=event.page_version, region='article',
                    extraction='dom', text=event.body, source_url=event.url,
                    verified=False, note='回放：真实取证产物，未重新访问站点',
                    at=event.fetched_at or now_iso())


__all__ = ['REPLAY_SCHEMA', 'ReplayError', 'ReplayDriver', 'ReplayEvent',
           'load_replay_event', 'replay_evidence']
