"""Objective delivery metrics.

pass rate = qualified deliveries / all *required* deliveries.  The denominator
is fixed by the plan, not by what the agent happened to produce: producing
fewer artifacts can never raise the rate.  Missing deliveries, ABSTAIN, model
call failures and NOT_APPLICABLE all stay in the denominator.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from ops_eval.schemas import ACCEPT

from .common import PROXY_NOTE, proxy_authorization

SCHEMA = 'opseval-objective-metrics-v0.1'


@dataclass(frozen=True)
class RequiredDelivery:
    delivery_id: str
    event_id: str
    artifact_type: str
    required: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {'delivery_id': self.delivery_id, 'event_id': self.event_id,
                'artifact_type': self.artifact_type, 'required': self.required}


def _status(value: Any) -> str:
    if value is None:
        return 'missing'
    if isinstance(value, Mapping):
        return str(value.get('status') or 'missing')
    return str(getattr(value, 'status', 'missing') or 'missing')


def pass_rate(required: Sequence[RequiredDelivery],
              results: Mapping[str, Any],
              *, model_call_failures: Mapping[str, Any] | None = None,
              produced_delivery_ids: Sequence[str] | None = None) -> dict[str, Any]:
    required_rows = [row if isinstance(row, RequiredDelivery)
                     else RequiredDelivery(**dict(row)) for row in required]
    plan_ids = [row.delivery_id for row in required_rows if row.required]
    if len(set(plan_ids)) != len(plan_ids):
        raise ValueError('required delivery_id 不能重复')
    model_call_failures = dict(model_call_failures or {})
    produced = list(produced_delivery_ids or [])
    counts: Counter[str] = Counter()
    qualified_ids: list[str] = []
    detail: list[dict[str, Any]] = []
    for row in required_rows:
        if not row.required:
            continue
        did = row.delivery_id
        status = _status(results.get(did))
        note = ''
        if did in model_call_failures:
            status, note = 'model_call_failed', str(model_call_failures[did])[:300]
        elif status == ACCEPT:
            value = results.get(did)
            row_result = dict(value) if isinstance(value, Mapping) else {}
            if bool(row_result.get('business_qualified', True)) and bool(row_result.get('proxy_only', True)):
                qualified_ids.append(did)
            else:
                status = 'accepted_but_unqualified'
        counts[status] += 1
        detail.append({'delivery_id': did, 'event_id': row.event_id,
                       'artifact_type': row.artifact_type,
                       'status': status, 'note': note,
                       'qualified': did in qualified_ids})

    denominator = len(plan_ids)
    numerator = len(qualified_ids)
    rate = numerator / denominator if denominator else 0.0
    unrequested = [item for item in produced if item not in set(plan_ids)]
    return {
        'schema': SCHEMA,
        'pass_rate': round(rate, 6),
        'qualified_deliveries': numerator,
        'required_deliveries': denominator,
        'produced_required_deliveries': len([item for item in produced if item in set(plan_ids)]),
        'unrequested_deliveries': sorted(set(unrequested)),
        'status_counts': dict(counts),
        'detail': detail,
        'denominator_is_plan_driven': True,
        'cannot_improve_by_producing_fewer': True,
        'note': ('分母固定为计划要求的全部交付；缺交、ABSTAIN、模型调用失败与'
                 'NOT_APPLICABLE 均计入分母。' + PROXY_NOTE),
        'proxy_only': True,
        'authorization': proxy_authorization(),
    }
