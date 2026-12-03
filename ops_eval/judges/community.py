"""Judge role: community/player perspective (社区玩家视角).

Duty: player insight (intelligence), player appeal (material) and
participation (growth).  Knowledge boundary: AudienceKB and ContentKB.
This role is the only one that scores player-facing signal across artifacts;
it does not score fact accuracy, usability or growth logic.
"""
from __future__ import annotations

from typing import Any

from ._common import (
    Artifact, RoleDefinition, build_role_prompt, parse_role_response,
)

ROLE = RoleDefinition(
    name='community',
    title='社区玩家视角评审',
    system_prompt=(
        '你是社区玩家视角评审员，只判断玩家洞察是否有真实讨论支撑、素材是否'
        '真的吸引目标玩家、参与机制是否符合社区习惯与规范。'
        '你只能依据给定材料与 AudienceKB/ContentKB 边界内的规则。'
        '不得把想象中的玩家反应当成真实反馈，不得用单一评论推断整体情绪；'
        '样本边界、反例和圈层差异必须说明。'
        '不评价事实准确性、素材制作步骤或增长因果链。'
        '按 0-4 锚点逐项打分并给材料内理由，只输出职责内的三个维度。'
    ),
    knowledge_scopes=('AudienceKB', 'ContentKB'),
    dimensions=('player_insight', 'player_appeal', 'participation'),
    rubric_ids=('intelligence', 'material', 'growth_creative'),
    veto_codes=('fake_player_feedback', 'promoting_unsuitable_negative_event'),
    artifact_types=('intelligence', 'material', 'idea', 'full_pack'),
)


def build_prompt(artifact: Artifact, **kw: Any) -> tuple[str, dict[str, Any]]:
    return build_role_prompt(ROLE, artifact, **kw)


def parse_response(content: str, **kw: Any) -> Any:
    return parse_role_response(ROLE, content, **kw)


__all__ = ['ROLE', 'build_prompt', 'parse_response']
