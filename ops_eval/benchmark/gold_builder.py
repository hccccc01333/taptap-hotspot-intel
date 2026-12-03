"""Objective gold construction: G1 (official rules / raw facts / program results),
G2 (real historical cases), G3 (controlled counterfactuals).

Guarantees:

* only ``GOLD_GRADES`` (G1/G2/G3) ever leave this module;
* G4/G5 passed in by a caller are **rejected**, never silently upgraded;
* nothing is fetched from the network and no model is called.  Records without
  sufficient evidence are routed to a ``difficult_pool`` instead of becoming
  gold.  Templates generated here are explicitly marked ``synthetic=True`` and
  must not be presented as real TapTap cases.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from ..schemas import (G1, G2, G3, GOLD_GRADES, SILVER_GRADES,
                       BusinessRule, KnowledgeRecord)
from ._common import (DESIGN_PARAMETER_NOTE, CaseSource, make_case,
                      reject_silver_grade, stable_hash)
from .counterfactual import CounterfactualBuilder

_OFFICIAL_SOURCE_TYPES = frozenset({
    'official_document', 'raw_fact', 'program_verifiable', 'synthetic_template'})


def is_gold(grade: str) -> bool:
    return grade in GOLD_GRADES


def assert_gold_case(case: Any) -> None:
    grade = getattr(case, 'evidence_grade', None)
    if grade not in GOLD_GRADES:
        raise ValueError(f'非金标案例不得进入金标集合: {grade}')


@dataclass
class GoldBuildResult:
    cases: list = field(default_factory=list)
    difficult_pool: list[dict[str, Any]] = field(default_factory=list)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    design_note: str = DESIGN_PARAMETER_NOTE

    def as_dict(self) -> dict[str, Any]:
        return {
            'cases': [c.as_dict() for c in self.cases],
            'difficult_pool': self.difficult_pool,
            'rejected': self.rejected,
            'design_note': self.design_note,
            'count': len(self.cases),
            'content_sha256': stable_hash([c.as_dict() for c in self.cases]),
        }


def _as_dict(record: Any) -> dict[str, Any]:
    if isinstance(record, Mapping):
        return dict(record)
    if hasattr(record, 'as_dict'):
        return record.as_dict()
    raise TypeError(f'不支持的记录类型: {type(record)!r}')


def _is_synthetic(record: Mapping[str, Any]) -> bool:
    if record.get('synthetic') is True:
        return True
    evidence = record.get('evidence', {}) or {}
    return str(evidence.get('source_url', '')).startswith('synthetic://')


def _evidence_status(record: Mapping[str, Any]) -> str:
    evidence = record.get('evidence', {}) or {}
    return str(evidence.get('evidence_status')
               or record.get('evidence_status') or 'unverified')


def synthetic_rule_template() -> dict[str, Any]:
    """A clearly marked template, NOT a claim about a real TapTap activity."""
    return {
        'rule_id': 'SYN-OPS-0000',
        'rule_type': 'platform_constraint',
        'scope': '合成模板：仅用于离线构造测试',
        'condition': '合成示例：活动仅在游戏内发生，平台无实际承接入口',
        'expected_decision': '不符合该资源申请条件',
        'synthetic': True,
        'evidence': {
            'source_type': 'synthetic_template',
            'source_url': 'synthetic://template/rule/0000',
            'quote': '（合成占位引句，不代表真实 TapTap 文档）',
            'scope': '仅合成测试',
            'evidence_status': 'unverified',
        },
    }


class GoldBuilder:
    """Build G1/G2/G3 cases from injected, grade-appropriate records."""

    def __init__(self, *, version: str = 'v1') -> None:
        self.version = version
        self.difficult_pool: list[dict[str, Any]] = []
        self.rejected: list[dict[str, Any]] = []

    # -- hard guards -------------------------------------------------------
    def promote(self, grade: str, *, context: str = 'GoldBuilder') -> str:
        reject_silver_grade(grade, context=context)
        if grade not in GOLD_GRADES:
            raise ValueError(f'未知证据等级: {grade}')
        return grade

    def add_case(self, cases: list, source: CaseSource) -> None:
        self.promote(source.grade, context='GoldBuilder.add_case')
        cases.append(source.to_case(version=self.version))

    # -- G1 ----------------------------------------------------------------
    def build_g1(self, rules: Iterable[Any] | None = None,
                 *, target: int | None = None) -> list:
        """Official rules, raw facts and program-verifiable results."""
        cases: list = []
        for raw in (rules or []):
            rule = _as_dict(raw)
            synthetic = _is_synthetic(rule)
            status = _evidence_status(rule)
            evidence = rule.get('evidence', {}) or {}
            source_type = str(evidence.get('source_type', ''))
            valid = (synthetic or (status == 'verified'
                                   and source_type in _OFFICIAL_SOURCE_TYPES))
            self.promote(G1, context='GoldBuilder.build_g1')
            if not valid:
                self.difficult_pool.append({
                    'grade': G1, 'reason': '证据不足或非官方来源',
                    'record': stable_hash(rule),
                })
                continue
            if target is not None and len(cases) >= target:
                break
            rule_id = str(rule.get('rule_id') or rule.get('record_id')
                          or stable_hash(rule)[:12])
            event_id = str(rule.get('event_id') or f'g1-{rule_id}')
            self.add_case(cases, CaseSource(
                case_id=f'G1-{rule_id}', event_id=event_id,
                task_type='fact_citation',
                grade=G1,
                inputs={
                    'rule': rule,
                    'claim': rule.get('condition', ''),
                    'program_verifiable': source_type == 'program_verifiable',
                },
                expected={
                    'decision': rule.get('expected_decision', ''),
                    'verifiable': True,
                },
                synthetic=synthetic,
                source_type=source_type,
                evidence_status=status,
                captured_at=str(rule.get('captured_at', '')),
            ))
        return cases

    # -- G2 ----------------------------------------------------------------
    def build_g2(self, historical: Iterable[Any] | None = None,
                 *, target: int | None = None) -> list:
        """Real historical operation cases (occurrence is verifiable)."""
        cases: list = []
        for raw in (historical or []):
            rec = _as_dict(raw)
            synthetic = _is_synthetic(rec)
            verified = bool(rec.get('verified_occurrence', synthetic))
            self.promote(G2, context='GoldBuilder.build_g2')
            if not verified:
                self.difficult_pool.append({
                    'grade': G2, 'reason': '历史事件未确认发生',
                    'record': stable_hash(rec),
                })
                continue
            if target is not None and len(cases) >= target:
                break
            case_id = str(rec.get('case_id') or stable_hash(rec)[:12])
            event_id = str(rec.get('event_id') or f'g2-{case_id}')
            self.add_case(cases, CaseSource(
                case_id=f'G2-{case_id}', event_id=event_id,
                task_type='historical_operation',
                grade=G2,
                inputs={
                    'summary': rec.get('summary', ''),
                    'observed_behavior': rec.get('observed_behavior', ''),
                    'evidence': rec.get('evidence', {}),
                },
                expected={
                    'occurred': True,
                    'behavior': rec.get('observed_behavior', ''),
                },
                synthetic=synthetic,
                source_type=str(rec.get('source_type', 'historical_case')),
                evidence_status=_evidence_status(rec),
                captured_at=str(rec.get('captured_at', '')),
            ))
        return cases

    # -- G3 ----------------------------------------------------------------
    def build_g3(self, activities: Iterable[Any] | None = None,
                 *, split: str = 'development') -> list:
        cases = CounterfactualBuilder().build(activities or [], split=split,
                                              version=self.version)
        for case in cases:
            assert_gold_case(case)
        return cases

    # -- orchestration -----------------------------------------------------
    def build(self, *, rules: Iterable[Any] | None = None,
              historical: Iterable[Any] | None = None,
              activities: Iterable[Any] | None = None,
              targets: Mapping[str, int] | None = None) -> GoldBuildResult:
        targets = dict(targets or {})
        cases = (
            self.build_g1(rules, target=targets.get(G1))
            + self.build_g2(historical, target=targets.get(G2))
            + self.build_g3(activities)
        )
        for case in cases:
            assert_gold_case(case)
        return GoldBuildResult(
            cases=cases, difficult_pool=self.difficult_pool,
            rejected=self.rejected)

    def __repr__(self) -> str:  # pragma: no cover - diagnostic only
        return f'GoldBuilder(version={self.version}, grades={sorted(GOLD_GRADES)})'


__all__ = ['GoldBuilder', 'GoldBuildResult', 'assert_gold_case', 'is_gold',
           'synthetic_rule_template', 'GOLD_GRADES', 'SILVER_GRADES']
