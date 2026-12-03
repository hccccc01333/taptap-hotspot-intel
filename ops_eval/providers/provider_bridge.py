"""Single ModelClient bridge for the Autonomous OpsEval provider pool.

The project's existing OpenCode Go client owns authentication (OPENCODE_API_KEY
or the local opencode-go auth.json); this module reuses that loading path rather
than duplicating credentials. Every provider choice is written to an audit
record with the model id and its declared version, including refusals and holds.

Fail-closed rules:
* free_only=true (as in ops_eval/config.yaml) refuses any unregistered/paid model;
* paid_fallback=true never *automatically* switches a model;
* no credential produces an explicit CredentialsMissing error;
* a different model id in the response is a SilentDowngrade, not a quiet swap;
* a reported nonzero cost is a FreeOnlyViolation.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from .errors import (CredentialsMissing, FreeOnlyViolation, PaidFallbackRefused,
                     QuotaExhausted, SilentDowngrade, TrainingNotAllowed,
                     UnregisteredModel)
from .model_registry import ModelSpec, get_model

CONFIG_PATH = Path(__file__).resolve().parents[1] / 'config.yaml'


@runtime_checkable
class ModelClient(Protocol):
    """The one call contract used by every provider in this pool."""

    def complete(self, prompt: str, *, model: str, max_tokens: int,
                 event_id: str, session: str) -> dict[str, Any]:
        ...


@dataclass(frozen=True)
class ProviderPolicy:
    """Provider/judge flags read from ops_eval/config.yaml."""

    free_only: bool = True
    paid_fallback: bool = False
    dynamic_discovery: bool = True
    pin_model_version: bool = True
    allow_training: bool = False
    allow_capped: bool = False
    active_panel_size: int = 5
    min_independent_families: int = 3
    exclude_generator_family: bool = True

    @classmethod
    def from_config(cls, config: dict[str, Any] | None) -> 'ProviderPolicy':
        config = config if isinstance(config, dict) else {}
        providers = config.get('providers') or {}
        judges = config.get('judges') or {}
        if not isinstance(providers, dict):
            providers = {}
        if not isinstance(judges, dict):
            judges = {}
        return cls(
            free_only=bool(providers.get('free_only', True)),
            paid_fallback=bool(providers.get('paid_fallback', False)),
            dynamic_discovery=bool(providers.get('dynamic_discovery', True)),
            pin_model_version=bool(providers.get('pin_model_version', True)),
            allow_training=bool(providers.get('allow_training', False)),
            allow_capped=bool(providers.get('allow_capped', False)),
            active_panel_size=int(judges.get('active_panel_size', 5)),
            min_independent_families=int(judges.get('min_independent_families', 3)),
            exclude_generator_family=bool(judges.get('exclude_generator_family', True)),
        )

    def as_dict(self) -> dict[str, Any]:
        from dataclasses import asdict
        return asdict(self)


def _parse_simple_yaml(text: str) -> dict[str, Any]:
    """Fallback parser for the flat 'section: / key: value' config subset."""
    result: dict[str, Any] = {}
    section: dict[str, Any] | None = None
    for raw in text.splitlines():
        line = raw.split('#', 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(' '))
        key, sep, value = line.strip().partition(':')
        if not sep:
            continue
        value = value.strip()
        if indent == 0:
            section = {}
            result[key] = section
            continue
        if section is None:
            continue
        lowered = value.lower()
        if lowered in ('true', 'false'):
            parsed: Any = lowered == 'true'
        else:
            try:
                parsed = int(value)
            except ValueError:
                parsed = value.strip('"\'')
        section[key] = parsed
    return result


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """Load ops_eval/config.yaml; prefer PyYAML, fall back to the flat subset."""
    config_path = Path(path) if path is not None else CONFIG_PATH
    text = config_path.read_text(encoding='utf-8')
    try:
        import yaml  # type: ignore
    except ImportError:
        return _parse_simple_yaml(text)
    loaded = yaml.safe_load(text)
    return loaded if isinstance(loaded, dict) else {}


def load_policy(path: str | Path | None = None) -> ProviderPolicy:
    return ProviderPolicy.from_config(load_config(path))


@dataclass(frozen=True)
class ProviderChoiceAudit:
    """Immutable audit row: which model was chosen, at what version, and why."""

    model_id: str
    model_version: str
    family: str
    event_id: str
    session: str
    status: str           # completed | refused | failed | held
    reason: str
    chosen_at: str
    pricing: str = 'free'
    source: str = 'registry'

    def as_dict(self) -> dict[str, Any]:
        return {'model_id': self.model_id, 'model_version': self.model_version,
                'family': self.family, 'event_id': self.event_id, 'session': self.session,
                'status': self.status, 'reason': self.reason, 'chosen_at': self.chosen_at,
                'pricing': self.pricing, 'source': self.source}


class AuditLog:
    """Append-only in-memory audit log (inject a sink to persist elsewhere)."""

    def __init__(self, sink: Callable[[dict[str, Any]], None] | None = None) -> None:
        self._records: list[ProviderChoiceAudit] = []
        self._sink = sink

    def record(self, *, model_id: str, model_version: str = 'unverified',
               family: str = 'unknown', event_id: str = '', session: str = '',
               status: str, reason: str = '', pricing: str = 'free',
               source: str = 'registry') -> ProviderChoiceAudit:
        row = ProviderChoiceAudit(model_id=str(model_id), model_version=str(model_version),
                                  family=family, event_id=event_id, session=session,
                                  status=status, reason=reason,
                                  chosen_at=time.strftime('%Y-%m-%dT%H:%M:%S%z'),
                                  pricing=pricing, source=source)
        self._records.append(row)
        if self._sink is not None:
            self._sink(row.as_dict())
        return row

    @property
    def records(self) -> tuple[ProviderChoiceAudit, ...]:
        return tuple(self._records)

    def as_dicts(self) -> list[dict[str, Any]]:
        return [row.as_dict() for row in self._records]


class OpenCodeBridge:
    """Bridges the single ModelClient contract to the existing OpenCode client."""

    def __init__(self, *, client: ModelClient | None = None,
                 client_factory: Callable[[], ModelClient] | None = None,
                 policy: ProviderPolicy | None = None,
                 config_path: str | Path | None = None,
                 audit: AuditLog | None = None, quota: Any | None = None) -> None:
        self.policy = policy if policy is not None else load_policy(config_path)
        self.audit = audit if audit is not None else AuditLog()
        self.quota = quota
        self._client = client
        self._client_factory = client_factory

    @property
    def client(self) -> ModelClient | None:
        return self._client

    def _ensure_client(self) -> ModelClient:
        if self._client is None:
            if self._client_factory is None:
                raise CredentialsMissing(
                    '未提供已认证的 ModelClient，也没有可用的 client_factory；'
                    '不会切换到其他供应商（OPENCODE_API_KEY 或 auth.json）')
            self._client = self._client_factory()
        return self._client

    def _refuse(self, model: str, event_id: str, session: str,
                error: FreeOnlyViolation) -> None:
        spec = None
        try:
            spec = get_model(model)
        except UnregisteredModel:
            pass
        self.audit.record(model_id=model,
                          model_version=spec.version if spec else 'unverified',
                          family=spec.family if spec else 'unknown',
                          event_id=event_id, session=session, status='refused',
                          reason=f'{type(error).__name__}: {error}')
        raise error

    def complete(self, prompt: str, *, model: str, max_tokens: int,
                 event_id: str, session: str) -> dict[str, Any]:
        """Call `model` only; refuse anything that is not a declared free model."""
        try:
            spec: ModelSpec = get_model(model)
        except UnregisteredModel as exc:
            if self.policy.free_only:
                self._refuse(model, event_id, session, PaidFallbackRefused(
                    f'free_only=true：{model} 不是已声明的免费模型，拒绝付费/未知模型回退（{exc}）'))
            self._refuse(model, event_id, session, PaidFallbackRefused(
                f'{model} 未注册且未配置付费供应商；不会自动切换付费模型'))
            raise AssertionError('unreachable')
        if not spec.free:
            self._refuse(model, event_id, session, PaidFallbackRefused(
                f'{model} 不是免费模型；不切换付费模型'))
        if spec.training and not self.policy.allow_training:
            self._refuse(model, event_id, session, TrainingNotAllowed(
                f'{model} 的条款允许训练数据；评测语料不允许使用该模型'))
        if spec.capped and not self.policy.allow_capped:
            self._refuse(model, event_id, session, FreeOnlyViolation(
                f'{model} 存在调用上限且未显式允许；任务应保留等待，不换模型'))

        reservation = None
        if self.quota is not None:
            try:
                reservation = self.quota.reserve(model, event_id, session=session)
            except QuotaExhausted as exc:
                self.audit.record(model_id=model, model_version=spec.version,
                                  family=spec.family, event_id=event_id, session=session,
                                  status='held', reason=str(exc))
                raise

        try:
            client = self._ensure_client()
            result = client.complete(prompt, model=model, max_tokens=max_tokens,
                                     event_id=event_id, session=session)
        except Exception as exc:
            if reservation is not None:
                self.quota.finalize(reservation.reservation_id, status='failed',
                                    error=f'{type(exc).__name__}: {exc}')
            self.audit.record(model_id=model, model_version=spec.version,
                              family=spec.family, event_id=event_id, session=session,
                              status='failed', reason=f'{type(exc).__name__}: {exc}')
            raise

        if not isinstance(result, dict):
            error = FreeOnlyViolation('模型响应不是对象；拒绝当作有效交付')
            if reservation is not None:
                self.quota.finalize(reservation.reservation_id, status='failed',
                                    error=str(error))
            self.audit.record(model_id=model, model_version=spec.version,
                              family=spec.family, event_id=event_id, session=session,
                              status='failed', reason=str(error))
            raise error
        returned_model = str(result.get('model') or model)
        if returned_model != model:
            error = SilentDowngrade(f'请求 {model}，实际由 {returned_model} 应答；拒绝静默换模型')
            if reservation is not None:
                self.quota.finalize(reservation.reservation_id, status='failed',
                                    error=str(error))
            self.audit.record(model_id=model, model_version=spec.version,
                              family=spec.family, event_id=event_id, session=session,
                              status='failed', reason=str(error))
            raise error
        usage = result.get('usage') or {}
        cost = usage.get('cost') if isinstance(usage, dict) else None
        if cost not in (None, 0, 0.0):
            error = FreeOnlyViolation(f'{model} 报告了非零费用 {cost}；停止调用，不切换付费模型')
            if reservation is not None:
                self.quota.finalize(reservation.reservation_id, status='failed',
                                    error=str(error))
            self.audit.record(model_id=model, model_version=spec.version,
                              family=spec.family, event_id=event_id, session=session,
                              status='failed', reason=str(error))
            raise error

        if reservation is not None:
            self.quota.finalize(reservation.reservation_id, status='ok', usage=usage)
        self.audit.record(model_id=model, model_version=spec.version,
                          family=spec.family, event_id=event_id, session=session,
                          status='completed', reason='declared free model; version pinned in audit')
        return result
