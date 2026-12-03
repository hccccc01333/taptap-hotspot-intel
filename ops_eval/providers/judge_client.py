# -*- coding: utf-8 -*-
"""OpsEval-specific OpenCode Go client.

The project's generic ``OpenCodeGoClient`` hard-codes a system prompt for
drafting TapTap material.  That is wrong for judging, and with reasoning-heavy
free models (e.g. hy4-flash-free) it can consume the whole token budget in
``reasoning`` and return an empty ``content``.  This client keeps the same
auth path but sends the caller's prompt verbatim and treats an empty content
as an explicit failure with the finish reason recorded — never as a verdict.
"""
from __future__ import annotations

import os
import time
from typing import Any, Callable

DEFAULT_GO_BASE = 'https://opencode.ai/inference/go/openai/v1'
USER_AGENT = 'taptap-autonomous-opseval-judge/0.1'


class JudgeCallError(RuntimeError):
    pass


def load_key(key_loader: Callable[[], str | None] | None = None) -> str:
    loader = key_loader or _default_loader
    key = loader()
    if not isinstance(key, str) or not key.strip():
        raise JudgeCallError('缺少 OpenCode Go 凭证（OPENCODE_API_KEY 或 auth.json）')
    return key.strip()


def _default_loader() -> str | None:
    from scripts.business_event_pack import _load_api_key
    return _load_api_key()


class OpenCodeJudgeClient:
    """Implements the ops_eval ModelClient protocol for live judging."""

    def __init__(self, *, api_key: str | None = None,
                 base_url: str = DEFAULT_GO_BASE, timeout: float = 180.0,
                 http_post: Callable[..., Any] | None = None,
                 key_loader: Callable[[], str | None] | None = None) -> None:
        self.api_key = api_key.strip() if isinstance(api_key, str) and api_key.strip() else load_key(key_loader)
        self.base_url = base_url.rstrip('/')
        self.timeout = timeout
        self._post = http_post or self._default_post

    @staticmethod
    def _default_post(url: str, **kwargs: Any) -> Any:
        import requests
        return requests.post(url, **kwargs)

    def complete(self, prompt: str, *, model: str, max_tokens: int,
                 event_id: str, session: str,
                 retries: int = 3, backoff: float = 2.0) -> dict[str, Any]:
        last_exc: Exception | None = None
        for attempt in range(retries):
            try:
                return self._complete_once(prompt, model=model,
                                           max_tokens=max_tokens, session=session)
            except (JudgeCallError, OSError) as exc:
                # Retry only transport failures / server errors, never a
                # policy refusal (non-zero cost) or a verdict judgement.
                text = str(exc)
                # Permanent refusals: never retry (region locks, bad model,
                # non-zero cost). Retrying them only burns time and quota.
                if ('非零成本' in text or 'HTTP 400' in text
                        or 'HTTP 401' in text or 'HTTP 403' in text
                        or 'HTTP 404' in text):
                    raise
                last_exc = exc
                if attempt + 1 < retries:
                    time.sleep(backoff * (2 ** attempt))
        raise JudgeCallError(
            f'重试 {retries} 次后仍失败: {type(last_exc).__name__}: '
            f'{str(last_exc)[:120]}') from last_exc

    def _complete_once(self, prompt: str, *, model: str, max_tokens: int,
                       session: str) -> dict[str, Any]:
        response = self._post(
            self.base_url + '/chat/completions',
            headers={'Authorization': 'Bearer ' + self.api_key,
                     'Content-Type': 'application/json',
                     'User-Agent': USER_AGENT,
                     'x-opencode-session': session},
            json={'model': model,
                  'messages': [{'role': 'user', 'content': prompt}],
                  'max_tokens': max_tokens, 'temperature': 0.0},
            timeout=self.timeout)
        status = int(getattr(response, 'status_code', 200))
        text = getattr(response, 'text', '')
        if status != 200:
            raise JudgeCallError(f'HTTP {status}: {text[:200]}')
        data = response.json()
        choice = (data.get('choices') or [{}])[0]
        message = choice.get('message') or {}
        content = message.get('content') or ''
        cost = ((data.get('usage') or {}).get('cost'))
        if cost not in (None, 0, 0.0, '0'):
            raise JudgeCallError(f'模型报告非零成本 {cost}；免费约束下拒绝')
        if not isinstance(content, str) or not content.strip():
            raise JudgeCallError(
                '模型未返回正文（finish_reason='
                f'{choice.get("finish_reason")!r}，reasoning 可能耗尽 token）；判为调用失败，不是弃权票')
        return {'content': content, 'usage': data.get('usage') or {},
                'model': data.get('model') or model, 'id': data.get('id'),
                'finish_reason': choice.get('finish_reason') or ''}
