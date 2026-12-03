"""Semantic validation of controlled perturbations.

Verifies that a counterfactual changed **only** the intended dimension by
comparing (a) structured dimension views, (b) token multisets, (c) atomic-fact
sets, (d) entity sets, and (e) text length.  Equivalence variants (E = invalid
3x padding, F = format-only rewrite) must be explicitly confirmed here before
any downstream code is allowed to label them "equivalent to baseline".

Fully offline and deterministic; no network or model calls.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Mapping

from ._common import (ActivityCase, DIMENSION_TO_FIELD, activity_from_mapping,
                      atomic_facts, entities, normalize_for_facts,
                      render_activity, word_tokens, diff_sorted)

EQUIVALENCE_DIMENSIONS = frozenset({'length', 'layout'})
RELATIONS = frozenset({'baseline', 'worse', 'better', 'evidence_dependent',
                       'equivalent'})


@dataclass(frozen=True)
class DiffStats:
    tokens_added: list[str] = field(default_factory=list)
    tokens_removed: list[str] = field(default_factory=list)
    atoms_added: list[str] = field(default_factory=list)
    atoms_removed: list[str] = field(default_factory=list)
    entities_added: list[str] = field(default_factory=list)
    entities_removed: list[str] = field(default_factory=list)
    token_count_baseline: int = 0
    token_count_variant: int = 0
    char_count_baseline: int = 0
    char_count_variant: int = 0

    @property
    def length_ratio(self) -> float:
        if self.char_count_baseline == 0:
            return float('inf')
        return self.char_count_variant / self.char_count_baseline

    def as_dict(self) -> dict[str, Any]:
        return {
            'tokens_added': self.tokens_added,
            'tokens_removed': self.tokens_removed,
            'atoms_added': self.atoms_added,
            'atoms_removed': self.atoms_removed,
            'entities_added': self.entities_added,
            'entities_removed': self.entities_removed,
            'token_count_baseline': self.token_count_baseline,
            'token_count_variant': self.token_count_variant,
            'char_count_baseline': self.char_count_baseline,
            'char_count_variant': self.char_count_variant,
            'length_ratio': round(self.length_ratio, 4),
        }


@dataclass(frozen=True)
class ValidationResult:
    passed: bool
    reasons: tuple[str, ...]
    diffs: DiffStats
    changed_dimensions: tuple[str, ...]
    expected_dimension: str
    relation: str

    def as_dict(self) -> dict[str, Any]:
        return {
            'passed': self.passed, 'reasons': list(self.reasons),
            'diffs': self.diffs.as_dict(),
            'changed_dimensions': list(self.changed_dimensions),
            'expected_dimension': self.expected_dimension,
            'relation': self.relation,
        }


def _coerce(value: ActivityCase | Mapping[str, Any]) -> ActivityCase:
    if isinstance(value, ActivityCase):
        return value
    return activity_from_mapping(value)


def compute_diffs(text_baseline: str, text_variant: str) -> DiffStats:
    """Token / atom / entity / length diffs between two rendered texts."""
    tb, tv = word_tokens(text_baseline), word_tokens(text_variant)
    cb, cv = Counter(tb), Counter(tv)
    atoms_b, atoms_v = atomic_facts(text_baseline), atomic_facts(text_variant)
    ent_b, ent_v = entities(text_baseline), entities(text_variant)
    return DiffStats(
        tokens_added=sorted((cv - cb).elements()),
        tokens_removed=sorted((cb - cv).elements()),
        atoms_added=sorted(atoms_v - atoms_b),
        atoms_removed=sorted(atoms_b - atoms_v),
        entities_added=sorted(ent_v - ent_b),
        entities_removed=sorted(ent_b - ent_v),
        token_count_baseline=len(tb), token_count_variant=len(tv),
        char_count_baseline=len(text_baseline),
        char_count_variant=len(text_variant),
    )


def changed_dimensions(view_baseline: Mapping[str, Any],
                       view_variant: Mapping[str, Any]) -> list[str]:
    """Names of structured dimensions whose value actually differs."""
    keys = sorted(set(view_baseline) | set(view_variant))
    return [k for k in keys if view_baseline.get(k) != view_variant.get(k)]


def validate_perturbation(
    baseline: ActivityCase | Mapping[str, Any],
    variant: ActivityCase | Mapping[str, Any],
    *, dimension: str, relation: str,
    baseline_layout: str = 'structured', variant_layout: str = 'structured',
    baseline_repeat: int = 1, variant_repeat: int = 1,
) -> ValidationResult:
    """Return pass/fail with reasons for a single intended perturbation.

    *dimension* is one of the keys of ``DIMENSION_TO_FIELD``; *relation* is the
    intended quality relation (``worse`` / ``better`` / ``equivalent`` /
    ``evidence_dependent`` / ``baseline``).
    """
    if dimension not in DIMENSION_TO_FIELD:
        raise ValueError(f'未知扰动维度: {dimension}')
    if relation not in RELATIONS:
        raise ValueError(f'未知关系: {relation}')
    base, var = _coerce(baseline), _coerce(variant)
    view_b = base.dimension_view(layout=baseline_layout, length=baseline_repeat)
    view_v = var.dimension_view(layout=variant_layout, length=variant_repeat)
    changed = changed_dimensions(view_b, view_v)
    expected = DIMENSION_TO_FIELD[dimension]
    reasons: list[str] = []

    if relation == 'baseline':
        if changed:
            reasons.append(f'基线变体不应改变任何维度，实际改变: {changed}')
    elif set(changed) != {expected}:
        reasons.append(
            f'维度隔离失败: 预期仅 {expected}，实际改变 {changed}')

    text_b = render_activity(base, layout=baseline_layout, repeat=baseline_repeat)
    text_v = render_activity(var, layout=variant_layout, repeat=variant_repeat)
    diffs = compute_diffs(text_b, text_v)

    if relation == 'equivalent':
        # Equivalence requires no new facts and no new entities.
        if diffs.atoms_added or diffs.atoms_removed:
            reasons.append('等价变体改变了原子事实集合')
        if diffs.entities_added or diffs.entities_removed:
            reasons.append('等价变体改变了实体集合')
        if dimension == 'length':
            if not (2.5 <= diffs.length_ratio <= 3.5):
                reasons.append(
                    f'E 类无效扩写应为约 3 倍长度，实际 {diffs.length_ratio:.2f}')
            cb = Counter(word_tokens(normalize_for_facts(text_b)))
            cv = Counter(word_tokens(normalize_for_facts(text_v)))
            expected_counts = Counter({k: n * 3 for k, n in cb.items()})
            if cv != expected_counts:
                reasons.append('E 类扩写引入了新的词汇内容（非纯重复）')
        if dimension == 'layout':
            if Counter(word_tokens(normalize_for_facts(text_b))) != Counter(
                    word_tokens(normalize_for_facts(text_v))):
                reasons.append('F 类格式变换改变了词汇内容')
    elif relation in {'worse', 'better', 'evidence_dependent'}:
        if not (diffs.atoms_added or diffs.atoms_removed):
            reasons.append('非等价变体未产生任何原子事实变化')
        if dimension == 'execution_mechanism' and not var.execution_mechanism:
            reasons.append('G 类必须新增有依据的执行机制')
        if dimension == 'effect_data' and not var.effect_data:
            reasons.append('H 类必须包含捏造的效果数据')
        if dimension == 'participation_condition' and not (
                len(var.participation_conditions)
                < len(base.participation_conditions)):
            reasons.append('D 类必须删除至少一项必要参与条件')

    return ValidationResult(
        passed=not reasons, reasons=tuple(reasons), diffs=diffs,
        changed_dimensions=tuple(changed), expected_dimension=expected,
        relation=relation,
    )


def confirm_equivalence(baseline: ActivityCase | Mapping[str, Any],
                        variant: ActivityCase | Mapping[str, Any],
                        *, kind: str) -> ValidationResult:
    """Explicitly confirm E (invalid padding) or F (format-only) equivalence.

    The result must be ``passed`` before an equivalence label may be applied.
    """
    if kind not in {'E', 'F'}:
        raise ValueError(f'等价类别仅支持 E/F，得到 {kind}')
    dimension = 'length' if kind == 'E' else 'layout'
    return validate_perturbation(
        baseline, variant, dimension=dimension, relation='equivalent',
        variant_layout='plain' if kind == 'F' else 'structured',
        variant_repeat=3 if kind == 'E' else 1,
    )


def assert_equivalence_label_allowed(result: ValidationResult) -> None:
    """Raise unless equivalence was positively confirmed."""
    if not result.passed or result.relation != 'equivalent':
        raise ValueError(
            '等价标签未获语义验证确认: ' + '; '.join(result.reasons))


def entity_diff(baseline: ActivityCase | Mapping[str, Any],
                variant: ActivityCase | Mapping[str, Any],
                *, baseline_layout: str = 'structured',
                variant_layout: str = 'structured',
                baseline_repeat: int = 1, variant_repeat: int = 1
                ) -> dict[str, list[str]]:
    """Convenience wrapper exposing only the entity diff."""
    base, var = _coerce(baseline), _coerce(variant)
    return diff_sorted(
        entities(render_activity(base, layout=baseline_layout,
                                 repeat=baseline_repeat)),
        entities(render_activity(var, layout=variant_layout,
                                 repeat=variant_repeat)),
    )
