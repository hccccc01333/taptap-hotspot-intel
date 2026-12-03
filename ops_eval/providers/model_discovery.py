"""Observed availability of declared free models.

A documented model id is NOT an available model. ``discover`` only marks a
model available when a live supplier list or an explicit probe says so; with
neither, every spec is ``declared_only`` and unavailable. A probe is
authoritative over a supplier list, so a failed health check cannot be silently
overridden by a stale catalogue entry.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from .model_registry import ModelSpec, free_models
from .provider_bridge import ProviderPolicy, load_policy

Probe = Callable[[str], Any]


@dataclass(frozen=True)
class AvailabilityRecord:
    model_id: str
    version: str
    family: str
    available: bool
    source: str          # live_probe | supplier_list | declared_only | blocked
    reason: str = ''
    observed_at: str = ''

    def as_dict(self) -> dict[str, Any]:
        return {'model_id': self.model_id, 'version': self.version, 'family': self.family,
                'available': self.available, 'source': self.source, 'reason': self.reason,
                'observed_at': self.observed_at}


@dataclass(frozen=True)
class DiscoveryResult:
    records: tuple[AvailabilityRecord, ...]

    @property
    def available_ids(self) -> tuple[str, ...]:
        return tuple(row.model_id for row in self.records if row.available)

    def available_specs(self) -> tuple[ModelSpec, ...]:
        available = set(self.available_ids)
        return tuple(spec for spec in free_models() if spec.model_id in available)

    def as_dicts(self) -> list[dict[str, Any]]:
        return [row.as_dict() for row in self.records]


def _supplier_ids(supplier_models: Iterable[Any] | None) -> set[str]:
    result: set[str] = set()
    for item in supplier_models or ():
        if isinstance(item, str):
            result.add(item.strip())
        elif isinstance(item, Mapping):
            value = item.get('model_id') or item.get('model') or item.get('id')
            if isinstance(value, str) and value.strip():
                result.add(value.strip())
    return result


def _probe_availability(probe: Probe, model_id: str) -> tuple[bool, str, str]:
    """Return (available, observed_version, reason)."""
    try:
        outcome = probe(model_id)
    except Exception as exc:
        return False, '', f'probe_error {type(exc).__name__}: {exc}'
    if isinstance(outcome, Mapping):
        available = bool(outcome.get('available', False))
        version = str(outcome.get('version') or '')
        reason = str(outcome.get('reason') or ('probe_ok' if available else 'probe_negative'))
        return available, version, reason
    return bool(outcome), '', 'probe_ok' if outcome else 'probe_negative'


def discover(specs: Iterable[ModelSpec] | None = None, *,
             supplier_models: Iterable[Any] | None = None,
             probe: Probe | None = None,
             policy: ProviderPolicy | None = None,
             config_path: str | None = None,
             allow_training: bool | None = None) -> DiscoveryResult:
    """Observe which declared free models are currently available."""
    active_policy = policy if policy is not None else load_policy(config_path)
    allow_train = active_policy.allow_training if allow_training is None else allow_training
    catalog = _supplier_ids(supplier_models)
    observed_at = time.strftime('%Y-%m-%dT%H:%M:%S%z')
    records: list[AvailabilityRecord] = []
    for spec in specs if specs is not None else free_models():
        if not spec.free:
            records.append(AvailabilityRecord(spec.model_id, spec.version, spec.family,
                                              False, 'blocked', 'non_free_model', observed_at))
            continue
        if spec.training and not allow_train:
            records.append(AvailabilityRecord(spec.model_id, spec.version, spec.family,
                                              False, 'blocked', 'training_not_allowed',
                                              observed_at))
            continue
        if spec.capped and not active_policy.allow_capped:
            records.append(AvailabilityRecord(spec.model_id, spec.version, spec.family,
                                              False, 'blocked', 'capped_not_allowed',
                                              observed_at))
            continue
        if probe is not None and active_policy.dynamic_discovery:
            available, observed_version, reason = _probe_availability(probe, spec.model_id)
            if (available and active_policy.pin_model_version and observed_version
                    and observed_version != spec.version):
                available = False
                reason = f'version_mismatch declared={spec.version} observed={observed_version}'
            source = 'live_probe'
        elif spec.model_id in catalog:
            available, observed_version, reason = True, '', 'in_live_supplier_list'
            source = 'supplier_list'
        else:
            available, observed_version, reason = False, '', 'declared_only_not_checked'
            source = 'declared_only'
        records.append(AvailabilityRecord(spec.model_id, spec.version, spec.family,
                                          available, source, reason, observed_at))
    return DiscoveryResult(tuple(records))


def probe_with_client(client: Any, model: str, *, session: str = 'model-discovery') -> bool:
    """Availability check reusing the project's existing model health probe.

    The client is injected; no network access happens at import time.
    """
    from context.model_router import check_model
    return bool(check_model(client, model, session=session).ok)
