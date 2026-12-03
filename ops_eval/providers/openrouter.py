"""Optional OpenRouter adapter.

OpenRouter is never selected automatically. It is usable only when BOTH the
OpsEval config explicitly opts in (``providers.openrouter_enabled: true``) and
an ``OPENROUTER_API_KEY`` is configured. The current workspace config has no
such opt-in and no key, so ``configured()`` is False and no request is made.

Even when configured, this adapter only serves ids declared free in the OpsEval
registry: it refuses paid/unregistered ids and never downgrades silently.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

from .errors import CredentialsMissing, PaidFallbackRefused
from .model_registry import is_registered_free
from .provider_bridge import (AuditLog, ModelClient, OpenCodeBridge, ProviderPolicy,
                              load_config)

DEFAULT_OPENROUTER_BASE = 'https://openrouter.ai/api/v1'
CONFIG_FLAG = 'openrouter_enabled'
KEY_ENV = 'OPENROUTER_API_KEY'


def configured(config: dict[str, Any] | None = None, *,
               environ: dict[str, Any] | None = None,
               config_path: str | Path | None = None) -> bool:
    """True only with an explicit config opt-in AND a non-empty key."""
    cfg = config if config is not None else load_config(config_path)
    providers = cfg.get('providers') or {} if isinstance(cfg, dict) else {}
    if not isinstance(providers, dict) or not bool(providers.get(CONFIG_FLAG, False)):
        return False
    env = environ if environ is not None else os.environ
    key = env.get(KEY_ENV)
    return isinstance(key, str) and bool(key.strip())


class OpenRouterClient:
    """Minimal OpenAI-compatible client; inject ``http_post`` for offline tests."""

    def __init__(self, *, api_key: str | None = None,
                 base_url: str = DEFAULT_OPENROUTER_BASE,
                 http_post: Callable[..., Any] | None = None,
                 environ: dict[str, Any] | None = None) -> None:
        env = environ if environ is not None else os.environ
        key = api_key if api_key is not None else env.get(KEY_ENV)
        if not isinstance(key, str) or not key.strip():
            raise CredentialsMissing(
                f'{KEY_ENV} 未配置；OpenRouter 是可选供应商，不会自动启用或切换付费模型')
        self.api_key = key.strip()
        self.base_url = base_url.rstrip('/')
        self._http_post = http_post or self._default_post

    @staticmethod
    def _default_post(url: str, **kwargs: Any) -> Any:
        import requests
        return requests.post(url, **kwargs)

    def complete(self, prompt: str, *, model: str, max_tokens: int,
                 event_id: str, session: str) -> dict[str, Any]:
        if not is_registered_free(model):
            raise PaidFallbackRefused(
                f'OpenRouter 只接受已声明的免费模型；{model} 被拒绝，不切换付费模型')
        response = self._http_post(
            self.base_url + '/chat/completions',
            headers={'Authorization': 'Bearer ' + self.api_key,
                     'Content-Type': 'application/json',
                     'HTTP-Referer': 'taptap-autonomous-opseval',
                     'X-Title': 'TapTap Autonomous OpsEval'},
            json={'model': model,
                  'messages': [{'role': 'user', 'content': prompt}],
                  'max_tokens': max_tokens},
            timeout=180.0)
        status_code = int(getattr(response, 'status_code', 200))
        if status_code != 200:
            raise PaidFallbackRefused(f'OpenRouter HTTP {status_code}；任务保留，不改换付费模型')
        data = response.json()
        message = ((data.get('choices') or [{}])[0].get('message') or {})
        content = message.get('content') or ''
        if not isinstance(content, str) or not content.strip():
            raise ValueError('OpenRouter 未返回 content')
        return {'content': content, 'usage': data.get('usage') or {},
                'model': data.get('model') or model, 'id': data.get('id'),
                'finish_reason': (data.get('choices') or [{}])[0].get('finish_reason') or ''}


def build(**kwargs: Any) -> 'OpenRouterAdapter':
    """Module-level factory matching the other thin adapters."""
    return OpenRouterAdapter.build(**kwargs)


class OpenRouterAdapter(OpenCodeBridge):
    """Thin bridge adapter for the optional OpenRouter transport."""

    @classmethod
    def build(cls, *, config: dict[str, Any] | None = None,
              config_path: str | Path | None = None,
              environ: dict[str, Any] | None = None,
              client: ModelClient | None = None,
              http_post: Callable[..., Any] | None = None,
              policy: ProviderPolicy | None = None,
              audit: AuditLog | None = None, quota: Any | None = None) -> 'OpenRouterAdapter':
        if not configured(config, environ=environ, config_path=config_path):
            raise CredentialsMissing(
                'OpenRouter 未显式启用或缺少密钥；不会自动选择该供应商，也不会切换付费模型')
        bound = client if client is not None else OpenRouterClient(http_post=http_post,
                                                                    environ=environ)
        return cls(client=bound, policy=policy, config_path=config_path,
                   audit=audit, quota=quota)
