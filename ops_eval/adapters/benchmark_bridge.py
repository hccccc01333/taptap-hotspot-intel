# -*- coding: utf-8 -*-
"""Bridge between adapter Artifacts and frozen BenchmarkCase objects.

The bridge only reads JSON files / the OpsEvalStore.  It never writes to
production delivery paths and never mutates a case in place.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from ops_eval.schemas import Artifact, BenchmarkCase
from ops_eval.store import OpsEvalStore, content_hash

SCHEMA = 'opseval-benchmark-bridge-v0.1'


def case_to_artifact(case: BenchmarkCase | Mapping[str, Any],
                     *, artifact_type: str = 'intelligence') -> Artifact:
    data = case.as_dict() if hasattr(case, 'as_dict') else dict(case)
    inputs = data.get('inputs') or {}
    content = inputs.get('content') or inputs.get('text') or json.dumps(
        inputs, ensure_ascii=False, sort_keys=True, default=str)
    if not isinstance(content, str):
        content = json.dumps(content, ensure_ascii=False, sort_keys=True, default=str)
    artifact_id = f'bench:{data.get("case_id", "unknown")}:{content_hash(content)[:12]}'
    return Artifact(
        artifact_id=artifact_id, event_id=str(data.get('event_id', '')),
        content=content, artifact_type=artifact_type,
        generator_model=str(inputs.get('generator_model') or ''),
        source_sha256=str(data.get('content_sha256') or ''),
        metadata={'task_type': data.get('task_type'), 'grade': data.get('evidence_grade'),
                  'split': data.get('split'), 'version': data.get('version'),
                  'adapter': 'benchmark_bridge'})


def artifact_to_case(
    artifact: Artifact,
    expected: Mapping[str, Any],
    *,
    task_type: str = 'pointwise',
    evidence_grade: str = 'G2',
    split: str = 'development',
    perturbations: Sequence[str] = (),
) -> BenchmarkCase:
    return BenchmarkCase(
        case_id=f'case:{artifact.artifact_id}',
        event_id=artifact.event_id,
        task_type=task_type,
        evidence_grade=evidence_grade,
        inputs={'content': artifact.content, 'artifact_id': artifact.artifact_id,
                'source_sha256': artifact.source_sha256},
        expected=dict(expected),
        perturbations=tuple(perturbations),
        split=split,
        version=str(artifact.metadata.get('version') or 'v1'),
        content_sha256=content_hash(artifact.content),
    )


def load_cases_from_store(store: OpsEvalStore, *, split: str | None = None,
                          grade: str | None = None) -> list[BenchmarkCase]:
    """Read-only: materialise BenchmarkCases stored in benchmark_cases."""
    where: dict[str, Any] = {}
    if split:
        where['split'] = split
    if grade:
        where['grade'] = grade
    cases: list[BenchmarkCase] = []
    for row in store.rows('benchmark_cases', where=where):
        try:
            body = json.loads(row['body'])
        except (ValueError, TypeError):
            continue
        cases.append(BenchmarkCase(**{k: v for k, v in body.items()
                                      if k in BenchmarkCase.__dataclass_fields__}))
    return cases


def load_cases_from_json(path: str | Path) -> list[BenchmarkCase]:
    with Path(path).open('r', encoding='utf-8') as handle:
        payload = json.load(handle)
    rows = payload.get('cases') if isinstance(payload, dict) else payload
    return [BenchmarkCase(**{k: v for k, v in dict(row).items()
                             if k in BenchmarkCase.__dataclass_fields__}) for row in rows or []]


def artifacts_from_deliveries(adapters: Iterable[Any], *,
                              include_full_pack: bool = True) -> list[Artifact]:
    out: list[Artifact] = []
    for adapter in adapters:
        if hasattr(adapter, 'snapshot'):
            result = adapter.snapshot()
        elif callable(adapter):
            result = adapter()
        else:
            raise TypeError(f'不支持的 delivery adapter: {type(adapter)!r}')
        for artifact in result or []:
            if artifact.artifact_type == 'full_pack' and not include_full_pack:
                continue
            out.append(artifact)
    return out


def snapshot_fingerprint(artifacts: Sequence[Artifact]) -> str:
    return content_hash([{
        'artifact_id': a.artifact_id, 'event_id': a.event_id,
        'content_sha256': content_hash(a.content), 'source_sha256': a.source_sha256,
    } for a in artifacts])
