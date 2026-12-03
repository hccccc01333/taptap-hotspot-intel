"""Errors shared by the OpsEval provider pool.

All errors fail closed: a refusal never falls back to a paid model, never
switches to a different model, and never relaxes an evaluation standard.
"""
from __future__ import annotations


class ProviderError(RuntimeError):
    """Base class for provider-pool failures."""


class CredentialsMissing(ProviderError):
    """No usable credential was supplied; do not try another provider."""


class FreeOnlyViolation(ProviderError):
    """An action would break the configured free-only guarantee."""


class PaidFallbackRefused(FreeOnlyViolation):
    """A paid/unregistered model was requested or a paid fallback was attempted."""


class SilentDowngrade(FreeOnlyViolation):
    """The response came from a model other than the one that was requested."""


class TrainingNotAllowed(FreeOnlyViolation):
    """The model's terms allow training on prompts/completions; not permitted by policy."""


class UnregisteredModel(FreeOnlyViolation):
    """The model id is not a declared, free model in the registry."""


class QuotaExhausted(ProviderError):
    """A per-model call limit was reached.

    The concrete action is to hold the affected task and stop that judge.
    There is deliberately no paid fallback and no standard relaxation: both
    are recorded as False so a caller cannot quietly reinterpret the hold.
    """

    def __init__(self, model_id: str, event_id: str, limit: int | None,
                 reason: str = '') -> None:
        self.model_id = model_id
        self.event_id = event_id
        self.limit = limit
        self.reason = reason or f'{model_id} 已达到调用上限 {limit}'
        self.hold_action = {
            'action': 'hold_task',
            'stop_judge': True,
            'paid_fallback': False,
            'standards_relaxed': False,
        }
        super().__init__(self.reason + '；保留任务并停止该裁判，不切换付费模型，不降低标准')

    def as_dict(self) -> dict[str, object]:
        return {'error': 'QuotaExhausted', 'model_id': self.model_id,
                'event_id': self.event_id, 'limit': self.limit,
                'reason': self.reason, 'hold_action': dict(self.hold_action)}
