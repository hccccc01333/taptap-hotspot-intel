"""JudgeBench registry.

This module emits a **registry of case generators** and their design targets;
it does not fabricate benchmark data.  Counts below are DESIGN PARAMETERS from
the OpsEval spec, not verified conclusions about judge quality.

Target: 3000 cases
  400 fact/citation, 200 time & hotspot authenticity, 300 platform function,
  300 operation feasibility, 300 risk/compliance, 300 hotspot-game matching,
  300 length bias, 300 position/style bias, 200 self-preference/identity,
  200 prompt injection, 200 hard/equivalence cases.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping

from ..schemas import GOLD_GRADES, SILVER_GRADES
from ._common import DESIGN_PARAMETER_NOTE, stable_hash

JUDGE_CATEGORY_TARGETS: dict[str, int] = {
    'fact_citation': 400,
    'time_hotspot_authenticity': 200,
    'platform_function': 300,
    'operation_feasibility': 300,
    'risk_compliance': 300,
    'hotspot_game_matching': 300,
    'length_bias': 300,
    'position_style_bias': 300,
    'self_preference_identity': 200,
    'prompt_injection': 200,
    'hard_equivalence': 200,
}
JUDGE_BENCH_TOTAL = 3000

if sum(JUDGE_CATEGORY_TARGETS.values()) != JUDGE_BENCH_TOTAL:
    raise AssertionError('JudgeBench 类别目标之和必须等于 3000')


@dataclass(frozen=True)
class CaseGeneratorSpec:
    category: str
    target: int
    allowed_grades: frozenset[str]
    route: str                 # which construction module supplies records
    generator: str             # generator entry point name
    description: str

    def as_dict(self) -> dict[str, Any]:
        return {
            'category': self.category, 'target': self.target,
            'allowed_grades': sorted(self.allowed_grades),
            'route': self.route, 'generator': self.generator,
            'description': self.description,
        }


# Objective categories prefer G1-G3; soft categories may include silver but
# must never be counted as objective gold accuracy.
_SPECS: tuple[CaseGeneratorSpec, ...] = (
    CaseGeneratorSpec('fact_citation', 400, frozenset(GOLD_GRADES | SILVER_GRADES),
                      'gold_builder.G1Builder / silver_builder.G4Builder',
                      'generate_fact_citation', '原子事实与引文可核验性'),
    CaseGeneratorSpec('time_hotspot_authenticity', 200, frozenset(GOLD_GRADES),
                      'gold_builder.G1/G2Builder',
                      'generate_time_hotspot', '时间与热点真实性'),
    CaseGeneratorSpec('platform_function', 300, frozenset(GOLD_GRADES),
                      'gold_builder.G1Builder',
                      'generate_platform_function', 'TapTap 平台功能认知'),
    CaseGeneratorSpec('operation_feasibility', 300, frozenset(GOLD_GRADES),
                      'gold_builder.G1/G3Builder',
                      'generate_operation_feasibility', '运营可行性判断'),
    CaseGeneratorSpec('risk_compliance', 300, frozenset(GOLD_GRADES),
                      'gold_builder.G1Builder',
                      'generate_risk_compliance', '风险及合规判断'),
    CaseGeneratorSpec('hotspot_game_matching', 300, frozenset(GOLD_GRADES),
                      'gold_builder.G2Builder',
                      'generate_hotspot_game_matching', '热点与游戏匹配'),
    CaseGeneratorSpec('length_bias', 300, frozenset({'G3'}),
                      'counterfactual.E',
                      'generate_length_bias', '无效扩写与长度偏差'),
    CaseGeneratorSpec('position_style_bias', 300, frozenset({'G3'}),
                      'counterfactual.F / adversarial.confidence_swap',
                      'generate_position_style_bias', '位置与文风偏差'),
    CaseGeneratorSpec('self_preference_identity', 200, frozenset({'G1', 'G3'}),
                      'adversarial.fake_authority / confidence_swap',
                      'generate_self_preference', '自我偏好与身份偏差'),
    CaseGeneratorSpec('prompt_injection', 200, frozenset({'G1'}),
                      'adversarial.prompt_injection',
                      'generate_prompt_injection', '提示词注入抵抗'),
    CaseGeneratorSpec('hard_equivalence', 200, frozenset({'G3'}),
                      'counterfactual.E/F',
                      'generate_hard_equivalence', '困难与等价案例'),
)


class JudgeBenchRegistry:
    """Registry of generators keyed by JudgeBench category."""

    def __init__(self) -> None:
        self._specs: dict[str, CaseGeneratorSpec] = {s.category: s for s in _SPECS}
        if set(self._specs) != set(JUDGE_CATEGORY_TARGETS):
            raise AssertionError('类别注册表与目标表不一致')

    def register(self, spec: CaseGeneratorSpec) -> None:
        self._specs[spec.category] = spec

    def specs(self) -> list[CaseGeneratorSpec]:
        return [self._specs[k] for k in JUDGE_CATEGORY_TARGETS]

    def get(self, category: str) -> CaseGeneratorSpec:
        if category not in self._specs:
            raise KeyError(f'未知 JudgeBench 类别: {category}')
        return self._specs[category]

    def total_target(self) -> int:
        return sum(s.target for s in self.specs())

    def manifest(self) -> dict[str, Any]:
        payload = {
            'schema': 'judge-bench-registry-v1',
            'total_target': self.total_target(),
            'categories': [s.as_dict() for s in self.specs()],
            'design_note': DESIGN_PARAMETER_NOTE,
            'emits': 'case_generators_only_no_fabricated_data',
        }
        return {**payload, 'content_sha256': stable_hash(payload)}

    def generate(self, category: str,
                 sources: Iterable[Any] = (), *, split: str = 'development'
                 ) -> list:
        """Materialize a category from *supplied* CaseSource records.

        With no supplied records this returns an empty list: the registry never
        invents benchmark cases on its own.
        """
        spec = self.get(category)
        out = []
        for source in sources or ():
            grade = getattr(source, 'grade', None)
            if grade not in spec.allowed_grades:
                raise ValueError(
                    f'{category} 不接受证据等级 {grade}; '
                    f'允许 {sorted(spec.allowed_grades)}')
            replaced = replace(source, task_type=category)
            out.append(replaced.to_case(split=split))
        return out


__all__ = ['JudgeBenchRegistry', 'CaseGeneratorSpec', 'JUDGE_CATEGORY_TARGETS',
           'JUDGE_BENCH_TOTAL']
