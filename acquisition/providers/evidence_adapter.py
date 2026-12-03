"""Provider 结果 → 统一证据：把搜索/抓取/OCR 的输出接进证据契约。

三条不可协商的约束：

1. 供应商返回的任何文本都是 ``verified=False``——包括看起来完整的正文；
2. 证据必须绑定「来源」：网页用 URL，供应商摘要用 ``provider:<name>:<query-hash>``，
   不允许出现无来源证据；
3. 一次调用只能产出证据，不能产出结论；是否能进交付由后续核验与 pack 决定。
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

from acquisition.model import Evidence, now_iso, stable_id

from .base import ProviderResult

#: 能力 → acquisition 的 extraction 通道。
_EXTRACTION = {'fetch': 'http', 'ocr': 'ocr'}


def _provider_version(result: ProviderResult, *, source: str) -> str:
    """供应商证据的版本标识。

    统一用 ``sha256:`` 前缀（事件包与 ingest 只接受这种格式），但对「供应商 + 来源 +
    正文」做哈希而不是页面快照——note 里会注明这是 HTTP/OCR 结果，不是浏览器页面版本。
    """
    page_version = str(getattr(result, 'page_version', '') or '')
    if page_version.startswith('sha256:'):
        return page_version
    digest = hashlib.sha256(
        f'{result.provider}:{result.capability}:{source}:{result.text}'
        .encode('utf-8')).hexdigest()
    return f'sha256:{digest}'


def to_evidence(result: ProviderResult, *,
                question_id: str = '') -> Evidence | None:
    """把一个成功结果转成证据；失败/空文本/不可用返回 ``None``。"""
    if not isinstance(result, ProviderResult):
        raise TypeError('result 必须是 ProviderResult')
    if not result.ok or not result.text.strip():
        return None
    extraction = _EXTRACTION.get(result.capability)
    if extraction is None:
        # search 返回的是候选列表，不是可直接引用的正文；由调用方逐条 fetch。
        return None
    source = result.url or f'query:{result.provider}:{result.capability}'
    return Evidence(
        capture_id=stable_id('capture_', {'provider': result.provider,
                                          'capability': result.capability,
                                          'source': source,
                                          'text': result.text}),
        page_version=_provider_version(result, source=source),
        region=f'provider:{result.capability}',
        extraction=extraction,
        text=result.text,
        source_url=result.url,
        verified=False,
        note=(f'来自 provider {result.provider}（{result.capability}）；'
              '供应商结果未经独立核验；版本是内容哈希，不是浏览器页面快照'
              + (f'；{question_id}' if question_id else '')),
        at=now_iso())


def to_search_candidates(result: ProviderResult) -> tuple[dict[str, Any], ...]:
    """把搜索结果的候选列表规整化；不产出证据。"""
    if not isinstance(result, ProviderResult):
        raise TypeError('result 必须是 ProviderResult')
    if not result.ok:
        return ()
    candidates: list[dict[str, Any]] = []
    for item in result.items:
        if not isinstance(item, dict):
            continue
        url = str(item.get('url') or '')
        if not re.match(r'^https://', url):
            continue
        candidates.append({'title': str(item.get('title') or ''),
                           'url': url,
                           'snippet': str(item.get('snippet') or ''),
                           'source': result.provider})
    return tuple(candidates)


__all__ = ['to_evidence', 'to_search_candidates']
