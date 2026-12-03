"""Thin adapter binding the OpsEval bridge to the project's OpenCode Go client.

Authentication/key loading is NOT duplicated here: it delegates to
``scripts.business_event_pack._load_api_key`` and ``OpenCodeGoClient``.
No key is bundled in the repository; offline tests inject stub clients instead.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from .errors import CredentialsMissing
from .provider_bridge import AuditLog, ModelClient, OpenCodeBridge, ProviderPolicy

USER_AGENT = 'taptap-autonomous-opseval-provider/0.1'


def _opencode_module() -> Any:
    import scripts.business_event_pack as module
    return module


def load_credential(key_loader: Callable[[], str | None] | None = None) -> str:
    """Reuse the existing auth path; an empty key is an explicit error."""
    module = _opencode_module()
    loader = key_loader if key_loader is not None else module._load_api_key
    key = loader()
    if not isinstance(key, str) or not key.strip():
        raise CredentialsMissing(
            '缺少 OpenCode Go 凭证（OPENCODE_API_KEY 或本地 '
            '~/.local/share/opencode/auth.json 的 opencode-go.key）；不会改用其他供应商')
    return key.strip()


def build_client(*, api_key: str | None = None, base_url: str | None = None,
                 timeout: float = 180.0, http_post: Callable[..., Any] | None = None,
                 ledger: Any | None = None,
                 key_loader: Callable[[], str | None] | None = None) -> Any:
    """Create the existing OpenCode Go client with its own auth path."""
    module = _opencode_module()
    key = api_key.strip() if isinstance(api_key, str) and api_key.strip() else load_credential(key_loader)
    return module.OpenCodeGoClient(api_key=key,
                                   base_url=base_url or module.DEFAULT_GO_BASE,
                                   timeout=timeout, http_post=http_post, ledger=ledger)


class OpenCodeAdapter(OpenCodeBridge):
    """Thin adapter: the OpsEval bridge bound to OpenCode Go transport."""


def build_bridge(*, policy: ProviderPolicy | None = None,
                 config_path: str | Path | None = None,
                 audit: AuditLog | None = None, quota: Any | None = None,
                 client: ModelClient | None = None,
                 api_key: str | None = None, base_url: str | None = None,
                 timeout: float = 180.0, http_post: Callable[..., Any] | None = None,
                 ledger: Any | None = None,
                 key_loader: Callable[[], str | None] | None = None) -> OpenCodeAdapter:
    """Build an adapter; pass `client=` (a stub) for offline tests."""
    bound_client = client
    if bound_client is None:
        bound_client = build_client(api_key=api_key, base_url=base_url, timeout=timeout,
                                    http_post=http_post, ledger=ledger,
                                    key_loader=key_loader)
    return OpenCodeAdapter(client=bound_client, policy=policy, config_path=config_path,
                           audit=audit, quota=quota)
