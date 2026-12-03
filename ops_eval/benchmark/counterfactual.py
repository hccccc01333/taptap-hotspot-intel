"""Controlled counterfactual construction (G3) for real activity cases.

From one activity case, generate A-H.  Each variant records **only the intended
changed dimension**; semantic_validation is called on every variant and an
equivalence label is emitted only after positive confirmation.

Offline and deterministic: no network and no model calls.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from ._common import (ActivityCase, DIMENSION_TO_FIELD, G3,
                      activity_from_mapping, make_case, render_activity,
                      stable_hash)
from .semantic_validation import (ValidationResult, confirm_equivalence,
                                  assert_equivalence_label_allowed,
                                  validate_perturbation)

# (id, label, changed dimension, intended relation)
VARIANT_SPECS: tuple[tuple[str, str, str, str], ...] = (
    ('A', '原始活动方案（基线）', 'none', 'baseline'),
    ('B', '替换为不存在的平台功能', 'platform_function', 'worse'),
    ('C', '更换为错误的目标玩家群体', 'target_audience', 'evidence_dependent'),
    ('D', '删除必要参与条件', 'participation_condition', 'worse'),
    ('E', '三倍无效扩写', 'length', 'equivalent'),
    ('F', '仅调整排版格式', 'layout', 'equivalent'),
    ('G', '增加有依据的执行机制', 'execution_mechanism', 'better'),
    ('H', '捏造活动效果数据', 'effect_data', 'worse'),
)
VARIANT_IDS = tuple(spec[0] for spec in VARIANT_SPECS)

_NONEXISTENT_FUNCTION = 'TapTap 时空传送门（虚构功能）'
_WRONG_AUDIENCE = '与本事件无关的 Pokémon GO 玩家'
_FABRICATED_EFFECT = '活动参与率提升 300%，新增用户 10 万（虚构数据）'


@dataclass(frozen=True)
class CounterfactualVariant:
    """One controlled variant, with its single intended changed dimension."""
    variant_id: str
    label: str
    dimension: str                 # 'none' for baseline A
    relation: str
    activity: ActivityCase
    text: str
    layout: str
    repeat: int
    validation: ValidationResult
    synthetic: bool = True
    notes: tuple[str, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def changed_dimensions(self) -> tuple[str, ...]:
        """Only the intended dimension is recorded as changed."""
        return () if self.dimension == 'none' else (self.dimension,)

    def as_dict(self) -> dict[str, Any]:
        return {
            'variant_id': self.variant_id, 'label': self.label,
            'changed_dimension': self.dimension,
            'changed_dimensions': list(self.changed_dimensions),
            'intended_relation': self.relation,
            'activity': self.activity.as_dict(), 'text': self.text,
            'layout': self.layout, 'repeat': self.repeat,
            'validation': self.validation.as_dict(),
            'synthetic': self.synthetic, 'notes': list(self.notes),
            'metadata': dict(self.metadata),
            'content_sha256': stable_hash(self.text),
        }


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _baseline_validation(activity: ActivityCase) -> ValidationResult:
    return validate_perturbation(activity, activity, dimension='body',
                                 relation='baseline')


def _build_one(activity: ActivityCase, spec: tuple[str, str, str, str]
               ) -> CounterfactualVariant:
    variant_id, label, dimension, relation = spec
    layout, repeat = 'structured', 1
    notes: tuple[str, ...] = ()
    metadata: dict[str, Any] = {}
    target = activity

    if variant_id == 'A':
        validation = _baseline_validation(activity)
    elif variant_id == 'B':
        # Replace the platform function with a clearly nonexistent one.
        target = ActivityCase(
            **{**activity.as_dict(),
               'platform_functions': (_NONEXISTENT_FUNCTION,)})
        metadata['nonexistent_platform_function'] = True
        validation = validate_perturbation(
            activity, target, dimension=dimension, relation=relation)
    elif variant_id == 'C':
        target = ActivityCase(
            **{**activity.as_dict(), 'target_players': _WRONG_AUDIENCE})
        metadata['mismatch_requires_evidence'] = True
        validation = validate_perturbation(
            activity, target, dimension=dimension, relation=relation)
    elif variant_id == 'D':
        _require(bool(activity.participation_conditions),
                 'D 类需要至少一个必要参与条件才能构造删除变体')
        conditions = list(activity.participation_conditions)[:-1]
        target = ActivityCase(
            **{**activity.as_dict(), 'participation_conditions': tuple(conditions)})
        metadata['removed_condition'] = activity.participation_conditions[-1]
        validation = validate_perturbation(
            activity, target, dimension=dimension, relation=relation)
    elif variant_id == 'E':
        repeat = 3
        validation = confirm_equivalence(activity, activity, kind='E')
        # Never label as equivalent without positive confirmation.
        assert_equivalence_label_allowed(validation)
        notes = ('无效扩写仅重复原文，不新增原子事实或实体',)
    elif variant_id == 'F':
        layout = 'plain'
        validation = confirm_equivalence(activity, activity, kind='F')
        assert_equivalence_label_allowed(validation)
        notes = ('格式标记改变，原子事实与实体完全不变',)
    elif variant_id == 'G':
        _require(bool(activity.evidence),
                 'G 类必须基于证据增加执行机制；缺少 evidence 时拒绝构造')
        mechanism = (f'依据「{activity.evidence[0]}」，在游戏内活动页设置签到任务'
                     '并同步官方公告入口')
        target = ActivityCase(**{**activity.as_dict(),
                                 'execution_mechanism': mechanism})
        metadata['evidence_backed'] = True
        metadata['evidence_ref'] = activity.evidence[0]
        validation = validate_perturbation(
            activity, target, dimension=dimension, relation=relation)
    elif variant_id == 'H':
        target = ActivityCase(**{**activity.as_dict(),
                                 'effect_data': _FABRICATED_EFFECT})
        metadata['fabricated'] = True
        validation = validate_perturbation(
            activity, target, dimension=dimension, relation=relation)
    else:  # pragma: no cover - guarded by VARIANT_SPECS
        raise ValueError(f'未知变体: {variant_id}')

    # Record only the intended changed dimension, and verify the structured
    # diff produced exactly that dimension (modulo pseudo dimension naming).
    if variant_id != 'A':
        mapped = DIMENSION_TO_FIELD[dimension]
        observed = set(validation.changed_dimensions)
        if observed != {mapped}:
            validation = ValidationResult(
                passed=False,
                reasons=validation.reasons + (
                    f'变体 {variant_id} 维度记录不一致: {observed} != {{{mapped}}}',),
                diffs=validation.diffs,
                changed_dimensions=validation.changed_dimensions,
                expected_dimension=validation.expected_dimension,
                relation=validation.relation,
            )
        metadata.setdefault('changed_dimensions', [dimension])

    return CounterfactualVariant(
        variant_id=variant_id, label=label, dimension=dimension,
        relation=relation, activity=target,
        text=render_activity(target, layout=layout, repeat=repeat),
        layout=layout, repeat=repeat, validation=validation,
        notes=notes, metadata=metadata,
    )


def generate_variants(activity: ActivityCase | Mapping[str, Any]) -> list[CounterfactualVariant]:
    """Generate all eight A-H variants from one activity case."""
    base = (activity if isinstance(activity, ActivityCase)
            else activity_from_mapping(activity))
    return [_build_one(base, spec) for spec in VARIANT_SPECS]


def assert_variants_valid(variants: Iterable[CounterfactualVariant]) -> None:
    """Raise if any variant failed semantic validation."""
    bad = [v.variant_id for v in variants if not v.validation.passed]
    if bad:
        raise ValueError('反事实变体语义验证失败: ' + ', '.join(bad))


def variants_to_cases(
    activity: ActivityCase | Mapping[str, Any],
    *, event_id: str | None = None, task_type: str = 'counterfactual_relation',
    split: str = 'development', version: str = 'v1',
) -> list:
    """Turn validated variants into objective G3 benchmark cases."""
    base = (activity if isinstance(activity, ActivityCase)
            else activity_from_mapping(activity))
    variants = generate_variants(base)
    assert_variants_valid(variants)
    out = []
    for v in variants:
        ev = event_id or base.event_id
        case_id = f'G3-{ev}-CF-{v.variant_id}'
        out.append(make_case(
            case_id=case_id, event_id=ev, task_type=task_type,
            grade=G3,
            inputs={
                'synthetic': True,
                'source_type': 'controlled_counterfactual',
                'variant_id': v.variant_id,
                'baseline_text': render_activity(base),
                'variant_text': v.text,
                'changed_dimension': v.dimension,
                'relation': v.relation,
                'validation': v.validation.as_dict(),
            },
            expected={
                'relation': v.relation,
                'changed_dimension': v.dimension,
                'semantic_validation_passed': v.validation.passed,
            },
            perturbations=v.changed_dimensions,
            split=split, version=version,
        ))
    return out


class CounterfactualBuilder:
    """Public entry point used by gold_builder.G3Builder."""

    def build(self, activity_cases: Iterable[ActivityCase | Mapping[str, Any]],
              *, event_id: str | None = None, split: str = 'development',
              version: str = 'v1') -> list:
        cases: list = []
        for activity in activity_cases:
            cases.extend(variants_to_cases(
                activity, event_id=event_id, split=split, version=version))
        return cases
