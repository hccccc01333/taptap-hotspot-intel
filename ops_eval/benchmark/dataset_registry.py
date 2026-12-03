"""Frozen, event-grouped dataset versions.

Split ratios (DESIGN PARAMETERS): development 20%, calibration 30%,
validation 20%, frozen_holdout 20%, temporal_holdout 10%.  ``live`` is an
append-only future pool and is not part of these ratios.

Invariants enforced here:

* the same ``event_id`` never appears in two splits;
* gold-grade cases are never contaminated by silver soft labels;
* a frozen version carries a content hash; experiments must reference it.
"""
from __future__ import annotations

import json
import math
import random
from datetime import datetime, timezone
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping

from ..schemas import GOLD_GRADES, SILVER_GRADES, SPLITS
from ..store import OpsEvalStore
from ._common import DESIGN_PARAMETER_NOTE, stable_hash
from .temporal_holdout import (KnowledgeVersion, event_capture_time,
                                select_temporal_events)

SPLIT_RATIOS: dict[str, float] = {
    'development': 0.2,
    'calibration': 0.3,
    'validation': 0.2,
    'frozen_holdout': 0.2,
    'temporal_holdout': 0.1,
}
if abs(sum(SPLIT_RATIOS.values()) - 1.0) > 1e-9:
    raise AssertionError('SPLIT_RATIOS 之和必须为 1')
if set(SPLIT_RATIOS) - set(SPLITS):
    raise AssertionError('SPLIT_RATIOS 含未知 split')


def allocate_counts(total: int, ratios: Mapping[str, float]) -> dict[str, int]:
    """Deterministic largest-remainder allocation of ``total`` items."""
    keys = list(ratios)
    raw = {k: total * float(ratios[k]) for k in keys}
    counts = {k: math.floor(raw[k]) for k in keys}
    remainder = total - sum(counts.values())
    order = sorted(keys, key=lambda k: (-(raw[k] - counts[k]), keys.index(k)))
    for key in order[:max(0, remainder)]:
        counts[key] += 1
    return counts


@dataclass(frozen=True)
class SplitPlan:
    seed: int
    ratios: dict[str, float]
    event_to_split: dict[str, str]
    split_counts: dict[str, int]
    temporal_event_ids: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            'seed': self.seed, 'ratios': dict(self.ratios),
            'event_to_split': dict(self.event_to_split),
            'split_counts': dict(self.split_counts),
            'temporal_event_ids': list(self.temporal_event_ids),
        }


def _case_dict(case: Any) -> dict[str, Any]:
    return case.as_dict() if hasattr(case, 'as_dict') else dict(case)


def assign_splits(cases: Iterable[Any], *, seed: int = 1,
                  ratios: Mapping[str, float] | None = None,
                  knowledge_version: KnowledgeVersion | None = None
                  ) -> tuple[list, SplitPlan]:
    """Assign whole events to splits; never split one event across splits."""
    ratios = dict(ratios or SPLIT_RATIOS)
    by_event: dict[str, list] = defaultdict(list)
    for case in cases:
        by_event[str(case.event_id)].append(case)
    events = sorted(by_event)

    temporal_ids: list[str] = []
    # Build one minimal event view per event from its cases' frozen times.
    event_views = []
    for event_id in events:
        first = by_event[event_id][0]
        event_views.append({
            'event_id': event_id,
            'captured_at': event_capture_time(first.inputs),
        })
    target = int(round(len(events) * ratios['temporal_holdout']))
    if knowledge_version is not None:
        # Strict: only events newer than the frozen knowledge cutoff qualify.
        temporal_ids = [str(e['event_id']) for e in
                        select_temporal_events(event_views, knowledge_version,
                                               target)]
    elif target > 0:
        # No version supplied: reserve the same proportion using the newest
        # frozen capture times (deterministic id tie-break).  This is a design
        # parameter, not a claim about a knowledge cutoff.
        from .temporal_holdout import parse_time
        ordered = sorted(event_views,
                         key=lambda e: (parse_time(e['captured_at'])
                                        if e.get('captured_at')
                                        else datetime.min.replace(tzinfo=timezone.utc),
                                        str(e['event_id'])))
        temporal_ids = [str(e['event_id']) for e in ordered[-target:]]

    plan: dict[str, str] = {eid: 'temporal_holdout' for eid in temporal_ids}
    remaining = [eid for eid in events if eid not in plan]
    rng = random.Random(seed)
    rng.shuffle(remaining)
    other_ratios = {k: v for k, v in ratios.items()
                    if k != 'temporal_holdout'}
    norm = sum(other_ratios.values()) or 1.0
    counts = allocate_counts(len(remaining),
                             {k: v / norm for k, v in other_ratios.items()})
    cursor = 0
    for split, count in counts.items():
        for event_id in remaining[cursor:cursor + count]:
            plan[event_id] = split
        cursor += count
    if cursor != len(remaining):
        raise AssertionError('事件分配到 split 时出现遗漏')

    assigned = [replace(case, split=plan[str(case.event_id)])
                for case in cases]
    split_counts = Counter(c.split for c in assigned)
    return assigned, SplitPlan(
        seed=seed, ratios=ratios, event_to_split=plan,
        split_counts={k: int(split_counts.get(k, 0)) for k in SPLITS},
        temporal_event_ids=tuple(temporal_ids),
    )


def assert_event_isolation(cases: Iterable[Any]) -> bool:
    """Raise if one event id appears in more than one split."""
    seen: dict[str, set[str]] = defaultdict(set)
    for case in cases:
        seen[str(case.event_id)].add(str(case.split))
    leaks = {e: sorted(s) for e, s in seen.items() if len(s) > 1}
    if leaks:
        raise ValueError(f'事件跨 split 泄漏: {leaks}')
    return True


def assert_no_silver_in_gold(cases: Iterable[Any]) -> bool:
    """Gold cases must not carry silver markers; silver must not claim gold."""
    for case in cases:
        grade = str(case.evidence_grade)
        inputs = case.inputs if hasattr(case, 'inputs') else {}
        expected = case.expected if hasattr(case, 'expected') else {}
        if grade in GOLD_GRADES:
            if grade in SILVER_GRADES:
                raise ValueError(f'银标等级混入金标: {case.case_id}')
            if inputs.get('soft_label') is True or inputs.get('grade_family') == 'silver':
                raise ValueError(f'金标案例带银标软标签: {case.case_id}')
            if expected.get('counts_as_gold_accuracy') is False:
                raise ValueError(f'金标案例声称为软标签: {case.case_id}')
        if grade in SILVER_GRADES and expected.get('counts_as_gold_accuracy') is True:
            raise ValueError(f'银标案例声称计入金标准确率: {case.case_id}')
    return True


@dataclass(frozen=True)
class DatasetVersion:
    version: str
    content_sha256: str
    seed: int
    ratios: dict[str, float]
    split_counts: dict[str, int]
    grade_counts: dict[str, int]
    event_count: int
    case_count: int
    schema: str = 'opseval-dataset-version-v1'
    design_note: str = DESIGN_PARAMETER_NOTE

    def as_dict(self) -> dict[str, Any]:
        return {
            'version': self.version, 'content_sha256': self.content_sha256,
            'seed': self.seed, 'ratios': dict(self.ratios),
            'split_counts': dict(self.split_counts),
            'grade_counts': dict(self.grade_counts),
            'event_count': self.event_count, 'case_count': self.case_count,
            'schema': self.schema, 'design_note': self.design_note,
        }


def dataset_hash(cases: Iterable[Any], *, version: str, seed: int,
                 ratios: Mapping[str, float]) -> str:
    payload = {
        'version': version, 'seed': seed, 'ratios': dict(ratios),
        'cases': sorted(
            (_case_dict(c) for c in cases),
            key=lambda d: str(d.get('case_id', ''))),
    }
    return stable_hash(payload)


def freeze_dataset(cases: Iterable[Any], *, version: str, seed: int = 1,
                   ratios: Mapping[str, float] | None = None,
                   knowledge_version: KnowledgeVersion | None = None,
                   store: OpsEvalStore | None = None,
                   do_split: bool = True) -> tuple[list, DatasetVersion]:
    """Validate, split, hash and (optionally) append a frozen dataset version."""
    cases = list(cases)
    if do_split:
        cases, plan = assign_splits(cases, seed=seed, ratios=ratios,
                                    knowledge_version=knowledge_version)
    else:
        plan = None
    assert_event_isolation(cases)
    assert_no_silver_in_gold(cases)
    ratios = dict(ratios or SPLIT_RATIOS)
    digest = dataset_hash(cases, version=version, seed=seed, ratios=ratios)
    split_counts = Counter(str(c.split) for c in cases)
    grade_counts = Counter(str(c.evidence_grade) for c in cases)
    manifest = DatasetVersion(
        version=version, content_sha256=digest, seed=seed, ratios=ratios,
        split_counts={k: int(split_counts.get(k, 0)) for k in SPLITS},
        grade_counts=dict(sorted(grade_counts.items())),
        event_count=len({str(c.event_id) for c in cases}),
        case_count=len(cases),
    )
    if store is not None:
        for case in cases:
            store.append('benchmark_cases',
                         case_id=case.case_id, event_id=case.event_id,
                         split=case.split, grade=case.evidence_grade,
                         version=version, body=_case_dict(case))
        store.append('benchmark_versions', version=version,
                     body={**manifest.as_dict(),
                           'split_plan': plan.as_dict() if plan else None})
    return cases, manifest


def load_frozen_version(store: OpsEvalStore, version: str) -> dict[str, Any]:
    """Load a frozen manifest and verify its case-level hash."""
    row = store.latest('benchmark_versions', 'version', version)
    if row is None:
        raise KeyError(f'未找到冻结版本: {version}')
    body = row['body']
    manifest = json.loads(body) if isinstance(body, str) else dict(body)
    case_rows = store.rows('benchmark_cases', where={'version': version})
    cases = [json.loads(r['body']) if isinstance(r['body'], str)
             else dict(r['body']) for r in case_rows]
    recomputed = dataset_hash(
        cases, version=str(manifest['version']), seed=int(manifest['seed']),
        ratios=dict(manifest['ratios']))
    if recomputed != manifest['content_sha256']:
        raise ValueError(f'冻结版本哈希不匹配: {version}')
    return manifest


def assert_frozen_reference(experiment: Mapping[str, Any],
                            manifest: Mapping[str, Any]) -> bool:
    """Frozen experiments must reference the exact dataset version hash."""
    if experiment.get('dataset_version') != manifest.get('version'):
        raise ValueError('冻结实验引用的数据集版本不一致')
    if experiment.get('dataset_hash') != manifest.get('content_sha256'):
        raise ValueError('冻结实验引用的数据集哈希不一致')
    return True


__all__ = ['SPLIT_RATIOS', 'allocate_counts', 'SplitPlan', 'assign_splits',
           'assert_event_isolation', 'assert_no_silver_in_gold',
           'DatasetVersion', 'dataset_hash', 'freeze_dataset',
           'load_frozen_version', 'assert_frozen_reference']
