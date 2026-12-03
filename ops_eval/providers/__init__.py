"""Provider / model pool for TapTap Autonomous OpsEval.

The registry declares models; discovery observes availability; the bridge is
the single call contract; quotas hold tasks instead of switching to paid
models; every choice carries a model id and version into the audit log.
"""
from __future__ import annotations

from . import errors, model_discovery, model_registry, opencode, openrouter, provider_bridge, quota_manager
from .errors import (CredentialsMissing, FreeOnlyViolation, PaidFallbackRefused,
                     ProviderError, QuotaExhausted, SilentDowngrade,
                     TrainingNotAllowed, UnregisteredModel)
from .model_registry import (MODELS, UNKNOWN_FAMILY, ModelSpec, count_independent_families,
                             independent_families, validate_panel)
from .provider_bridge import (AuditLog, ModelClient, OpenCodeBridge, ProviderChoiceAudit,
                              ProviderPolicy, load_config, load_policy)
from .quota_manager import HeldTask, QuotaManager, Reservation

POOL_SCHEMA = 'opseval-providers-v0.1'

__all__ = [
    'POOL_SCHEMA', 'errors', 'model_discovery', 'model_registry', 'opencode',
    'openrouter', 'provider_bridge', 'quota_manager',
    'ProviderError', 'CredentialsMissing', 'FreeOnlyViolation', 'PaidFallbackRefused',
    'SilentDowngrade', 'TrainingNotAllowed', 'UnregisteredModel', 'QuotaExhausted',
    'MODELS', 'UNKNOWN_FAMILY', 'ModelSpec', 'independent_families',
    'count_independent_families', 'validate_panel',
    'ModelClient', 'ProviderPolicy', 'AuditLog', 'ProviderChoiceAudit',
    'OpenCodeBridge', 'load_config', 'load_policy',
    'QuotaManager', 'Reservation', 'HeldTask',
]
