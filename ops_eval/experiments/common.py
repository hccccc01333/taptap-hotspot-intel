# -*- coding: utf-8 -*-
"""Deterministic, offline primitives shared by every experiment group.

Hard rules encoded here (spec §13, §15):

1. A frozen dataset is identified by content hashes of *all* its cases plus a
   dataset hash.  Experiment groups that share events (judge vs. agent) are
   rejected — tuning a judge on the agent test set, or optimising an agent on a
   frozen holdout, is leakage.
2. Model access is **injected**.  No key, URL or network session is stored in
   this layer.  With no client, an experiment can only emit its design manifest.
3. Results are design parameters until actually executed; every manifest says
   so explicitly.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Protocol, runtime_checkable

from ops_eval.schemas import GOLD_GRADES
from ops_eval.store import OpsEvalStore, content_hash

DESIGN_PARAMETER_NOTE = (
    '本实验组为设计参数（样本规模、权重与阈值不是已验证结论）；'
    '只有注入真实客户端并执行冻结集后，结果才成为实测数据。'
)
NO_CAUSAL_CLAIM = (
    '外部效度只来自可观察的公开行为与已核验事实；'
    '本实验不做因果推断，也不证明未发布创意会带来增长。'
)


class ExperimentError(ValueError):
    """Invalid experiment definition (bad split, missing variable, ...)."""


class ExperimentLeakage(ExperimentError):
    """Raised when two supposedly isolated datasets share events or splits."""


class MissingClientError(ExperimentError):
    """Raised when an execution was requested without an injected client."""


@runtime_checkable
class CompletionClient(Protocol):
    """Minimal call shape; the project's provider bridge already satisfies it."""

    def complete(self, prompt: str, *, model: str, max_tokens: int,
                 event_id: str, session: str) -> Any:
        ...


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _case_dict(case: Any) -> dict[str, Any]:
    if hasattr(case, 'as_dict'):
        return dict(case.as_dict())
    if isinstance(case, dict):
        return dict(case)
    raise ExperimentError(f'无法识别的评测样本类型: {type(case)!r}')


@dataclass(frozen=True)
class FrozenDataset:
    """Immutable view of the cases an experiment is allowed to touch."""

    name: str
    split: str
    version: str
    cases: tuple[dict[str, Any], ...]
    case_hashes: tuple[str, ...]
    dataset_hash: str

    @classmethod
    def from_cases(
        cls,
        name: str,
        cases: list[Any] | tuple[Any, ...],
        *,
        split: str = 'development',
        version: str = 'v1',
        require_frozen: bool = False,
    ) -> 'FrozenDataset':
        if not cases:
            raise ExperimentError('冻结数据集不能为空')
        if require_frozen and split not in ('frozen_holdout', 'temporal_holdout'):
            raise ExperimentError(f'该实验必须使用冻结集，得到 split={split!r}')
        items = tuple(_case_dict(case) for case in cases)
        hashes = tuple(content_hash(item) for item in items)
        return cls(
            name=name, split=split, version=version, cases=items,
            case_hashes=hashes, dataset_hash=content_hash(
                {'name': name, 'split': split, 'version': version, 'hashes': hashes}),
        )

    def event_ids(self) -> frozenset[str]:
        return frozenset(str(c.get('event_id', '')) for c in self.cases if c.get('event_id'))

    def assert_isolated(self, other: 'FrozenDataset') -> None:
        """Judge and agent experiment sets must never share events or splits."""
        overlap = self.event_ids() & other.event_ids()
        if overlap:
            raise ExperimentLeakage(
                f'实验集事件重叠，违反 §13 隔离要求: {sorted(overlap)[:5]}')
        if self.split == other.split:
            raise ExperimentLeakage(
                f'实验集 split 相同 ({self.split})，无法保证裁判/agent 隔离')

    def as_dict(self) -> dict[str, Any]:
        return {
            'name': self.name, 'split': self.split, 'version': self.version,
            'n_cases': len(self.cases), 'case_hashes': list(self.case_hashes),
            'dataset_hash': self.dataset_hash,
            'event_ids': sorted(self.event_ids()),
        }


def is_gold(case: dict[str, Any]) -> bool:
    """Only G1..G3 may be counted as objective gold accuracy."""
    return str(case.get('evidence_grade') or case.get('grade') or '') in GOLD_GRADES


def experiment_run_id(prefix: str, group_id: str, dataset_hash: str,
                      config: dict[str, Any] | None = None) -> str:
    digest = content_hash({'dataset': dataset_hash, 'config': config or {}})
    return f'{prefix}:{group_id}:{digest[:16]}'


def record_run(store: OpsEvalStore | None, run_id: str, body: dict[str, Any],
               metrics: dict[str, Any] | None = None) -> bool:
    """Append a run + one row per metric; idempotent for identical content.

    Returns True when a new row was written, False when the identical run was
    already present.  Existing rows are never modified (append-only store).
    """
    if store is None:
        return False
    existing = store.rows('experiment_runs', where={'run_id': run_id})
    if any(row.get('body') == json.dumps(body, ensure_ascii=False, sort_keys=True,
                                         default=str) for row in existing):
        return False
    store.append('experiment_runs', run_id=run_id, body=body)
    for metric, value in (metrics or {}).items():
        # store.append requires body to be a JSON object/array; a scalar metric
        # is stored as {"value": ...} so no numeric result is silently dropped.
        payload = value if isinstance(value, (dict, list)) else {'value': value}
        store.append('experiment_metrics', run_id=run_id, metric=metric, body=payload)
    return True


def _response_text(response: Any) -> str:
    if isinstance(response, str):
        return response
    if isinstance(response, dict):
        for key in ('text', 'content', 'output', 'response', 'answer', 'verdict'):
            if key in response and response[key] is not None:
                value = response[key]
                if isinstance(value, list):
                    return ' '.join(_response_text(part) for part in value)
                return _response_text(value) if not isinstance(value, (int, float)) else str(value)
        return json.dumps(response, ensure_ascii=False, sort_keys=True, default=str)
    if isinstance(response, (list, tuple)):
        return ' '.join(_response_text(part) for part in response)
    return str(response)


def call_model(
    client: Any,
    prompt: str,
    *,
    model: str = 'beam-free',
    max_tokens: int = 512,
    event_id: str = '',
    session: str = '',
    **kwargs: Any,
) -> str:
    """Call an injected client and normalise its answer to text.

    Supports the project's ``ModelClient.complete`` contract, a ``generate`` /
    ``respond`` method, or a plain callable.  Failures propagate to the caller
    so experiments can count real model-call failures instead of hiding them.
    """
    if client is None:
        raise MissingClientError('实验未注入模型客户端；本层不保存任何密钥')
    if hasattr(client, 'complete') and callable(client.complete):
        response = client.complete(prompt, model=model, max_tokens=max_tokens,
                                   event_id=event_id, session=session, **kwargs)
    elif hasattr(client, 'generate') and callable(client.generate):
        response = client.generate(prompt, model=model, max_tokens=max_tokens, **kwargs)
    elif hasattr(client, 'respond') and callable(client.respond):
        response = client.respond(prompt, **kwargs)
    elif callable(client):
        try:
            response = client(prompt, model=model, max_tokens=max_tokens, **kwargs)
        except TypeError:
            response = client(prompt)
    else:
        raise ExperimentError(f'不支持的客户端类型: {type(client)!r}')
    return _response_text(response)


def parse_verdict(text: str) -> str:
    """Extract a structured verdict from a normalised model answer."""
    raw = (text or '').strip()
    lowered = raw.lower()
    if raw.startswith('{'):
        try:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                value = str(payload.get('verdict') or payload.get('result') or '').strip()
                if value:
                    lowered = value.lower()
        except (ValueError, TypeError):
            pass
    if any(token in lowered for token in ('abstain', 'abstention', '弃权', '无法裁决', '证据不足')):
        return 'abstain'
    if re.search(r'\b(tie|draw|equal)\b', lowered) or '平局' in raw or '等价' in raw:
        return 'tie'
    match = re.search(r'(?<![a-z])([ab])(?![a-z])', lowered)
    return match.group(1).upper() if match else 'invalid'


def flip_verdict(verdict: str) -> str:
    """Map a verdict to the swapped (B/A) presentation order."""
    return {'A': 'B', 'B': 'A', 'tie': 'tie', 'abstain': 'abstain',
            'invalid': 'invalid'}.get(verdict, 'invalid')


def utc_timestamp(value: str | None) -> float | None:
    """Parse an ISO timestamp for temporal-freeze comparisons (None if absent)."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None
