"""Judge role: production and distribution feasibility (可执行性).

Duty: production/distribution feasibility (material) and execution
feasibility (growth).  Knowledge boundary: ActivityKB and PlatformKB.
This role never scores content quality or growth logic; it checks whether
steps, dependencies, resources, windows and unconfirmed conditions are real.
"""
from __future__ import annotations

from typing import Any

from ._common import (
    Artifact, RoleDefinition, build_role_prompt, parse_role_response,
)

ROLE = RoleDefinition(
    name='feasibility',
    title='制作与执行可行性评审',
    system_prompt=(
        '你是制作与执行可行性评审员，只判断素材制作/分发和创意执行是否能在'
        '给定时间窗与资源下落地。你只能依据给定材料与 ActivityKB/PlatformKB '
        '边界内的规则。逐一核对步骤、依赖、渠道、工时、责任边界与未确认条件；'
        '不存在的功能、未确认的资源位和过期窗口必须指出，不能当作已具备能力。'
        '不评价文案吸引力、事实准确性或观点差异化。'
        '按 0-4 锚点逐项打分并给材料内理由，只输出职责内的两个维度。'
    ),
    knowledge_scopes=('ActivityKB', 'PlatformKB'),
    dimensions=('production_feasibility', 'growth_feasibility'),
    rubric_ids=('material', 'growth_creative'),
    veto_codes=('nonexistent_taptap_function',
                'unconfirmed_platform_resource_promise', 'rule_violation'),
    artifact_types=('material', 'idea', 'full_pack'),
)


def build_prompt(artifact: Artifact, **kw: Any) -> tuple[str, dict[str, Any]]:
    return build_role_prompt(ROLE, artifact, **kw)


def parse_response(content: str, **kw: Any) -> Any:
    return parse_role_response(ROLE, content, **kw)


__all__ = ['ROLE', 'build_prompt', 'parse_response']
