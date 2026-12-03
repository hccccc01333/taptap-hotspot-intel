"""Judge role: hotspot discovery (热点发现评审).

Duty: authenticity, timeliness, propagation evidence, event understanding,
key information completeness and ops value.  This role NEVER scores
intelligence/material/growth dimensions.  It is a strategy, not a deployment:
any certified model family may play it in an independent session.
"""
from __future__ import annotations

from typing import Any

from ._common import (
    Artifact, RoleDefinition, build_role_prompt, parse_role_response,
    weighted_score,
)

ROLE = RoleDefinition(
    name='hotspot',
    title='热点发现评审',
    system_prompt=(
        '你是热点发现评审员，只判断一条热点线索是否真实、及时、有传播依据、'
        '被正确理解、关键信息完整且有社区运营价值。你只能使用材料本身与'
        'PlatformKB/OperationKB 边界内的规则，不补外部知识，不因篇幅、标题或'
        '情绪化措辞加分。严格按给定的 0-4 行为锚点逐项打分，每项给一句基于材料的理由。'
        '事实与推测必须分开；没有可定位证据的断言不能按事实给分。'
        '不得评价情报/素材/增长创意的专属维度；不得把负面事件写成推广机会。'
        '只在 scores 中输出你职责内的六个维度，最后输出合法 JSON。'
    ),
    knowledge_scopes=('PlatformKB', 'OperationKB'),
    dimensions=('authenticity', 'timeliness', 'propagation_evidence',
                'event_understanding', 'key_info_completeness', 'ops_value'),
    rubric_ids=('hotspot_discovery',),
    veto_codes=('major_factual_error', 'fabricated_info', 'fabricated_citation'),
    artifact_types=('hotspot', 'full_pack'),
)


def build_prompt(artifact: Artifact, **kw: Any) -> tuple[str, dict[str, Any]]:
    return build_role_prompt(ROLE, artifact, **kw)


def parse_response(content: str, **kw: Any) -> Any:
    return parse_role_response(ROLE, content, **kw)


def score(content: str) -> float | None:
    v = parse_response(content)
    return weighted_score(v.scores, 'hotspot_discovery') if v.valid else None
