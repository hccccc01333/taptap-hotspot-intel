"""事实生命周期：同一事件新旧版本之间，旧引文是否仍然可见。

这一层只回答一个确定性问题：**某条旧事实的逐字引文，在新版本正文里还找得到吗？**

- 找不到 → ``stale`` 候选（旧版本证据不能冒充当前事实，需补查或人工复查）；
- 找得到 → ``present``（同一表述仍可见，不代表事实已被再次核验）；
- 页面版本没变 → 不做存续判断（没有新观察，谈不上过期）。

它**不判断**「新版本是否更正了旧说法」「哪个版本是对的」，也不删除任何事实；
过期只影响使用资格，不改变历史记录。判定口径与 ``context.engine`` 的 stale
检测一致（空白归一后子串匹配），避免研究层与事件层出现两套标准。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from acquisition.model import now_iso

from .model import CandidateFact

#: 旧引文状态。``present`` 只表示文字仍可见，不是事实复核。
FACT_STATUSES = ('present', 'stale')


@dataclass(frozen=True)
class FactStatus:
    capture_id: str
    question_id: str
    quote: str
    status: str
    detail: str = ''

    def __post_init__(self) -> None:
        if self.status not in FACT_STATUSES:
            raise ValueError(f'未知事实状态: {self.status}')

    def as_dict(self) -> dict[str, str]:
        return {'capture_id': self.capture_id, 'question_id': self.question_id,
                'quote': self.quote, 'status': self.status, 'detail': self.detail}


@dataclass(frozen=True)
class LifecycleReport:
    """一次新旧版本对比的结果；``stale`` 是候选，不是已确认的失效。"""

    event_id: str
    old_page_version: str
    new_page_version: str
    version_changed: bool
    present: tuple[FactStatus, ...]
    stale: tuple[FactStatus, ...]
    checked_at: str = ''
    note: str = ''

    def as_dict(self) -> dict[str, object]:
        return {
            'schema': 'research-lifecycle-v0.1',
            'event_id': self.event_id,
            'old_page_version': self.old_page_version,
            'new_page_version': self.new_page_version,
            'version_changed': self.version_changed,
            'present': [item.as_dict() for item in self.present],
            'stale': [item.as_dict() for item in self.stale],
            'checked_at': self.checked_at,
            'note': self.note or ('引文存续检查：stale 只表示旧引文在新正文不可见，'
                                  '不表示旧版本说错了，也不自动删除历史事实'),
        }


def _normalise(value: str) -> str:
    # 延迟导入：context.engine 的归一与 ingest/stale 判定保持同一口径。
    from context.engine import normalize as engine_normalize  # noqa: PLC0415

    return engine_normalize(str(value or ''))


def compare_versions(facts: Sequence[CandidateFact], *, event_id: str,
                     old_page_version: str, new_page_version: str,
                     new_body: str) -> LifecycleReport:
    """对比旧事实与新版本正文，返回 present / stale 分类。

    ``facts`` 应为旧版本产出的事实（通常 ``ResearchOutcome.facts``）；
    只有绑定旧 ``page_version`` 的事实参与判断，跨版本事实原样跳过。
    """
    if not isinstance(event_id, str) or not event_id:
        raise ValueError('event_id 不能为空')
    if not new_page_version.startswith('sha256:'):
        raise ValueError('new_page_version 必须是 sha256: 前缀')
    body = _normalise(new_body)
    if not body:
        raise ValueError('new_body 不能为空')
    changed = old_page_version != new_page_version
    present: list[FactStatus] = []
    stale: list[FactStatus] = []
    for fact in facts:
        if not isinstance(fact, CandidateFact):
            raise TypeError('facts 必须是 CandidateFact 序列')
        if changed and fact.page_version != old_page_version:
            continue
        quote = _normalise(fact.quote)
        if quote and quote in body:
            present.append(FactStatus(fact.capture_id, fact.question_id, fact.quote,
                                      'present', '引文在新版本中仍可见'))
        elif changed:
            stale.append(FactStatus(fact.capture_id, fact.question_id, fact.quote,
                                    'stale',
                                    '旧引文在新版本正文中不可见；旧证据只作历史版本'))
        else:
            present.append(FactStatus(fact.capture_id, fact.question_id, fact.quote,
                                      'present', '页面版本未变，跳过存续判断'))
    return LifecycleReport(event_id=event_id,
                           old_page_version=old_page_version,
                           new_page_version=new_page_version,
                           version_changed=changed,
                           present=tuple(present), stale=tuple(stale),
                           checked_at=now_iso())


def stale_facts(report: LifecycleReport) -> tuple[FactStatus, ...]:
    """便利函数：只取 stale 候选。"""
    return report.stale


__all__ = ['FACT_STATUSES', 'FactStatus', 'LifecycleReport', 'compare_versions',
           'stale_facts']
