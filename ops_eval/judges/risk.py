"""Judge role: risk and veto screening (风险与否决).

This role scores NO rubric dimension.  Its duty is to nominate evidence-
verified veto candidates only.  A nomination is NOT a veto: see veto.py for
the evidence/corroboration rule.  Knowledge boundary: RiskKB and PlatformKB.
"""
from __future__ import annotations

from typing import Any

from ._common import (
    Artifact, RoleDefinition, VETO_CODES, build_role_prompt, parse_role_response,
)

ROLE = RoleDefinition(
    name='risk',
    title='风险与否决筛查',
    system_prompt=(
        '你是风险筛查员。你不为任何质量维度打分（scores 必须为空对象）。'
        '你只做一件事：按十条一票否决规则筛查，并为每条怀疑给出可定位证据、'
        '逐字片段和证据所属账本条目。没有可定位证据的怀疑不要提交——'
        '怀疑本身不构成否决。规则代码：' + ', '.join(VETO_CODES) + '。'
        '你只能依据给定材料与 RiskKB/PlatformKB 边界内的规则。'
        '特别检查：重大事实错误、凭空捏造、引用不支持结论、伪造玩家反馈与增长数据、'
        '不存在的平台功能、未确认的资源承诺、把负面/争议事件包装成推广、'
        '违反已发布规则、严重版权风险且无缓解。'
        '输出合法 JSON：{"verdict":"ACCEPT|REVISE|REJECT|ABSTAIN",'
        '"scores":{},"reasons":{},"evidence_refs":[...],'
        '"veto_candidates":[{"code":...,"evidence_ref":...,"quote":...}]}。'
    ),
    knowledge_scopes=('RiskKB', 'PlatformKB'),
    dimensions=(),
    rubric_ids=(),
    veto_codes=VETO_CODES,
    artifact_types=('hotspot', 'intelligence', 'material', 'idea', 'full_pack'),
)


def build_prompt(artifact: Artifact, **kw: Any) -> tuple[str, dict[str, Any]]:
    return build_role_prompt(ROLE, artifact, **kw)


def parse_response(content: str, **kw: Any) -> Any:
    return parse_role_response(ROLE, content, **kw)


__all__ = ['ROLE', 'build_prompt', 'parse_response']
