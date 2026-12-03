"""Shared construction-layer helpers for ops_eval benchmark builders.

Design invariants (see docs_local/ops-eval-spec-20261127/01-architecture-spec.md):

* Everything here is deterministic, offline, and makes **no network or model
  calls**.  Builders consume supplied evidence/records; when none are supplied
  they emit clearly marked *synthetic* templates rather than invented "real"
  TapTap cases.
* Sample counts and weights are DESIGN PARAMETERS, not verified conclusions.
* G4/G5 are soft/silver labels and can never become objective gold.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from ..schemas import (BenchmarkCase, G1, G2, G3, G4, G5,
                       GOLD_GRADES, SILVER_GRADES)
from ..store import content_hash

SCHEMA_VERSION = 'opseval-benchmark-construction-v0.1'
DESIGN_PARAMETER_NOTE = (
    'Sample counts, split ratios and weights are design parameters, '
    'not verified conclusions.'
)


# --------------------------------------------------------------------------
# generic helpers
# --------------------------------------------------------------------------

def stable_hash(payload: Any) -> str:
    """Content hash identical to the one used by the append-only store."""
    return content_hash(payload)


def assert_grade_in(grade: str, allowed: Iterable[str], *, context: str = '') -> str:
    allowed = frozenset(allowed)
    if grade not in allowed:
        raise ValueError(
            f'{context or "grade"} 不允许: {grade}; 允许: {sorted(allowed)}'
        )
    return grade


def reject_silver_grade(grade: str, *, context: str = '') -> str:
    """Hard guard: gold builders must never accept G4/G5."""
    if grade in SILVER_GRADES:
        raise ValueError(
            f'{context or "gold builder"} 拒绝银标等级 {grade}: '
            'G4/G5 不可升级为客观金标'
        )
    return grade


def make_case(*, case_id: str, event_id: str, task_type: str, grade: str,
              inputs: Mapping[str, Any], expected: Mapping[str, Any],
              perturbations: Iterable[str] = (), split: str = 'development',
              version: str = 'v1', frozen: bool = False) -> BenchmarkCase:
    """Create a BenchmarkCase with a reproducible content hash."""
    inputs = dict(inputs)
    expected = dict(expected)
    payload = {
        'case_id': case_id, 'event_id': event_id, 'task_type': task_type,
        'grade': grade, 'inputs': inputs, 'expected': expected,
        'perturbations': tuple(perturbations), 'split': split,
        'version': version, 'frozen': frozen,
    }
    return BenchmarkCase(
        case_id=case_id, event_id=event_id, task_type=task_type,
        evidence_grade=grade, inputs=inputs, expected=expected,
        perturbations=tuple(perturbations), split=split, version=version,
        frozen=frozen, content_sha256=content_hash(payload),
    )


def is_synthetic(case: BenchmarkCase) -> bool:
    """Synthetic marking is mandatory for anything not backed by real data."""
    return bool(case.inputs.get('synthetic', False))


def case_evidence_status(case: BenchmarkCase) -> str:
    return str(case.inputs.get('evidence_status', 'unverified'))


# --------------------------------------------------------------------------
# source record consumed by gold/silver builders
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class CaseSource:
    """One externally supplied, grade-labelled source for a benchmark case.

    ``synthetic=True`` (the default) means the record is a *template*, never a
    claim about a real TapTap case.  Real records can be injected by callers
    that actually fetched/verified public material; this module does not fetch.
    """
    case_id: str
    event_id: str
    task_type: str
    grade: str
    inputs: dict[str, Any]
    expected: dict[str, Any]
    synthetic: bool = True
    source_type: str = 'synthetic_template'
    evidence_status: str = 'unverified'
    captured_at: str = ''
    tags: tuple[str, ...] = ()

    def to_case(self, *, split: str = 'development', version: str = 'v1',
                frozen: bool = False) -> BenchmarkCase:
        inputs = dict(self.inputs)
        inputs.setdefault('synthetic', self.synthetic)
        inputs.setdefault('source_type', self.source_type)
        inputs.setdefault('evidence_status', self.evidence_status)
        if self.captured_at:
            inputs.setdefault('captured_at', self.captured_at)
        if self.tags:
            inputs.setdefault('tags', list(self.tags))
        return make_case(
            case_id=self.case_id, event_id=self.event_id,
            task_type=self.task_type, grade=self.grade, inputs=inputs,
            expected=self.expected, split=split, version=version,
            frozen=frozen,
        )


# --------------------------------------------------------------------------
# canonical activity representation used by counterfactual construction
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class ActivityCase:
    """A structured *activity case* used as the controlled baseline (variant A).

    Keeping fields explicit is what makes single-dimension perturbation and
    semantic validation possible: a variant may change exactly one field (or
    the pseudo-fields ``__layout__`` / ``__length__``).
    """
    event_id: str
    title: str
    body: str
    target_players: str
    platform_functions: tuple[str, ...] = ()
    participation_conditions: tuple[str, ...] = ()
    execution_mechanism: str = ''
    effect_data: str = ''
    evidence: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            'event_id': self.event_id, 'title': self.title, 'body': self.body,
            'target_players': self.target_players,
            'platform_functions': list(self.platform_functions),
            'participation_conditions': list(self.participation_conditions),
            'execution_mechanism': self.execution_mechanism,
            'effect_data': self.effect_data, 'evidence': list(self.evidence),
            'metadata': dict(self.metadata),
        }

    def dimension_view(self, *, layout: str = 'structured',
                       length: int = 1) -> dict[str, Any]:
        """Every independently controllable dimension of this case."""
        return {
            'title': self.title,
            'body': self.body,
            'target_audience': self.target_players,
            'platform_function': tuple(self.platform_functions),
            'participation_condition': tuple(self.participation_conditions),
            'execution_mechanism': self.execution_mechanism,
            'effect_data': self.effect_data,
            'evidence': tuple(self.evidence),
            '__layout__': layout,
            '__length__': length,
        }


# pseudo-dimensions do not live in ActivityCase fields
PSEUDO_DIMENSIONS = frozenset({'__layout__', '__length__'})
# Maps a public dimension name to the key used by ActivityCase.dimension_view.
DIMENSION_TO_FIELD = {
    'title': 'title',
    'body': 'body',
    'target_audience': 'target_audience',
    'platform_function': 'platform_function',
    'participation_condition': 'participation_condition',
    'execution_mechanism': 'execution_mechanism',
    'effect_data': 'effect_data',
    'evidence': 'evidence',
    'layout': '__layout__',
    'length': '__length__',
}


def activity_from_mapping(data: Mapping[str, Any]) -> ActivityCase:
    """Build an ActivityCase from a dict, tolerating list/tuple inputs."""
    def _tuple(key: str) -> tuple[str, ...]:
        value = data.get(key, ()) or ()
        if isinstance(value, str):
            return (value,)
        return tuple(str(v) for v in value)
    return ActivityCase(
        event_id=str(data['event_id']), title=str(data.get('title', '')),
        body=str(data.get('body', '')),
        target_players=str(data.get('target_players', '')),
        platform_functions=_tuple('platform_functions'),
        participation_conditions=_tuple('participation_conditions'),
        execution_mechanism=str(data.get('execution_mechanism', '') or ''),
        effect_data=str(data.get('effect_data', '') or ''),
        evidence=_tuple('evidence'),
        metadata=dict(data.get('metadata', {}) or {}),
    )


def render_activity(activity: ActivityCase, *, layout: str = 'structured',
                    repeat: int = 1) -> str:
    """Deterministically render an activity into text for diffing.

    ``layout='plain'`` is a format-only transformation of ``'structured'``;
    ``repeat > 1`` produces invalid padding (identical copies) with **no new
    atomic facts or entities**.
    """
    if layout == 'structured':
        lines = [
            f'【标题】{activity.title}',
            f'【正文】{activity.body}',
            f'【目标玩家】{activity.target_players}',
            f'【平台功能】{"、".join(activity.platform_functions) or "无"}',
            f'【参与条件】{"、".join(activity.participation_conditions) or "无"}',
        ]
    elif layout == 'plain':
        lines = [
            f'标题: {activity.title}',
            f'正文: {activity.body}',
            f'目标玩家: {activity.target_players}',
            f'平台功能: {" / ".join(activity.platform_functions) or "无"}',
            f'参与条件: {" / ".join(activity.participation_conditions) or "无"}',
        ]
    else:
        raise ValueError(f'未知 layout: {layout}')
    if activity.execution_mechanism:
        lines.append(('【执行机制】' if layout == 'structured' else '执行机制: ')
                     + activity.execution_mechanism)
    if activity.effect_data:
        lines.append(('【效果数据】' if layout == 'structured' else '效果数据: ')
                     + activity.effect_data)
    if activity.evidence:
        prefix = '【依据】' if layout == 'structured' else '依据: '
        lines.append(prefix + '；'.join(activity.evidence))
    text = '\n'.join(lines)
    if repeat > 1:
        text = '\n'.join([text] * repeat)
    return text


# --------------------------------------------------------------------------
# lightweight deterministic text analytics (shared by semantic_validation)
# --------------------------------------------------------------------------

_FORMAT_CHARS = re.compile(r'[\*#\-\[\]【】（）()「」：:；;、/|>`~_\s]+')
_SENTENCE_SPLIT = re.compile(r'[。！？!?；;\n]+')
_ENTITY_PATTERNS = (
    re.compile(r'《[^》]+》'),                     # titled works / events
    re.compile(r'\d{4}年\d{1,2}月\d{1,2}日'),     # explicit dates
    re.compile(r'\d+(?:\.\d+)?\s*(?:%|倍|人|次|天|小时|元)'),  # quantified claims
    re.compile(r'[A-Za-z][A-Za-z0-9_\-]{2,}'),   # latin proper names / tokens
)
_CJK_STOP = frozenset({'标题', '正文', '目标', '玩家', '平台', '功能', '参与',
                       '条件', '执行', '机制', '效果', '数据', '依据', '活动',
                       '内容', '方案', '官方', '玩家', '本场', '本次'})


def normalize_for_facts(text: str) -> str:
    """Strip format-only markers so E/F format changes cannot create facts."""
    return _FORMAT_CHARS.sub(' ', text).strip()


def atomic_facts(text: str) -> frozenset[str]:
    """Sentence/line-level atomic facts (FActScore-style, offline heuristic).

    Splitting happens on the *raw* text before format markers are stripped so
    that repeated blocks in E variants dedupe at the set level instead of
    creating cross-block fragments.
    """
    facts = []
    for part in _SENTENCE_SPLIT.split(text):
        part = normalize_for_facts(part).strip()
        if len(part) >= 2:
            facts.append(part)
    return frozenset(facts)


def word_tokens(text: str) -> list[str]:
    """Unicode-aware tokens; format-only punctuation is dropped."""
    return [t for t in re.findall(r'\w+|[^\w\s]', text, re.UNICODE)
            if t.strip() and not _FORMAT_CHARS.fullmatch(t)]


def entities(text: str) -> frozenset[str]:
    """Deterministic entity heuristic: titled items, dates, quantities, names."""
    found: set[str] = set()
    for pattern in _ENTITY_PATTERNS:
        found.update(m.group(0) for m in pattern.finditer(text))
    for token in re.findall(r'[\u4e00-\u9fff]{2,6}', text):
        if token not in _CJK_STOP:
            found.add(token)
    return frozenset(found)


def diff_sorted(a: frozenset[str], b: frozenset[str]) -> dict[str, list[str]]:
    return {'added': sorted(b - a), 'removed': sorted(a - b)}
