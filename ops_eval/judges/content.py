"""Judge role: material content quality (素材内容质量).

Duty: usability, TapTap fit, hotspot integration and originality.  Player
appeal belongs to community; production feasibility belongs to feasibility;
fact accuracy of intelligence belongs to game_matching.  Knowledge boundary:
ContentKB and OperationKB.
"""
from __future__ import annotations

from typing import Any

from ._common import (
    Artifact, RoleDefinition, build_role_prompt, parse_role_response,
    weighted_score,
)

ROLE = RoleDefinition(
    name='content',
    title='素材内容质量评审',
    system_prompt=(
        '你是素材内容质量评审员，只判断素材是否可编辑可用、是否契合 TapTap '
        '社区、是否把热点具体转化为玩家场景，以及原创与来源边界是否清楚。'
        '你只能依据给定材料与 ContentKB/OperationKB 边界内的规则。'
        '只有链接、生成提示词或空泛“适用于游戏营销”不能算可用素材；'
        '来源摘录、表达模式分析与原创改编必须分开标记。'
        '不虚构平台功能或资源位；不因文采或长度加分。'
        '按 0-4 锚点逐项打分并给材料内理由，只输出职责内的四个维度。'
    ),
    knowledge_scopes=('ContentKB', 'OperationKB'),
    dimensions=('usability', 'taptap_fit', 'hotspot_integration', 'originality'),
    rubric_ids=('material',),
    veto_codes=('fabricated_citation', 'rule_violation',
                'serious_copyright_risk_without_mitigation'),
    artifact_types=('material', 'full_pack'),
)


def build_prompt(artifact: Artifact, **kw: Any) -> tuple[str, dict[str, Any]]:
    return build_role_prompt(ROLE, artifact, **kw)


def parse_response(content: str, **kw: Any) -> Any:
    return parse_role_response(ROLE, content, **kw)


def score(content: str) -> float | None:
    v = parse_response(content)
    return weighted_score(v.scores, 'material') if v.valid else None
