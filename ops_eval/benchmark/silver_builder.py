"""Soft-label construction: G4 (multi-model independent research + evidence
cross-verification) and G5 (open creative preference via ensemble).

These grades are SILVER.  They are labeled as such in every emitted case and
can never be counted as objective gold accuracy.  A helper method that would
promote them to gold deliberately raises.

Offline by default: callers inject the independent research outputs / rankings;
this module performs the cross-verification and ensemble arithmetic itself.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from ..schemas import G4, G5, SILVER_GRADES
from ._common import (DESIGN_PARAMETER_NOTE, CaseSource, make_case,
                      stable_hash)


def assert_not_gold(case: Any) -> None:
    grade = getattr(case, 'evidence_grade', None)
    if grade not in SILVER_GRADES:
        raise ValueError(f'银标构建器只接受 G4/G5，得到 {grade}')
    if case.inputs.get('soft_label') is not True:
        raise ValueError('银标案例必须显式标记 soft_label=True')


@dataclass
class SilverBuildResult:
    cases: list = field(default_factory=list)
    difficult_pool: list[dict[str, Any]] = field(default_factory=list)
    design_note: str = (DESIGN_PARAMETER_NOTE
                        + ' G4/G5 为银标软标签，不计入客观金标准准确率。')

    def as_dict(self) -> dict[str, Any]:
        return {
            'cases': [c.as_dict() for c in self.cases],
            'difficult_pool': self.difficult_pool,
            'design_note': self.design_note,
            'grades': sorted({c.evidence_grade for c in self.cases}),
            'count': len(self.cases),
            'content_sha256': stable_hash([c.as_dict() for c in self.cases]),
        }


def _fact_key(text: str) -> str:
    return ' '.join(str(text).lower().split())


class G4Builder:
    """Multi-model cross-verification of atomic facts and evidence quotes."""

    def __init__(self, *, min_independent_models: int = 2,
                 require_quote: bool = True) -> None:
        if min_independent_models < 2:
            raise ValueError('G4 至少需要 2 个独立模型来源')
        self.min_models = min_independent_models
        self.require_quote = require_quote
        self.difficult_pool: list[dict[str, Any]] = []

    def cross_verify(self, research_outputs: Iterable[Mapping[str, Any]]
                     ) -> dict[str, list[dict[str, Any]]]:
        """Group supporting independent outputs by normalized atomic fact."""
        by_fact: dict[str, list[dict[str, Any]]] = defaultdict(list)
        seen_models: dict[str, set[str]] = defaultdict(set)
        for output in research_outputs:
            model = str(output.get('model') or output.get('model_id') or '')
            if not model:
                self.difficult_pool.append({
                    'grade': G4, 'reason': '缺少独立模型标识',
                    'record': stable_hash(dict(output)),
                })
                continue
            for item in (output.get('atomic_facts') or []):
                fact = item.get('text') if isinstance(item, Mapping) else item
                if not fact:
                    continue
                key = _fact_key(str(fact))
                if model in seen_models[key]:
                    continue  # one vote per independent model
                seen_models[key].add(model)
                by_fact[key].append({
                    'fact': str(fact), 'model': model,
                    'quote': str(item.get('quote', '')) if isinstance(item, Mapping) else '',
                    'source_url': str(item.get('source_url', '')) if isinstance(item, Mapping) else '',
                })
        return by_fact

    def build(self, research_batches: Iterable[Mapping[str, Any]],
              *, event_id: str, task_type: str = 'fact_citation',
              split: str = 'development', synthetic: bool = True) -> list:
        batches = list(research_batches)
        outputs: list[dict[str, Any]] = []
        for batch in batches:
            if not isinstance(batch, Mapping):
                continue
            model = batch.get('model') or batch.get('model_id')
            inner = batch.get('outputs')
            if inner is not None:
                for item in inner:
                    item = dict(item)
                    item.setdefault('model', model)
                    outputs.append(item)
            else:
                outputs.append(dict(batch))
        if len({str(o.get('model') or o.get('model_id'))
                for o in outputs}) < self.min_models:
            # Insufficient independence: emit nothing, do not fabricate gold.
            self.difficult_pool.append({
                'grade': G4, 'reason': '独立模型数量不足，无法交叉验证',
                'event_id': event_id,
            })
            return []
        by_fact = self.cross_verify(outputs)
        cases: list = []
        for key, supporters in sorted(by_fact.items()):
            if len(supporters) < self.min_models:
                self.difficult_pool.append({
                    'grade': G4, 'reason': '事实未获足够独立来源支持',
                    'fact': supporters[0]['fact'], 'event_id': event_id,
                })
                continue
            quotes = {s['quote'] for s in supporters if s['quote']}
            if self.require_quote and not quotes:
                self.difficult_pool.append({
                    'grade': G4, 'reason': '交叉验证缺少原文引句',
                    'fact': supporters[0]['fact'], 'event_id': event_id,
                })
                continue
            fact_id = stable_hash(key)[:12]
            case = CaseSource(
                case_id=f'G4-{event_id}-{fact_id}', event_id=event_id,
                task_type=task_type, grade=G4,
                inputs={
                    'fact': supporters[0]['fact'],
                    'supporters': supporters,
                    'independent_model_count': len(
                        {s['model'] for s in supporters}),
                    'grade_family': 'silver', 'soft_label': True,
                    'silver_basis': 'multi_model_cross_verification',
                },
                expected={
                    'supported': True,
                    'consensus_fact': supporters[0]['fact'],
                    'soft_label': True,
                    'counts_as_gold_accuracy': False,
                },
                synthetic=synthetic,
                source_type='multi_model_research',
                evidence_status='cross_verified_silver',
            ).to_case(split=split)
            assert_not_gold(case)
            cases.append(case)
        return cases


class G5Builder:
    """Open creative preference via deterministic ensemble (Borda count)."""

    def __init__(self) -> None:
        self.difficult_pool: list[dict[str, Any]] = []

    def ensemble_ranking(self, rankings: Iterable[Mapping[str, Any]]
                         ) -> list[str]:
        scores: Counter[str] = Counter()
        options: set[str] = set()
        entries = list(rankings)
        n = max((len(r.get('ranking', [])) for r in entries), default=0)
        for r in entries:
            ranking = list(r.get('ranking', []))
            options.update(ranking)
            for idx, option in enumerate(ranking):
                scores[option] += (n - idx)  # Borda: higher rank -> more points
        # deterministic tie-break by option id
        return sorted(options, key=lambda o: (-scores[o], o))

    def build(self, rankings: Iterable[Mapping[str, Any]], *, event_id: str,
              task_type: str = 'creative_preference',
              split: str = 'development', synthetic: bool = True) -> list:
        entries = list(rankings)
        if len({str(r.get('model') or r.get('model_id')) for r in entries}) < 2:
            self.difficult_pool.append({
                'grade': G5, 'reason': '偏好集成至少需要 2 个独立模型',
                'event_id': event_id,
            })
            return []
        ranking = self.ensemble_ranking(entries)
        if not ranking:
            self.difficult_pool.append({
                'grade': G5, 'reason': '无候选创意', 'event_id': event_id})
            return []
        case = CaseSource(
            case_id=f'G5-{event_id}-{stable_hash(ranking)[:12]}',
            event_id=event_id, task_type=task_type, grade=G5,
            inputs={
                'candidate_ranking': ranking,
                'rankings': entries,
                'grade_family': 'silver', 'soft_label': True,
                'silver_basis': 'open_creative_preference_ensemble',
            },
            expected={
                'soft_preference': ranking[0],
                'soft_label': True,
                'counts_as_gold_accuracy': False,
                'note': '开放性偏好，无客观对错；不可用于认证金标准确率',
            },
            synthetic=synthetic,
            source_type='model_preference_ensemble',
            evidence_status='soft_label',
        ).to_case(split=split)
        assert_not_gold(case)
        return [case]


class SilverBuilder:
    """Public entry point; promotion to gold is intentionally forbidden."""

    def __init__(self, *, min_independent_models: int = 2) -> None:
        self.g4 = G4Builder(min_independent_models=min_independent_models)
        self.g5 = G5Builder()

    def build(self, *, research_batches: Iterable[Mapping[str, Any]] | None = None,
              rankings: Iterable[Mapping[str, Any]] | None = None,
              event_id: str, task_type_g4: str = 'fact_citation',
              task_type_g5: str = 'creative_preference',
              split: str = 'development', synthetic: bool = True
              ) -> SilverBuildResult:
        cases = []
        if research_batches:
            cases += self.g4.build(research_batches, event_id=event_id,
                                   task_type=task_type_g4, split=split,
                                   synthetic=synthetic)
        if rankings:
            cases += self.g5.build(rankings, event_id=event_id,
                                   task_type=task_type_g5, split=split,
                                   synthetic=synthetic)
        for case in cases:
            assert_not_gold(case)
        return SilverBuildResult(
            cases=cases,
            difficult_pool=self.g4.difficult_pool + self.g5.difficult_pool)

    def promote_to_gold(self, case: Any) -> None:
        """Deliberately forbidden: silver labels never become objective gold."""
        raise PermissionError(
            'G4/G5 银标软标签不可升级为客观金标（G1/G2/G3）')


__all__ = ['SilverBuilder', 'G4Builder', 'G5Builder', 'SilverBuildResult',
           'assert_not_gold', 'SILVER_GRADES']
