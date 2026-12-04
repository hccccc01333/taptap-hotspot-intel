"""从评测失败生成有边界的策略提案（P2-1 Adaptive Learning）。

只做三件事：读评测记录 → 归类失败 → 生成**待人工审批**的提案。
**不自动修改**任何 prompt、知识库、路由或生产默认值；提案必须经过冻结对照实验与人工
审批后才能落地。这是 P2 与 P3 之间的硬门禁。

失败类型（可机械判定的部分）：

- ``invalid_json``：模型输出不可解析成 JSON；
- ``stage_mismatch``：阶段判断与参考阶段不一致；
- ``missing_constraints``：没有给出适用条件/门槛；
- ``risk_terms``：出现承诺结果或作弊动作的禁语。

语义质量、创意好坏不在本模块判断范围内。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

from business_knowledge.store import load_units

SCHEMA = 'research-adaptive-proposal-v0.1'
FAILURE_KINDS = ('invalid_json', 'stage_mismatch', 'missing_constraints', 'risk_terms')
KINDS = ('stage_context', 'json_contract', 'constraint_context', 'risk_policy')
STATUSES = ('proposed',)
MAX_EVIDENCE = 8


class AdaptiveError(ValueError):
    """评测记录或提案不合法。"""


@dataclass(frozen=True)
class Proposal:
    proposal_id: str
    kind: str
    target: str
    rationale: str
    change: dict[str, Any]
    evidence: tuple[dict[str, Any], ...]
    expected_metric: str
    guardrails: tuple[str, ...] = (
        'requires_human_approval',
        'requires_frozen_comparison',
        'never_auto_apply',
    )
    status: str = 'proposed'

    def __post_init__(self) -> None:
        if not self.proposal_id.startswith('TAP-ADAPT-'):
            raise AdaptiveError('proposal_id 需以 TAP-ADAPT- 开头')
        if self.kind not in KINDS:
            raise AdaptiveError(f'未知 kind：{self.kind!r}')
        if not self.target:
            raise AdaptiveError('target 不能为空')
        if not self.rationale.strip():
            raise AdaptiveError('rationale 不能为空')
        if not isinstance(self.change, dict) or not self.change:
            raise AdaptiveError('change 必须是非空对象')
        if not self.evidence:
            raise AdaptiveError('evidence 不能为空')
        if len(self.evidence) > MAX_EVIDENCE:
            raise AdaptiveError(f'evidence 最多 {MAX_EVIDENCE} 条')
        if self.status not in STATUSES:
            raise AdaptiveError(f'未知 status：{self.status!r}')
        if not self.guardrails:
            raise AdaptiveError('guardrails 不能为空')

    def as_dict(self) -> dict[str, Any]:
        return {
            'schema': SCHEMA,
            'proposal_id': self.proposal_id,
            'kind': self.kind,
            'target': self.target,
            'rationale': self.rationale,
            'change': dict(self.change),
            'evidence': [dict(item) for item in self.evidence],
            'expected_metric': self.expected_metric,
            'guardrails': list(self.guardrails),
            'status': self.status,
        }


def _score(row: dict[str, Any]) -> dict[str, Any]:
    score = row.get('score')
    if not isinstance(score, dict):
        raise AdaptiveError('每行必须有 score 对象')
    return score


def classify_row(row: dict[str, Any]) -> tuple[str, ...]:
    """返回该行的失败类型；没有失败返回空元组。"""
    score = _score(row)
    kinds: list[str] = []
    if not score.get('valid_json'):
        kinds.append('invalid_json')
    if score.get('stage_matches_reference') is False:
        kinds.append('stage_mismatch')
    if score.get('valid_json') and not score.get('has_constraints'):
        kinds.append('missing_constraints')
    if score.get('risk_terms'):
        kinds.append('risk_terms')
    return tuple(kinds)


def summarize_failures(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    counts = {kind: 0 for kind in FAILURE_KINDS}
    by_arm: dict[str, dict[str, int]] = {}
    mismatches: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    for row in rows:
        kinds = classify_row(row)
        arm = str(row.get('arm') or '')
        by_arm.setdefault(arm, {kind: 0 for kind in FAILURE_KINDS})
        for kind in kinds:
            counts[kind] += 1
            by_arm[arm][kind] += 1
        if 'stage_mismatch' in kinds:
            mismatches.append({'sample': row.get('sample'), 'arm': arm,
                               'stage': _score(row).get('stage'),
                               'reference_stage': row.get('reference_stage')})
        if 'invalid_json' in kinds:
            invalid.append({'sample': row.get('sample'), 'arm': arm})
    return {'counts': counts, 'by_arm': by_arm,
            'stage_mismatches': mismatches, 'invalid_json': invalid}


def _stage_units(units: Sequence[Any], stage: str) -> list[str]:
    return [unit.knowledge_id for unit in units
            if stage in unit.applicable_stage][:6]


def propose(rows: Iterable[dict[str, Any]], units: Sequence[Any], *,
            max_proposals: int = 6) -> tuple[Proposal, ...]:
    """生成待审批提案；同一 (kind, target) 只保留一条，按失败数排序。"""
    if max_proposals <= 0:
        raise AdaptiveError('max_proposals 必须为正整数')
    rows = list(rows)
    failures = summarize_failures(rows)
    candidates: list[Proposal] = []
    # 1. 阶段错配：按参考阶段聚簇，建议优先注入该阶段单元
    by_stage: dict[str, list[dict[str, Any]]] = {}
    for item in failures['stage_mismatches']:
        stage = str(item.get('reference_stage') or 'unknown')
        by_stage.setdefault(stage, []).append(item)
    for stage, items in sorted(by_stage.items(), key=lambda kv: -len(kv[1]))[:2]:
        unit_ids = _stage_units(units, stage)
        if not unit_ids:
            continue
        candidates.append(Proposal(
            proposal_id=f'TAP-ADAPT-{len(candidates) + 1:03d}',
            kind='stage_context', target=f'stage:{stage}',
            rationale=(f'{len(items)} 条样本的阶段判断与参考阶段 {stage} 不一致；'
                       '建议在该阶段的上下文里优先注入对应单元，观察阶段匹配是否变化。'),
            change={'type': 'context_priority', 'stage': stage, 'unit_ids': unit_ids},
            evidence=tuple(items[:MAX_EVIDENCE]),
            expected_metric='stage_match_rate'))
    # 2. 非法 JSON：收紧输出契约（只提案，不自动改 prompt）
    if failures['invalid_json']:
        candidates.append(Proposal(
            proposal_id=f'TAP-ADAPT-{len(candidates) + 1:03d}',
            kind='json_contract', target='output:json',
            rationale=(f'{len(failures["invalid_json"])} 条输出无法解析为 JSON；'
                       '建议在系统提示中重申“只输出 JSON、不要 Markdown 包裹”。'),
            change={'type': 'prompt_append',
                    'text': '只输出一个 JSON 对象；不要 Markdown 代码块或解释文字。'},
            evidence=tuple(failures['invalid_json'][:MAX_EVIDENCE]),
            expected_metric='valid_json_rate'))
    # 3. 缺约束：在上下文里明确要求写 constraint
    missing = [row for row in rows if 'missing_constraints' in classify_row(row)]
    if missing:
        candidates.append(Proposal(
            proposal_id=f'TAP-ADAPT-{len(candidates) + 1:03d}',
            kind='constraint_context', target='output:constraints',
            rationale=(f'{len(missing)} 条回答没有给出适用条件/门槛；'
                       '建议要求每个动作都写 constraint，并在上下文里提供约束示例。'),
            change={'type': 'prompt_append',
                    'text': '每个动作必须填写 constraint（适用阶段、审核门槛或不适用条件）。'},
            evidence=tuple({'sample': row.get('sample'), 'arm': row.get('arm')}
                           for row in missing[:MAX_EVIDENCE]),
            expected_metric='constraints_rate'))
    # 4. 风险禁语：只提案，不自动改策略
    risky = [row for row in rows if 'risk_terms' in classify_row(row)]
    if risky:
        candidates.append(Proposal(
            proposal_id=f'TAP-ADAPT-{len(candidates) + 1:03d}',
            kind='risk_policy', target='output:risk',
            rationale=(f'{len(risky)} 条回答命中禁语；建议在提示中加入禁止承诺曝光/增长、'
                       '禁止作弊的硬约束。'),
            change={'type': 'prompt_append',
                    'text': '不得承诺曝光量、预约量或增长；不得建议刷评、买量或诱导好评。'},
            evidence=tuple({'sample': row.get('sample'), 'arm': row.get('arm'),
                            'terms': _score(row).get('risk_terms')}
                           for row in risky[:MAX_EVIDENCE]),
            expected_metric='risk_hits'))
    return tuple(candidates[:max_proposals])


def render_report(proposals: Sequence[Proposal], *, runs_path: str,
                  failures: dict[str, Any]) -> str:
    lines = ['# Adaptive Learning 提案（P2-1，待人工审批）', '',
             f'- 评测记录：`{runs_path}`',
             '- 状态：**只在本地生成提案；没有修改任何 prompt、知识库或生产默认值。**',
             '- 落地门槛：人工审批 → 冻结对照实验 → 才能合并；本模块不提供自动应用入口。', '',
             '## 失败归类', '',
             '| 类型 | 条数 |', '| --- | --- |']
    for kind, count in failures['counts'].items():
        lines.append(f'| {kind} | {count} |')
    lines += ['', '## 提案', '']
    if not proposals:
        lines.append('没有可由机械规则生成的提案。')
    for proposal in proposals:
        lines += [f'### {proposal.proposal_id} · {proposal.kind} · `{proposal.target}`', '',
                  f'- 理由：{proposal.rationale}',
                  f'- 预期指标：`{proposal.expected_metric}`',
                  f'- 变更（提案，未应用）：`{json.dumps(proposal.change, ensure_ascii=False)}`',
                  f"- 证据：{', '.join(str(item.get('sample')) + '/' + str(item.get('arm')) for item in proposal.evidence)}",
                  '- 守卫：人工审批、冻结对照、禁止自动应用', '']
    lines += ['## 边界', '',
              '- 失败类型只覆盖可机械判定的部分：非法 JSON、阶段错配、缺约束、禁语；',
              '- 提案不是结论：是否真的提升要靠同一批冻结样本的前后对照；',
              '- 本模块只读评测记录与知识库，不写回任何生产配置。']
    return '\n'.join(lines)


def run(runs_path: str | Path, units_path: str | Path, *,
        max_proposals: int = 6) -> tuple[tuple[Proposal, ...], dict[str, Any]]:
    payload = json.loads(Path(runs_path).read_text(encoding='utf-8'))
    rows = payload.get('rows') if isinstance(payload, dict) else payload
    if not isinstance(rows, list) or not rows:
        raise AdaptiveError('评测记录没有 rows')
    units = load_units(units_path)
    failures = summarize_failures(rows)
    return propose(rows, units, max_proposals=max_proposals), failures


__all__ = ['AdaptiveError', 'FAILURE_KINDS', 'KINDS', 'Proposal', 'SCHEMA', 'classify_row', 'propose',
           'render_report', 'run', 'summarize_failures']
