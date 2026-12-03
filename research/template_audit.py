"""模板问题失败归因：区分「正文里确实没有」与「有但没有召回」。

评测只告诉我们「问题未覆盖」，但不说明原因。本模块对每个未覆盖问题做事后检查：

- **recall_miss**：正文里存在包含问题关键词的句子，却没有进入候选——通常是召回规则
  （关键词门槛、答案形态）过严；
- **no_content**：正文里找不到任何相关句子——模板问题对这类内容不适用，应该降低
  必答或标为 N/A；
- **date_only**：日期/数字类问题只在形态上找到候选，但缺少上下文，属于弱召回。

它是**事后启发式**，不是事实判断：命中「相关句子」不等于该句子回答了问题。
输出只用于改进模板，不改变已产出的研究结论。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence

from acquisition.model import DATE_RE

from .model import (
    ResearchQuestion,
    expand_keywords,
    normalize_text,
    sentence_split,
)

AUDIT_SCHEMA = 'research-template-audit-v0.1'
#: 归因类别：有相关句但未召回 / 正文无相关内容 / 只有形态证据。
AUDIT_KINDS = ('recall_miss', 'no_content', 'date_only')

#: 噪声过滤：与抽取阶段的判定保持同一语义（导航、版权、话题标签、元信息）。
_NOISE = ('©', '版权所有', 'copyright', '首页', '登录', '注册')


def _usable(sentence: str) -> bool:
    text = normalize_text(sentence)
    if len(text) < 6:
        return False
    lowered = text.lower()
    if any(token in lowered for token in _NOISE):
        return False
    if text.startswith('#'):
        return False
    return True


@dataclass(frozen=True)
class AuditFinding:
    question_id: str
    event_id: str
    event_type: str
    kind: str
    candidate: str = ''
    detail: str = ''

    def as_dict(self) -> dict[str, str]:
        return {'question_id': self.question_id, 'event_id': self.event_id,
                'event_type': self.event_type, 'kind': self.kind,
                'candidate': self.candidate, 'detail': self.detail}


def classify_unknown(question: ResearchQuestion, body: str) -> tuple[str, str]:
    """对单个未覆盖问题归因；返回 ``(kind, candidate_sentence)``。"""
    sentences = [item for item in sentence_split(body) if _usable(item)]
    keywords = expand_keywords(question.keywords)
    if keywords:
        for sentence in sentences:
            normalized = normalize_text(sentence)
            if any(normalize_text(word) in normalized for word in keywords):
                if question.kind == 'date' and not DATE_RE.search(normalized):
                    # 关键词命中但缺少日期：不是该问题的答案形态。
                    continue
                if question.kind == 'count' and not any(ch.isdigit() for ch in normalized):
                    continue
                return 'recall_miss', sentence
    if question.kind in ('date', 'count'):
        for sentence in sentences:
            normalized = normalize_text(sentence)
            if question.kind == 'date' and DATE_RE.search(normalized):
                return 'date_only', sentence
            if question.kind == 'count' and any(ch.isdigit() for ch in normalized):
                return 'date_only', sentence
    return 'no_content', ''


def audit_outcome(outcome: Any, body: str) -> list[AuditFinding]:
    """对一个研究产出的 unknowns 逐条归因。"""
    findings: list[AuditFinding] = []
    for question_id in outcome.unknowns:
        try:
            question = outcome.plan.question(question_id)
        except KeyError:
            continue
        kind, candidate = classify_unknown(question, body)
        findings.append(AuditFinding(
            question_id=question_id, event_id=outcome.plan.lead.lead_id,
            event_type=outcome.plan.lead.event_type or 'event',
            kind=kind, candidate=candidate[:160],
            detail='事后启发式：候选句不等于回答了问题'))
    return findings


def summarize(findings: Sequence[AuditFinding]) -> dict[str, dict[str, int]]:
    """按问题聚合归因计数与总计。"""
    summary: dict[str, dict[str, int]] = {}
    for finding in findings:
        bucket = summary.setdefault(finding.question_id,
                                    {'total': 0, 'recall_miss': 0,
                                     'no_content': 0, 'date_only': 0})
        bucket['total'] += 1
        bucket[finding.kind] = bucket.get(finding.kind, 0) + 1
    return dict(sorted(summary.items(), key=lambda item: -item[1]['total']))


def recommendations(summary: dict[str, dict[str, int]]) -> list[dict[str, Any]]:
    """根据归因给模板改进建议（只建议，不自动改模板）。"""
    rows: list[dict[str, Any]] = []
    for question_id, counts in summary.items():
        total = counts['total']
        if not total:
            continue
        recall = counts.get('recall_miss', 0) + counts.get('date_only', 0)
        no_content = counts.get('no_content', 0)
        if recall >= max(2, total * 0.5):
            action = '放宽召回：补近义词/降低关键词门槛，或检查答案形态判定'
        elif no_content >= max(2, total * 0.5):
            action = '降低必答或标 N/A：这类事件正文通常不含该信息'
        else:
            action = '样本不足：先扩样本再决定'
        rows.append({'question_id': question_id, 'total': total,
                     'recall_miss': counts.get('recall_miss', 0) + counts.get('date_only', 0),
                     'no_content': no_content, 'action': action})
    return rows


__all__ = ['AUDIT_KINDS', 'AUDIT_SCHEMA', 'AuditFinding', 'audit_outcome',
           'classify_unknown', 'recommendations', 'summarize']
