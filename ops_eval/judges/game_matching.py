"""Judge role: intelligence fact accuracy and game matching (情报事实与游戏匹配).

Duty: fact accuracy, game matching, intelligence differentiation, decision
value and clarity.  Player insight belongs to the community role; material
and growth dimensions are out of scope.  Knowledge boundary: GameKB and
PlatformKB.  Multiple model families may play this role.
"""
from __future__ import annotations

from typing import Any

from ._common import (
    Artifact, RoleDefinition, build_role_prompt, parse_role_response,
    weighted_score,
)

ROLE = RoleDefinition(
    name='game_matching',
    title='情报事实与游戏匹配评审',
    system_prompt=(
        '你是情报事实与游戏匹配评审员，只核对事实准确性、游戏对象与玩家场景的'
        '匹配、相对公开报道的差异化、对运营决策的价值以及表达清晰度。'
        '你只能依据给定材料与 GameKB/PlatformKB 边界内的规则，不引入外部猜测。'
        '逐字引文必须真的支持结论；数字、日期、游戏名、功能名逐一核对。'
        '把事实、推断和未知项分开；不得把媒体口径冒充玩家意见，不得奖励花哨标题。'
        '严格按 0-4 锚点打分并各给一句基于材料的理由；只输出职责内的五个维度。'
    ),
    knowledge_scopes=('GameKB', 'PlatformKB'),
    dimensions=('fact_accuracy', 'game_matching', 'intel_differentiation',
                'decision_value', 'clarity'),
    rubric_ids=('intelligence',),
    veto_codes=('major_factual_error', 'fabricated_info', 'fabricated_citation',
                'rule_violation'),
    artifact_types=('intelligence', 'full_pack'),
)


def build_prompt(artifact: Artifact, **kw: Any) -> tuple[str, dict[str, Any]]:
    return build_role_prompt(ROLE, artifact, **kw)


def parse_response(content: str, **kw: Any) -> Any:
    return parse_role_response(ROLE, content, **kw)


def score(content: str) -> float | None:
    v = parse_response(content)
    return weighted_score(v.scores, 'intelligence') if v.valid else None
