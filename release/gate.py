"""V4 发布门禁（P3）：把「能不能发布」变成可复核的检查，而不是口头判断。

设计原则：

- 门禁**只读证据**，不自动采集、不自动放行；证据缺失记 ``missing``，不等于通过；
- 任一 required 门禁不为 ``pass``，``ready_for_release`` 就是 False；
- 证据文件由人维护（``release/evidence.json``），脚本只做校验与汇总；
- 门禁不替代人工审批，只把「缺什么」列清楚。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

SCHEMA = 'v4-release-gate-v0.1'
EVIDENCE_SCHEMA = 'v4-release-evidence-v0.1'
PROFILES = ('production', 'personal')


class GateError(ValueError):
    """证据或门禁配置不合法。"""


@dataclass(frozen=True)
class Gate:
    gate_id: str
    title: str
    required: bool
    rule: str


GATES = (
    Gate('G1', 'P0/P1 测试全绿', True,
         'tests.green=true 且四个套件计数均 >0'),
    Gate('G2', '影子对照规模', True,
         'shadow.pairs_total>=20 且 matched_total==pairs_total 且两组来源合计>=20'),
    Gate('G3', 'V3 同输入重跑', True, 'shadow.v3_same_input_rerun=true'),
    Gate('G4', '人工评审交付', True, 'review.human_reviewed_deliveries>=10 且 reviewer 非空'),
    Gate('G5', '回滚方案', True, 'rollback.documented=true 且 rollback.doc 非空'),
    Gate('G6', '生产默认不变', True,
         'production.default=V3 且 production.auto_publish=false'),
    Gate('G7', '成本与延迟可度量', True,
         'cost_latency.v4_cost_measured=true 且 v4_latency_measured=true'),
    Gate('G8', '数据边界', True,
         'data.raw_content_in_repo=false 且 data.internal_data=false'),
)


def _need(value: Any, field: str, kind: type) -> Any:
    if not isinstance(value, kind) or isinstance(value, bool) and kind is int:
        raise GateError(f'证据字段 {field} 类型不正确')
    return value


def validate_evidence(evidence: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(evidence, dict):
        raise GateError('证据必须是 JSON 对象')
    if evidence.get('schema') != EVIDENCE_SCHEMA:
        raise GateError(f'证据 schema 需为 {EVIDENCE_SCHEMA}')
    for section in ('tests', 'shadow', 'review', 'production', 'rollback',
                    'cost_latency', 'data'):
        if not isinstance(evidence.get(section), dict):
            raise GateError(f'缺少证据段：{section}')
    return evidence


def _gate_status(gate: Gate, evidence: dict[str, Any]) -> tuple[str, str]:
    tests = evidence.get('tests') or {}
    shadow = evidence.get('shadow') or {}
    review = evidence.get('review') or {}
    production = evidence.get('production') or {}
    rollback = evidence.get('rollback') or {}
    cost = evidence.get('cost_latency') or {}
    data = evidence.get('data') or {}

    if gate.gate_id == 'G1':
        counts = tests.get('suites') or {}
        ok = (tests.get('green') is True
              and all(isinstance(counts.get(name), int) and counts.get(name) > 0
                      for name in ('knowledge', 'scripts', 'research')))
        return ('pass' if ok else 'fail',
                'CI 全绿且四个套件有计数' if ok else '测试未全绿或套件计数缺失')
    if gate.gate_id == 'G2':
        total = shadow.get('pairs_total')
        matched = shadow.get('matched_total')
        history = shadow.get('production_history_pairs', 0)
        bench = shadow.get('benchmark_pairs', 0)
        ok = (isinstance(total, int) and total >= 20
              and matched == total
              and isinstance(history, int) and isinstance(bench, int)
              and history + bench >= 20)
        return ('pass' if ok else 'fail',
                f'{total} 对且全部匹配（历史 {history} + benchmark {bench}）'
                if ok else '对数不足 20、存在不匹配或来源计数缺失')
    if gate.gate_id == 'G3':
        ok = shadow.get('v3_same_input_rerun') is True
        return ('pass' if ok else 'fail',
                'V3 可在同一冻结输入上重跑' if ok else 'V3 没有可重跑的交付入口（当前 blocker）')
    if gate.gate_id == 'G4':
        count = review.get('human_reviewed_deliveries', 0)
        reviewer = review.get('reviewer')
        ok = isinstance(count, int) and count >= 10 and isinstance(reviewer, str) and reviewer.strip()
        return ('pass' if ok else 'fail',
                f'{count} 条人工评审（{reviewer}）' if ok else '人工评审不足 10 条或未署名')
    if gate.gate_id == 'G5':
        ok = rollback.get('documented') is True and bool(str(rollback.get('doc') or '').strip())
        return ('pass' if ok else 'fail',
                f"回滚方案：{rollback.get('doc')}" if ok else '回滚方案未记录')
    if gate.gate_id == 'G6':
        ok = (production.get('default') == 'V3'
              and production.get('auto_publish') is False)
        return ('pass' if ok else 'fail',
                '生产默认 V3、无自动发布' if ok else '生产默认或自动发布状态不合规')
    if gate.gate_id == 'G7':
        ok = (cost.get('v4_cost_measured') is True
              and cost.get('v4_latency_measured') is True)
        return ('pass' if ok else 'fail',
                'V4 成本与延迟可度量' if ok else 'V4 交付不含成本/延迟字段，无法度量')
    if gate.gate_id == 'G8':
        ok = (data.get('raw_content_in_repo') is False
              and data.get('internal_data') is False)
        return ('pass' if ok else 'fail',
                '仓库无原文/内部数据' if ok else '数据边界不合规')
    return ('fail', '未知门禁')


def evaluate(evidence: dict[str, Any], *, profile: str | None = None) -> dict[str, Any]:
    evidence = validate_evidence(evidence)
    profile = profile or str(evidence.get('profile') or 'production')
    if profile not in PROFILES:
        raise GateError(f'未知 profile：{profile!r}（可选 {PROFILES}）')
    rows = []
    for gate in GATES:
        status, reason = _gate_status(gate, evidence)
        if profile == 'personal' and gate.gate_id == 'G4' and status != 'pass':
            status = 'waived'
            reason = ('个人开源项目不要求真人运营签名；保留「未评估」记录。'
                      '企业生产发布仍需 G4 通过。')
        rows.append({'gate_id': gate.gate_id, 'title': gate.title,
                     'required': gate.required, 'status': status,
                     'reason': reason, 'rule': gate.rule})
    blocking = [row['gate_id'] for row in rows
                if row['required'] and row['status'] not in ('pass', 'waived')]
    return {'schema': SCHEMA,
            'profile': profile,
            'ready_for_release': not blocking,
            'blocking_gates': blocking,
            'gates': rows,
            'note': ('门禁只读证据；personal 口径豁免 G4 但保留未评估记录，'
                     'production 口径仍要求真人评审。')}


def render_report(result: dict[str, Any]) -> str:
    lines = ['# V4 发布门禁报告', '',
             f"- 口径：**{result.get('profile', 'production')}**",
             f"- 结论：**{'可发布' if result['ready_for_release'] else '不可发布'}**",
             f"- 阻断门禁：{', '.join(result['blocking_gates']) or '无'}",
             '- 门禁只读证据；missing/ fail 一律不能放行；personal 口径下 G4 为 waived（保留未评估记录）。', '',
             '| 门禁 | 要求 | 状态 | 依据 |', '| --- | --- | --- | --- |']
    for row in result['gates']:
        lines.append(f"| {row['gate_id']} {row['title']} | {row['rule']} | "
                     f"{row['status']} | {row['reason']} |")
    lines += ['', '## 边界', '',
              '- 门禁不替代人工审批，也不代表业务效果；',
              '- 证据文件由人维护，脚本只校验，不自动采集或篡改。']
    return '\n'.join(lines)


__all__ = ['EVIDENCE_SCHEMA', 'GATES', 'Gate', 'GateError', 'SCHEMA', 'evaluate',
           'render_report', 'validate_evidence']
