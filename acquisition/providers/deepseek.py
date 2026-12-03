"""DeepSeek 原生能力的 Provider 骨架（**未接入真实端点，不可用**）。

本模块只完成三件事：

1. 声明 DeepSeek 作为 Search / Fetch / OCR 供应商的位置与能力；
2. 如实回答可用性：没有 ``DEEPSEEK_API_KEY`` 就是不可用，绝不假装能调用；
3. 把「未实现真实请求」包装成明确错误，避免调用方误以为拿到了内容。

为什么现在不实现真实请求：

- 本机无法联网验证（联网搜索返回 HTTP 402 余额不足），无法确认端点、参数与返回结构；
- 没有真实响应就没有证据绑定与失败模式的依据，硬写端点等于编造。

接入真实调用前必须：按官方文档核对端点与参数 → 记录一次真实请求/响应样本 →
再实现解析与错误映射，并在测试里用录制样本回放。
"""
from __future__ import annotations

import os

from .base import ProviderResult, unavailable

DEFAULT_BASE_URL = 'https://api.deepseek.com'


class DeepSeekProvider:
    """DeepSeek 供应商骨架；真实调用未实现，``available()`` 会如实返回原因。"""

    name = 'deepseek'
    capabilities = ('search', 'fetch', 'ocr')

    def __init__(self, *, api_key: str | None = None,
                 base_url: str = DEFAULT_BASE_URL) -> None:
        self.api_key = api_key or os.environ.get('DEEPSEEK_API_KEY', '')
        self.base_url = base_url.rstrip('/')

    def available(self) -> tuple[bool, str]:
        if not self.api_key:
            return False, '未配置 DEEPSEEK_API_KEY'
        return False, ('已配置凭证，但真实端点与解析未实现（需按官方文档接入并录制样本）')

    def _not_implemented(self, capability: str) -> ProviderResult:
        return unavailable(self.name, capability,
                           'DeepSeek 真实调用未实现：需先核对官方端点并录制样本')

    def search(self, query: str, *, limit: int = 5) -> ProviderResult:
        return self._not_implemented('search')

    def fetch(self, url: str) -> ProviderResult:
        return self._not_implemented('fetch')

    def ocr(self, image: object) -> ProviderResult:
        return self._not_implemented('ocr')


__all__ = ['DEFAULT_BASE_URL', 'DeepSeekProvider']
