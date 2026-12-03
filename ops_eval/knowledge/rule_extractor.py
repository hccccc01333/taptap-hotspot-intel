# -*- coding: utf-8 -*-
"""Deterministic distillation of executable BusinessRule objects.

Rules come from EvidenceRef only.  An optional extraction client may be
injected, but a model is a *drafter*, never a verifier: a client's claimed
``evidence_status`` is discarded and the rule inherits the evidence's own
status.  With no client (the default), extraction is pure keyword matching.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from ops_eval.schemas import BusinessRule, EvidenceRef

from .utils import SCOPE_DISCLAIMER, fingerprint

RULE_TYPES = ('platform_constraint', 'activity_rule', 'content_rule', 'risk_rule')


@runtime_checkable
class RuleExtractionClient(Protocol):
    """Optional LLM drafter.  No client exists by default; no model key is used."""

    def extract_rule(
        self, evidence: EvidenceRef, rule_type: str | None
    ) -> dict[str, Any]: ...


@dataclass(frozen=True)
class RuleTemplate:
    rule_id: str
    rule_type: str
    triggers: tuple[str, ...]
    condition: str
    expected_decision: str
    scope: str = SCOPE_DISCLAIMER


# The example rule from the spec is a first-class, deterministic template.
RULE_TEMPLATES: tuple[RuleTemplate, ...] = (
    RuleTemplate(
        rule_id='OPS-ACTIVITY-001',
        rule_type='activity_rule',
        triggers=('活动仅在游戏内发生', 'TapTap 没有实际承接', '没有实际承接', '仅在游戏内发生'),
        condition='活动仅在游戏内发生，TapTap 没有实际承接',
        expected_decision='不符合该资源申请条件',
    ),
    RuleTemplate(
        rule_id='OPS-PLATFORM-001',
        rule_type='platform_constraint',
        triggers=('开发者文档', '公开能力', '未公开的能力'),
        condition='仅可假设公开指南中明确存在的平台能力',
        expected_decision='不假设未公开的平台能力',
    ),
    RuleTemplate(
        rule_id='OPS-CONTENT-001',
        rule_type='content_rule',
        triggers=('内容规范', '社区规范', '违规内容'),
        condition='对外内容需符合公开的内容/社区规范',
        expected_decision='按公开内容规范复核后再判定',
    ),
    RuleTemplate(
        rule_id='OPS-RISK-001',
        rule_type='risk_rule',
        triggers=('风险', '侵权', '授权'),
        condition='来源无法证明授权或存在公开风险信号',
        expected_decision='进入风险复核，暂不自动通过',
    ),
    # The following templates are distilled verbatim from the four public
    # TapTap developer handbooks captured in docs_local/ops-eval-spec-20261127/
    # (G1 official rules).  They are policy constraints, not rights grants.
    RuleTemplate(
        rule_id='OPS-RESERVE-001',
        rule_type='platform_constraint',
        triggers=('无需申请，系统自动配置', '机器自动配置'),
        condition='预约首曝/首发的首页推荐扶持由系统自动配置，无需开发者申请',
        expected_decision='不把该资源位描述为需要人工申请或付费购买',
    ),
    RuleTemplate(
        rule_id='OPS-RESERVE-002',
        rule_type='activity_rule',
        triggers=('预约里程碑内容仅针对游戏正式公测开服',),
        condition='预约里程碑内容仅针对游戏正式公测开服',
        expected_decision='公测开服阶段之外不生成预约里程碑方案',
    ),
    RuleTemplate(
        rule_id='OPS-RESERVE-003',
        rule_type='activity_rule',
        triggers=('预约里程碑支持最大 3 档预约', '200x200 px 透明背景'),
        condition='预约里程碑最多支持 3 档预约，奖励素材为 200x200 px 透明 PNG 且不超过 100 KB',
        expected_decision='超过档数或素材规格时不判定为可执行',
    ),
    RuleTemplate(
        rule_id='OPS-LAUNCH-001',
        rule_type='platform_constraint',
        triggers=('开发者仅需要按规范操作即可自动获得',),
        condition='「今日游戏」栏目基础曝光按规范操作自动获得',
        expected_decision='不虚构额外申请门槛或不存在的功能',
    ),
    RuleTemplate(
        rule_id='OPS-LAUNCH-002',
        rule_type='activity_rule',
        triggers=('至少 7 个工作日内发起申请',),
        condition='活动申请需在当期活动开始前至少 7 个工作日内发起，并满足游戏上线时间筛选周期',
        expected_decision='不满足时间窗时判定当前不可执行',
    ),
    RuleTemplate(
        rule_id='OPS-LONG-001',
        rule_type='platform_constraint',
        triggers=('每项活动每次可申请一次活动中心曝光',),
        condition='每项活动每次仅可申请一次活动中心曝光，实际曝光与游戏热度强相关',
        expected_decision='不向用户承诺固定曝光量或多次重复曝光',
    ),
    RuleTemplate(
        rule_id='OPS-LONG-002',
        rule_type='activity_rule',
        triggers=('每档位奖励数量', '无正在进行中的签到活动即可立即申请'),
        condition='签到活动需无进行中活动方可申请，审核约 2 个工作日，每档位奖励数量需大于 1000',
        expected_decision='不满足奖励数量或存在进行中活动时不判定可立即执行',
    ),
    RuleTemplate(
        rule_id='OPS-COMMUNITY-001',
        rule_type='content_rule',
        triggers=('回复、转发活动门槛低参与率高',),
        condition='回复/转发类活动门槛低、参与率高，适合热度一般的游戏',
        expected_decision='低热度游戏优先回复/转发类参与方式',
    ),
    RuleTemplate(
        rule_id='OPS-COMMUNITY-002',
        rule_type='content_rule',
        triggers=('社区发帖、视频投稿活动门槛高参与率低',),
        condition='发帖/视频投稿类活动门槛高、参与率低，更适合热度较高的游戏',
        expected_decision='高热度游戏才考虑投稿类参与方式',
    ),
    RuleTemplate(
        rule_id='OPS-COMMUNITY-003',
        rule_type='content_rule',
        triggers=('避免无价值内容', '固定分享流程'),
        condition='避免多平台复制同一套截图转发的固定分享流程',
        expected_decision='判定为无价值内容并拒绝该创意方向',
    ),
)


class RuleExtractor:
    def __init__(self, client: RuleExtractionClient | None = None) -> None:
        # No client by default: deterministic extraction only.
        self.client = client

    def list_templates(self) -> tuple[RuleTemplate, ...]:
        return RULE_TEMPLATES

    def extract(
        self,
        evidence: EvidenceRef,
        *,
        rule_type: str | None = None,
        client: RuleExtractionClient | None = None,
    ) -> list[BusinessRule]:
        """Extract rules from one evidence reference.

        A client, when supplied, only drafts fields; verification status is
        always inherited from ``evidence``.  Without a client, templates are
        matched by literal keyword presence in the verbatim quote.
        """
        if rule_type is not None and rule_type not in RULE_TYPES:
            raise ValueError(f'未知规则类型: {rule_type}')
        drafter = client or self.client
        if drafter is not None:
            return [self._from_client(evidence, drafter, rule_type)]
        return self._deterministic(evidence, rule_type)

    def extract_one(
        self, evidence: EvidenceRef, *, rule_type: str | None = None
    ) -> BusinessRule:
        rules = self.extract(evidence, rule_type=rule_type)
        if not rules:
            raise LookupError('未从证据中提取到规则')
        return rules[0]

    # ---------------------------------------------------------------- helpers
    def _deterministic(
        self, evidence: EvidenceRef, rule_type: str | None
    ) -> list[BusinessRule]:
        rules: list[BusinessRule] = []
        for template in RULE_TEMPLATES:
            if rule_type is not None and template.rule_type != rule_type:
                continue
            if not any(trigger in evidence.quote for trigger in template.triggers):
                continue
            rules.append(BusinessRule(
                rule_id=template.rule_id,
                rule_type=template.rule_type,
                scope=template.scope,
                condition=template.condition,
                expected_decision=template.expected_decision,
                evidence=evidence,
                version='v1',
                evidence_status=evidence.evidence_status,
            ))
        if not rules:
            # Legitimate deterministic fallback: an ungrounded quote can only
            # produce an abstention rule, never an automatic approval.
            rules.append(BusinessRule(
                rule_id=f'OPS-UNGROUNDED-{fingerprint(evidence)[:8]}',
                rule_type=rule_type or 'platform_constraint',
                scope=SCOPE_DISCLAIMER,
                condition=f'证据未匹配已知规则模板：{evidence.quote[:120]}',
                expected_decision='证据不足，暂不判定',
                evidence=evidence,
                version='v1',
                evidence_status=evidence.evidence_status,
            ))
        return rules

    def _from_client(
        self,
        evidence: EvidenceRef,
        client: RuleExtractionClient,
        rule_type: str | None,
    ) -> BusinessRule:
        payload = client.extract_rule(evidence, rule_type)
        if not isinstance(payload, dict):
            raise TypeError('client.extract_rule 必须返回 dict')
        required = ('rule_id', 'rule_type', 'condition', 'expected_decision')
        missing = [key for key in required if not payload.get(key)]
        if missing:
            raise ValueError(f'client 返回缺少字段: {missing}')
        if payload['rule_type'] not in RULE_TYPES:
            raise ValueError(f'client 返回未知规则类型: {payload["rule_type"]}')
        # Client-proposed evidence_status is intentionally ignored.
        return BusinessRule(
            rule_id=str(payload['rule_id']),
            rule_type=payload['rule_type'],
            scope=str(payload.get('scope') or SCOPE_DISCLAIMER),
            condition=str(payload['condition']),
            expected_decision=str(payload['expected_decision']),
            evidence=evidence,
            version=str(payload.get('version') or 'v1'),
            evidence_status=evidence.evidence_status,
        )
