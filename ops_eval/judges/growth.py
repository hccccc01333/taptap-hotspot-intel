"""Judge role: growth creativity (增长创意).

Duty: hotspot linkage, target user, appeal, differentiation, TapTap handoff,
growth logic and verifiability.  Knowledge boundary: ActivityKB, AudienceKB,
OperationKB.  Feasibility and participation are scored by other roles.
"""
from __future__ import annotations

from typing import Any

from ._common import (
    Artifact, RoleDefinition, build_role_prompt, parse_role_response,
)

ROLE = RoleDefinition(
    name='growth',
    title='增长创意评审',
    system_prompt=(
        '你是增长创意评审员，只判断创意是否依据真实热点、目标人群是否可触达、'
        '吸引点与差异化是否成立、TapTap 承接路径是否具体、增长因果链是否完整、'
        '验证办法是否诚实。你只能依据给定材料与 ActivityKB/AudienceKB/'
        'OperationKB 边界内的规则。'
        '因果链必须是 热点—人群—内容—承接—动作—指标；假设必须标为假设，'
        '拟定指标不得写成实测增长。负面或争议事件不得被包装为推广。'
        '不评价素材制作细节或玩家情绪样本的代表性。'
        '按 0-4 锚点逐项打分并给材料内理由，只输出职责内的七个维度。'
    ),
    knowledge_scopes=('ActivityKB', 'AudienceKB', 'OperationKB'),
    dimensions=('growth_hotspot', 'target_user', 'growth_appeal',
                'growth_differentiation', 'taptap_handoff', 'growth_logic',
                'verifiability'),
    rubric_ids=('growth_creative',),
    veto_codes=('fabricated_growth_data', 'nonexistent_taptap_function',
                'unconfirmed_platform_resource_promise',
                'promoting_unsuitable_negative_event'),
    artifact_types=('idea', 'full_pack'),
)


def build_prompt(artifact: Artifact, **kw: Any) -> tuple[str, dict[str, Any]]:
    return build_role_prompt(ROLE, artifact, **kw)


def parse_response(content: str, **kw: Any) -> Any:
    return parse_role_response(ROLE, content, **kw)


__all__ = ['ROLE', 'build_prompt', 'parse_response']
