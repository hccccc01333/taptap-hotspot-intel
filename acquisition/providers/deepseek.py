"""DeepSeek 官方 Search / Fetch / OCR 工具接入（2026-12-03 按官方文档实现）。

端点（Base URL ``https://api.deepseek.com``）::

    POST /v1/tools/search    # 按 query 搜索网页，返回结构化候选（JSON）
    POST /v1/tools/fetch     # 抓取单个网页，返回 Markdown 正文（JSON）
    POST /v1/tools/ocr       # 识别文件文字，按页返回（multipart/form-data）

鉴权：请求头 ``Authorization: Bearer <DEEPSEEK_API_KEY>``；JSON 接口带
``Content-Type: application/json``，OCR 用 multipart 且不得携带其它字段。

计费：Search / Fetch 按成功请求计（各 5 元 / 1000 次）；OCR 按识别成功页数计
（1.5 元 / 1000 页）。失败、无结果不计费。

本模块遵守 ``docs/V4-Provider接入清单.md``：

1. **字段不猜**：响应结构不符即 ``failed``，不用 ``get(...) or ''`` 把缺字段吞成空；
2. **错误映射**：4xx/5xx/网络异常统一转 ``failed``，保留供应商错误码与消息；
3. **429 不自动重试**（清单要求限流不重试），由调用方决定是否稍后再试；
4. **搜索只产出候选**，不产出证据；fetch / OCR 正文经
   :func:`acquisition.providers.evidence_adapter.to_evidence` 转为 ``verified=False`` 证据；
5. **凭证不落盘**：只从环境变量或 Windows 注册表读取，不打印、不写文件。

OCR 注意：``pages[].text`` 是模型原始输出（不清理，rich 模式带 ``<｜ref｜>`` 等标记）；
``finish_reason=length`` 表示该页文本不完整，此时结果仍为 ``ok``，但 ``error`` 字段
带「文本不完整」提示、``cost.truncated_pages`` 记录页数，调用方不得把它当完整正文。
"""
from __future__ import annotations

import json
import mimetypes
import os
import sys
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from .base import ProviderResult, failed, unavailable

DEFAULT_BASE_URL = 'https://api.deepseek.com'
SEARCH_PATH = '/v1/tools/search'
FETCH_PATH = '/v1/tools/fetch'
OCR_PATH = '/v1/tools/ocr'
ENV_KEYS = ('DEEPSEEK_API_KEY', 'LLM_API_KEY')
MAX_QUERY_CHARS = 128
MAX_COUNT = 50
MAX_URL_CHARS = 8192
MAX_OCR_BYTES = 100 * 1024 * 1024
OCR_PURPOSES = ('text_recognition', 'rich_layout_recognition')
DEFAULT_TIMEOUT = 30.0
#: Fetch 需要在服务端抓取整页，实测 15 秒级，默认放宽到 90 秒（超时不失败扣费）。
DEFAULT_FETCH_TIMEOUT = 90.0
DEFAULT_OCR_TIMEOUT = 180.0

#: poster 签名：URL、请求头、请求体、超时 → (HTTP 状态码, 响应文本)；测试注入。
Poster = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, str]]
#: OCR poster 签名：URL、请求头、表单字段、文件、超时 → (HTTP 状态码, 响应文本)。
OcrPoster = Callable[
    [str, dict[str, str], dict[str, str], dict[str, tuple[str, bytes, str]], float],
    tuple[int, str]]

_STATUS_REASON = {
    400: '请求头或请求体不合法',
    401: 'API Key 缺失或无效',
    402: '账号余额不足',
    403: 'Fetch 请求被安全策略拒绝',
    404: '未能获取可用的网页内容',
    408: '读取请求体超时',
    413: '请求体超过大小限制',
    429: '超过 QPS / 并发识别上限',
    500: '服务器内部错误',
    503: '服务繁忙',
    504: '下游请求超时',
}


class _Invalid(ValueError):
    """请求参数或响应结构不符合官方文档。"""


def _env_credential() -> str:
    """按环境变量 → Windows 注册表取凭证；不打印、不缓存到文件。"""
    for name in ENV_KEYS:
        value = os.environ.get(name, '')
        if isinstance(value, str) and value.strip():
            return value.strip()
    if sys.platform == 'win32':
        import winreg

        for hive, path in (
            (winreg.HKEY_LOCAL_MACHINE,
             r'SYSTEM\CurrentControlSet\Control\Session Manager\Environment'),
            (winreg.HKEY_CURRENT_USER, r'Environment'),
        ):
            try:
                with winreg.OpenKey(hive, path) as registry:
                    for name in ENV_KEYS:
                        try:
                            value = winreg.QueryValueEx(registry, name)[0]
                        except OSError:
                            continue
                        if isinstance(value, str) and value.strip():
                            return value.strip()
            except OSError:
                continue
    return ''


def _validate_query(query: Any) -> str:
    if not isinstance(query, str):
        raise _Invalid('query 必须是字符串')
    if not query.strip():
        raise _Invalid('query 不能为空白')
    if len(query) > MAX_QUERY_CHARS:
        raise _Invalid(f'query 超过 {MAX_QUERY_CHARS} 个字符')
    return query


def _validate_count(limit: Any) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise _Invalid('count 必须是整数')
    if not 1 <= limit <= MAX_COUNT:
        raise _Invalid(f'count 必须在 1 到 {MAX_COUNT} 之间')
    return limit


def _validate_url(url: Any) -> str:
    if not isinstance(url, str):
        raise _Invalid('url 必须是字符串')
    if not url:
        raise _Invalid('url 不能为空')
    if len(url) > MAX_URL_CHARS:
        raise _Invalid(f'url 超过 {MAX_URL_CHARS} 个字符')
    if any(char.isspace() for char in url):
        raise _Invalid('url 不能包含空白字符')
    parts = urlsplit(url)
    if parts.scheme not in ('http', 'https'):
        raise _Invalid('url 必须是 HTTP/HTTPS 地址')
    if not parts.hostname:
        raise _Invalid('url 必须包含 host')
    if parts.username is not None or parts.password is not None:
        raise _Invalid('url 不能携带用户名或密码')
    return url


def _require_text(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise _Invalid(f'字段 {field} 不是字符串')
    return value


def _optional_text(value: Any, field: str) -> str:
    if value is None:
        return ''
    if not isinstance(value, str):
        raise _Invalid(f'字段 {field} 不是字符串或 null')
    return value


def _error_detail(text: str, limit: int = 300) -> str:
    """从 OpenAI 兼容错误体里取 code / message；取不到就截断原文。"""
    try:
        payload = json.loads(text)
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        error = payload.get('error')
        if isinstance(error, dict):
            parts = []
            code = error.get('code')
            message = error.get('message')
            if isinstance(code, str) and code:
                parts.append(code)
            if isinstance(message, str) and message:
                parts.append(message)
            if parts:
                return '；'.join(parts)[:limit]
    return str(text or '').strip()[:limit]


def _search_items(payload: Any) -> tuple[tuple[dict[str, Any], ...], int]:
    """严格解析 ``results``；返回 (候选元组, 正文字符数)。"""
    if not isinstance(payload, dict):
        raise _Invalid('响应不是 JSON 对象')
    results = payload.get('results')
    if not isinstance(results, list):
        raise _Invalid('响应缺少 results 数组')
    items: list[dict[str, Any]] = []
    content_chars = 0
    for index, raw in enumerate(results):
        if not isinstance(raw, dict):
            raise _Invalid(f'results[{index}] 不是对象')
        url = _require_text(raw.get('url'), f'results[{index}].url')
        if not url.startswith(('http://', 'https://')):
            raise _Invalid(f'results[{index}].url 不是 HTTP/HTTPS 地址')
        title = _require_text(raw.get('title'), f'results[{index}].title')
        snippet = _optional_text(raw.get('snippet'), f'results[{index}].snippet')
        summary = _optional_text(raw.get('summary'), f'results[{index}].summary')
        content = _optional_text(raw.get('content'), f'results[{index}].content')
        site_name = raw.get('site_name')
        if site_name is not None and not isinstance(site_name, str):
            raise _Invalid(f'results[{index}].site_name 不是字符串或 null')
        site_icon = raw.get('site_icon')
        if site_icon is not None and not isinstance(site_icon, str):
            raise _Invalid(f'results[{index}].site_icon 不是字符串或 null')
        date = raw.get('date')
        if date is not None and not isinstance(date, str):
            raise _Invalid(f'results[{index}].date 不是字符串或 null')
        authority = raw.get('authority')
        if isinstance(authority, bool) or not isinstance(authority, int) or not -1 <= authority <= 4:
            raise _Invalid(f'results[{index}].authority 不是 -1 到 4 的整数')
        rerank = raw.get('rerank_score')
        if isinstance(rerank, bool) or not isinstance(rerank, (int, float)):
            raise _Invalid(f'results[{index}].rerank_score 不是数字')
        content_chars += len(content)
        items.append({'title': title, 'url': url, 'snippet': snippet,
                      'summary': summary, 'content': content,
                      'site_name': site_name, 'site_icon': site_icon,
                      'date': date, 'authority': authority,
                      'rerank_score': float(rerank)})
    return tuple(items), content_chars


def _validate_purpose(purpose: Any) -> str:
    if purpose not in OCR_PURPOSES:
        raise _Invalid('purpose 需为 text_recognition 或 rich_layout_recognition')
    return purpose


def _read_upload(image: Any) -> tuple[str, bytes]:
    """把路径 / 字节串 / 可读文件对象规整成 (文件名, 字节)。"""
    if isinstance(image, (str, os.PathLike)):
        path = Path(image)
        if not path.is_file():
            raise _Invalid(f'待识别文件不存在: {path}')
        data = path.read_bytes()
        name = path.name
    elif isinstance(image, (bytes, bytearray)):
        data = bytes(image)
        name = 'upload.bin'
    elif hasattr(image, 'read'):
        data = image.read()
        if isinstance(data, str):
            data = data.encode('utf-8')
        name = Path(str(getattr(image, 'name', 'upload.bin'))).name
    else:
        raise _Invalid('image 需为文件路径、字节串或可读文件对象')
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise _Invalid('待识别文件为空')
    data = bytes(data)
    if len(data) > MAX_OCR_BYTES:
        raise _Invalid('文件超过 100 MiB')
    return name, data


def _ocr_pages(payload: Any) -> tuple[str, int, int]:
    """严格解析 OCR 响应；返回 (合并正文, 页数, 不完整页数)。"""
    if not isinstance(payload, dict):
        raise _Invalid('响应不是 JSON 对象')
    if payload.get('object') != 'ocr.result':
        raise _Invalid('响应 object 不是 ocr.result')
    _validate_purpose(payload.get('purpose'))
    pages = payload.get('pages')
    if not isinstance(pages, list):
        raise _Invalid('响应缺少 pages 数组')
    count = payload.get('page_count')
    if isinstance(count, bool) or not isinstance(count, int):
        raise _Invalid('page_count 不是整数')
    if count != len(pages):
        raise _Invalid('page_count 与 pages 长度不一致')
    texts: list[str] = []
    truncated = 0
    for index, page in enumerate(pages):
        if not isinstance(page, dict):
            raise _Invalid(f'pages[{index}] 不是对象')
        page_index = page.get('index')
        if isinstance(page_index, bool) or page_index != index:
            raise _Invalid(f'pages[{index}].index 与顺序不一致')
        texts.append(_require_text(page.get('text'), f'pages[{index}].text'))
        finish = page.get('finish_reason')
        if finish not in ('stop', 'length'):
            raise _Invalid(f'pages[{index}].finish_reason 不是 stop/length')
        if finish == 'length':
            truncated += 1
    return '\n\n'.join(texts), len(pages), truncated


def _default_poster(url: str, headers: dict[str, str], body: dict[str, Any],
                    timeout: float) -> tuple[int, str]:
    import requests

    response = requests.post(url, json=body, headers=headers, timeout=timeout)
    return response.status_code, response.text


def _default_ocr_poster(url: str, headers: dict[str, str], fields: dict[str, str],
                        files: dict[str, tuple[str, bytes, str]],
                        timeout: float) -> tuple[int, str]:
    import requests

    response = requests.post(url, headers=headers, data=fields, files=files,
                             timeout=timeout)
    return response.status_code, response.text


class DeepSeekProvider:
    """DeepSeek 官方 Search / Fetch / OCR；能力声明与官方文档一致。"""

    name = 'deepseek'
    capabilities = ('search', 'fetch', 'ocr')

    def __init__(self, *, api_key: str | None = None,
                 base_url: str = DEFAULT_BASE_URL,
                 timeout: float = DEFAULT_TIMEOUT,
                 fetch_timeout: float = DEFAULT_FETCH_TIMEOUT,
                 ocr_timeout: float = DEFAULT_OCR_TIMEOUT,
                 poster: Poster | None = None,
                 ocr_poster: OcrPoster | None = None) -> None:
        self.api_key = (api_key if api_key is not None else _env_credential()).strip()
        self.base_url = base_url.rstrip('/')
        if not self.base_url.startswith('https://'):
            raise ValueError('base_url 必须是 https')
        if min(timeout, fetch_timeout, ocr_timeout) <= 0:
            raise ValueError('timeout 必须为正数')
        self.timeout = float(timeout)
        self.fetch_timeout = float(fetch_timeout)
        self.ocr_timeout = float(ocr_timeout)
        self._poster = poster or _default_poster
        self._ocr_poster = ocr_poster or _default_ocr_poster

    # ------------------------------------------------------------------ 自检
    def available(self) -> tuple[bool, str]:
        """凭证存在即视为可尝试；余额不足（402）会在调用时如实暴露。"""
        if not self.api_key:
            return False, '未配置 DEEPSEEK_API_KEY'
        return True, 'ok'

    # ------------------------------------------------------------------ 调用
    def search(self, query: str, *, limit: int = 5,
               need_content: bool = False) -> ProviderResult:
        """按 query 搜索；成功返回候选 ``items``，搜索无结果返回空元组且状态 ok。"""
        if not self.api_key:
            return unavailable(self.name, 'search', '未配置 DEEPSEEK_API_KEY')
        try:
            body = {'query': _validate_query(query),
                    'count': _validate_count(limit),
                    'need_content': bool(need_content)}
        except _Invalid as exc:
            return failed(self.name, 'search', str(exc))
        status, text = self._request(SEARCH_PATH, body)
        if status is None:
            return failed(self.name, 'search', text)
        if status != 200:
            return failed(self.name, 'search', self._http_error(status, text))
        try:
            payload = json.loads(text)
            items, content_chars = _search_items(payload)
        except ValueError as exc:
            return failed(self.name, 'search', f'响应解析失败：{exc}')
        cost = {'requests': 1, 'billed_requests': 1 if items else 0,
                'items': len(items), 'chars': content_chars}
        return ProviderResult(provider=self.name, capability='search', status='ok',
                              items=items, cost=cost)

    def fetch(self, url: str) -> ProviderResult:
        """抓取单页 Markdown 正文；正文为空按失败处理，避免制造空证据。"""
        if not self.api_key:
            return unavailable(self.name, 'fetch', '未配置 DEEPSEEK_API_KEY')
        try:
            target = _validate_url(url)
        except _Invalid as exc:
            return failed(self.name, 'fetch', str(exc))
        status, text = self._request(FETCH_PATH, {'url': target},
                                     timeout=self.fetch_timeout)
        if status is None:
            return failed(self.name, 'fetch', text)
        if status != 200:
            return failed(self.name, 'fetch', self._http_error(status, text))
        try:
            payload = json.loads(text)
            if not isinstance(payload, dict):
                raise _Invalid('响应不是 JSON 对象')
            content = _require_text(payload.get('content'), 'content')
            title = _optional_text(payload.get('title'), 'title')
        except ValueError as exc:
            return failed(self.name, 'fetch', f'响应解析失败：{exc}')
        if not content.strip():
            return failed(self.name, 'fetch', '返回正文为空')
        cost = {'requests': 1, 'billed_requests': 1, 'chars': len(content)}
        return ProviderResult(provider=self.name, capability='fetch', status='ok',
                              url=target, title=title, text=content, cost=cost)

    def ocr(self, image: Any, *,
            purpose: str = 'text_recognition') -> ProviderResult:
        """识别文件文字；``image`` 可传路径、字节串或可读文件对象。

        返回 ``text`` 为逐页正文（``\n\n`` 分隔）。有页面 ``finish_reason=length``
        时结果仍为 ``ok``，但 ``error`` 带不完整提示、``cost.truncated_pages`` 计数。
        """
        if not self.api_key:
            return unavailable(self.name, 'ocr', '未配置 DEEPSEEK_API_KEY')
        try:
            purpose = _validate_purpose(purpose)
            filename, data = _read_upload(image)
        except _Invalid as exc:
            return failed(self.name, 'ocr', str(exc))
        content_type = mimetypes.guess_type(filename)[0] or 'application/octet-stream'
        fields = {'purpose': purpose}
        files = {'file': (filename, data, content_type)}
        url = self.base_url + OCR_PATH
        headers = {'Authorization': 'Bearer ' + self.api_key}
        try:
            status, text = self._ocr_poster(url, headers, fields, files, self.ocr_timeout)
        except Exception as exc:  # 网络异常统一转失败，由路由降级
            return failed(self.name, 'ocr', f'连接失败：{type(exc).__name__}: {exc}')
        if status != 200:
            return failed(self.name, 'ocr', self._http_error(status, text))
        try:
            payload = json.loads(text)  # 服务端可能先发换行，属于 JSON 前导空白
            if isinstance(payload, dict) and payload.get('error'):
                raise _Invalid(_error_detail(text) or 'OCR 未完成')
            body, pages, truncated = _ocr_pages(payload)
        except ValueError as exc:
            return failed(self.name, 'ocr', f'响应解析失败：{exc}')
        warning = (f'{truncated} 页输出达到上限，文本不完整'
                   if truncated else '')
        cost = {'requests': 1, 'pages': pages, 'truncated_pages': truncated,
                'chars': len(body)}
        return ProviderResult(provider=self.name, capability='ocr', status='ok',
                              title=filename, text=body, error=warning, cost=cost)

    # ------------------------------------------------------------------ 内部
    def _request(self, path: str, body: dict[str, Any], *,
                 timeout: float | None = None) -> tuple[int | None, str]:
        url = self.base_url + path
        headers = {'Authorization': 'Bearer ' + self.api_key,
                   'Content-Type': 'application/json'}
        try:
            return self._poster(url, headers, body,
                                self.timeout if timeout is None else timeout)
        except Exception as exc:  # 网络异常统一转失败，由路由降级
            return None, f'连接失败：{type(exc).__name__}: {exc}'

    @staticmethod
    def _http_error(status: int, text: str) -> str:
        reason = _STATUS_REASON.get(status, '请求未完成')
        detail = _error_detail(text)
        return f'HTTP {status} {reason}' + (f'：{detail}' if detail else '')


__all__ = ['DEFAULT_BASE_URL', 'ENV_KEYS', 'FETCH_PATH', 'OCR_PATH', 'OCR_PURPOSES',
           'SEARCH_PATH', 'DeepSeekProvider']
