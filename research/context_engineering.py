"""V4.04 最小上下文工程：按任务检索证据片段、按预算分配、记录选择理由。

它回答一个问题：**给定一批证据与一组研究问题，有限上下文预算该怎么花？**

做法是确定性的：

1. 从证据正文切句，用问题关键词/形态做召回（与抽取同一套 ``matches`` 口径）；
2. 每个问题先保一条最高分片段（保证基本覆盖），剩余预算按分数补；
3. 入选片段必须逐字来自证据，不拼接、不改写；
4. 未入选的片段与未覆盖的问题如实记录，不假装已经有上下文。

**边界**：这是上下文**选择**，不是上下文**生成**；没有模型压缩、没有语义重排，
也不判断片段是否真的回答了问题。它替代的是「把所有正文一股脑塞进去」。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from acquisition.model import Evidence

from .model import (
    ResearchOutcome,
    ResearchQuestion,
    normalize_text,
    sentence_split,
)

CONTEXT_SCHEMA = 'research-context-card-v0.1'
#: 片段最短长度：低于它的句子通常是导航或标签，不作为上下文。
_MIN_SENTENCE_CHARS = 6
#: 超过该长度的句子在打分时被轻微惩罚（长句未必更相关）。
_LONG_SENTENCE = 120


@dataclass(frozen=True)
class ContextSlice:
    """一条入选的上下文片段：逐字来自证据，绑定问题与页面版本。

    ``served_questions`` 记录该片段能回答的问题：同一句话可以被多个问题共享，
    但在上下文里只出现一次，避免重复占用预算。
    """

    question_id: str
    text: str
    capture_id: str
    page_version: str
    source_url: str
    score: float
    reason: str
    served_questions: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {'question_id': self.question_id, 'text': self.text,
                'capture_id': self.capture_id, 'page_version': self.page_version,
                'source_url': self.source_url, 'score': round(self.score, 3),
                'reason': self.reason,
                'served_questions': list(self.served_questions)}


@dataclass(frozen=True)
class ContextCard:
    """一次上下文选择的结果；``dropped`` 记录没花出去的候选与原因。"""

    research_id: str
    budget_chars: int
    selected: tuple[ContextSlice, ...]
    dropped: tuple[dict[str, Any], ...]
    covered_questions: tuple[str, ...]
    uncovered_questions: tuple[str, ...]
    total_chars: int
    full_chars: int
    note: str = ''

    @property
    def compression_ratio(self) -> float:
        return round(self.total_chars / self.full_chars, 3) if self.full_chars else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            'schema': CONTEXT_SCHEMA,
            'research_id': self.research_id,
            'budget_chars': self.budget_chars,
            'selected': [item.as_dict() for item in self.selected],
            'dropped': list(self.dropped),
            'covered_questions': list(self.covered_questions),
            'uncovered_questions': list(self.uncovered_questions),
            'total_chars': self.total_chars,
            'full_chars': self.full_chars,
            'compression_ratio': self.compression_ratio,
            'note': self.note or ('确定性上下文选择：片段逐字来自证据，不拼接；'
                                  '未入选不等于不相关，只表示预算内未选'),
        }


EvidenceLookup = Callable[[str], Evidence | None]


def _score(question: ResearchQuestion, sentence: str) -> float:
    normalized = normalize_text(sentence)
    hits = sum(1 for keyword in question.keywords
               if normalize_text(keyword) and normalize_text(keyword) in normalized)
    penalty = max(0, len(normalized) - _LONG_SENTENCE) / 100
    return hits * 2.0 - penalty


def _usable(sentence: str) -> bool:
    text = normalize_text(sentence)
    if len(text) < _MIN_SENTENCE_CHARS:
        return False
    lowered = text.lower()
    if any(token in lowered for token in ('©', '版权所有', 'copyright')):
        return False
    if text.startswith('#'):
        return False
    return True


def build_context_card(outcome: ResearchOutcome, lookup: EvidenceLookup, *,
                       budget_chars: int = 4000,
                       min_per_question: int = 160) -> ContextCard:
    """为一次研究产出选择上下文片段。

    :param budget_chars: 上下文总字符预算（设计参数，不是模型 token 预算）。
    :param min_per_question: 每个问题至少保底的字符数；预算不足时仍尽量各保一条，
        并在 ``dropped`` 里记录超预算情况，不静默截断。
    """
    if not isinstance(outcome, ResearchOutcome):
        raise TypeError('outcome 必须是 ResearchOutcome')
    if budget_chars <= 0 or min_per_question <= 0:
        raise ValueError('预算与保底字符数必须为正')

    evidence_list: list[Evidence] = []
    full_chars = 0
    for capture_id in outcome.evidence_ids:
        evidence = lookup(capture_id)
        if evidence is None or not evidence.text.strip():
            continue
        evidence_list.append(evidence)
        full_chars += len(evidence.text)

    # 召回：每个问题在每条证据里找可回答的句子。
    by_question: dict[str, list[tuple[float, str, Evidence]]] = {}
    served: dict[tuple[str, str, str], set[str]] = {}
    scores: dict[tuple[str, str, str], float] = {}
    payloads: dict[tuple[str, str, str], tuple[str, Evidence]] = {}
    for question in outcome.plan.questions:
        if not question.applicable:
            continue
        for evidence in evidence_list:
            for sentence in sentence_split(evidence.text):
                if not _usable(sentence):
                    continue
                if not question.matches(sentence):
                    continue
                score = _score(question, sentence)
                by_question.setdefault(question.question_id, []).append(
                    (score, sentence, evidence))
                key = (evidence.capture_id, evidence.page_version, sentence)
                served.setdefault(key, set()).add(question.question_id)
                scores[key] = max(scores.get(key, score), score)
                payloads[key] = (sentence, evidence)

    selected: list[ContextSlice] = []
    selected_keys: set[tuple[str, str, str]] = set()
    used = 0
    covered: list[str] = []
    dropped: list[dict[str, Any]] = []

    # 第一轮：每个问题保一条最高分片段（保底覆盖优先于预算优化）。
    for question in outcome.plan.required_questions:
        candidates = by_question.get(question.question_id) or []
        if not candidates:
            continue
        # 只在该问题真正能回答的片段里选，且未被其它问题占用。
        keys = [key for key, questions in served.items()
                if question.question_id in questions and key not in selected_keys]
        if not keys:
            continue
        best_key = max(keys, key=lambda key: (scores[key], len(payloads[key][0])))
        sentence, evidence = payloads[best_key]
        selected_keys.add(best_key)
        selected.append(ContextSlice(
            question_id=question.question_id, text=sentence,
            capture_id=evidence.capture_id, page_version=evidence.page_version,
            source_url=evidence.source_url, score=scores[best_key],
            reason='问题保底：该问题最高分片段',
            served_questions=tuple(sorted(served[best_key]))))
        used += len(sentence)
        for served_id in served[best_key]:
            if served_id in {item.question_id for item in outcome.plan.required_questions} \
                    and served_id not in covered:
                covered.append(served_id)

    # 第二轮：剩余预算按分数补充，同一片段不重复出现。
    remaining = [key for key in served if key not in selected_keys]
    remaining.sort(key=lambda key: (-scores[key], payloads[key][0]))
    for key in remaining:
        sentence, evidence = payloads[key]
        if used + len(sentence) > budget_chars:
            dropped.append({'question_id': sorted(served[key])[0],
                            'text': sentence[:80],
                            'capture_id': evidence.capture_id,
                            'reason': 'budget_exhausted'})
            continue
        selected_keys.add(key)
        primary_question = sorted(served[key])[0]
        selected.append(ContextSlice(
            question_id=primary_question, text=sentence,
            capture_id=evidence.capture_id, page_version=evidence.page_version,
            source_url=evidence.source_url, score=scores[key],
            reason='剩余预算内的高分补充',
            served_questions=tuple(sorted(served[key]))))
        used += len(sentence)
        for served_id in served[key]:
            if served_id in {item.question_id for item in outcome.plan.required_questions} \
                    and served_id not in covered:
                covered.append(served_id)

    required_ids = [item.question_id for item in outcome.plan.required_questions]
    uncovered = [item for item in required_ids if item not in covered]
    note = ('确定性上下文选择：片段逐字来自证据，不拼接；'
            '未入选不等于不相关，只表示预算内未选')
    if used > budget_chars:
        note += f'；保底阶段已超预算（{used}/{budget_chars}），如实记录不截断'
    return ContextCard(research_id=outcome.research_id, budget_chars=budget_chars,
                       selected=tuple(selected), dropped=tuple(dropped),
                       covered_questions=tuple(covered),
                       uncovered_questions=tuple(uncovered),
                       total_chars=used, full_chars=full_chars, note=note)


__all__ = ['CONTEXT_SCHEMA', 'ContextCard', 'ContextSlice', 'build_context_card']
