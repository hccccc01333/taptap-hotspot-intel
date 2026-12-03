"""独立核验：候选事实的引文与页面版本是否真的对得上。

**核验边界（必须诚实）**：

- 本模块只做**确定性代理核验**：引文是否逐字出现在该页面版本的证据文本中、
  引文是否覆盖问题要求的答案形态（日期/数字/长度）、页面版本是否一致。
- 它**不判断**语义层面「这句话是否真的回答了问题」「这个说法是否属实」。
  后者需要人工或独立模型核验，且必须记录为 ``needs_review``，不能混入
  ``supported``。
- 核验只能把事实从「候选」推进为「通过确定性检查」，不能反向覆盖已有证据；
  失败记录只追加，不删除。

与 ``acquisition.model.EvidenceVerifier`` 协议的关系：本模块提供的是研究层
（事实级）核验，不是提取层（证据级）核验；两者都遵守「提取者不能给自己发
合格证」，所以 verifier 不接受提取动作传入的 ``verified`` 值。
"""
from __future__ import annotations

from dataclasses import replace
from typing import Sequence

from acquisition.model import DATE_RE, Evidence, Verification, now_iso, stable_id

from .model import CandidateFact, ResearchQuestion, normalize_text


class DeterministicFactVerifier:
    """可复现的引文核验器；不调用模型、不访问网络。"""

    verifier_id = 'deterministic-quote-v0.1'

    def verify(self, fact: CandidateFact, evidence: Evidence,
               question: ResearchQuestion | None = None) -> Verification:
        """核验一条候选事实；返回追加式核验记录（不修改原事实）。"""
        if not isinstance(fact, CandidateFact):
            raise TypeError('fact 必须是 CandidateFact')
        if not isinstance(evidence, Evidence):
            raise TypeError('evidence 必须是 acquisition.model.Evidence')

        detail_parts: list[str] = []
        status = 'supported'

        # 1) 页面版本必须一致：引文只能绑定它来源的那个页面快照。
        if fact.page_version != evidence.page_version:
            status = 'unsupported'
            detail_parts.append(
                f'页面版本不一致：fact={fact.page_version} evidence={evidence.page_version}')

        # 2) 引文必须逐字出现在证据文本中（只做空白归一，不改写）。
        quote = normalize_text(fact.quote)
        body = normalize_text(evidence.text)
        if not quote:
            status = 'unsupported'
            detail_parts.append('引文为空')
        elif quote not in body:
            status = 'unsupported'
            detail_parts.append('引文未在证据文本中逐字出现（可能是改写或跨句拼接）')
        else:
            detail_parts.append('引文逐字出现')

        # 3) 答案形态必须相符：日期问题必须含日期，数字问题必须含数字。
        if question is not None and status == 'supported':
            if question.kind == 'date' and not DATE_RE.search(quote):
                status = 'insufficient'
                detail_parts.append('问题要求日期，但引文不含可识别日期')
            elif question.kind == 'count' and not any(ch.isdigit() for ch in quote):
                status = 'insufficient'
                detail_parts.append('问题要求数量，但引文不含数字')

        # 4) 提取通道是视觉转录时，永远不能置为 supported：OCR/VLM 结果需人工对照。
        if evidence.extraction in ('ocr', 'vlm') and status == 'supported':
            status = 'needs_review'
            detail_parts.append(
                f'提取通道为 {evidence.extraction}：视觉转录需人工对照截图，'
                '确定性核验不足以支持事实')

        verification_id = stable_id('verification_', {
            'capture_id': fact.capture_id, 'quote': fact.quote,
            'verifier': self.verifier_id})
        return Verification(
            verification_id=verification_id, capture_id=fact.capture_id,
            status=status, verifier=self.verifier_id,
            detail='；'.join(detail_parts), claim=fact.text, at=now_iso())

    def apply(self, fact: CandidateFact, verification: Verification) -> CandidateFact:
        """按核验结果给出事实的最终状态；不删除原事实，只标记。"""
        if verification.status == 'supported':
            return replace(fact, verified=True, verifier=verification.verifier,
                           note=verification.detail)
        return replace(fact, verified=False, verifier=verification.verifier,
                       note=verification.detail)


def verify_facts(facts: Sequence[CandidateFact],
                 evidence_by_capture: dict[str, Evidence],
                 questions: dict[str, ResearchQuestion],
                 *, verifier: DeterministicFactVerifier | None = None
                 ) -> tuple[tuple[CandidateFact, ...], tuple[Verification, ...]]:
    """批量核验；缺失证据的事实不置真，返回原事实与 ``insufficient`` 记录。"""
    verifier = verifier or DeterministicFactVerifier()
    updated: list[CandidateFact] = []
    records: list[Verification] = []
    for fact in facts:
        evidence = evidence_by_capture.get(fact.capture_id)
        question = questions.get(fact.question_id)
        if evidence is None:
            record = Verification(
                verification_id=stable_id('verification_', {
                    'capture_id': fact.capture_id, 'missing': True}),
                capture_id=fact.capture_id, status='insufficient',
                verifier=verifier.verifier_id,
                detail='核验时找不到对应证据（可能来自不同存储或已被清理）',
                claim=fact.text, at=now_iso())
            records.append(record)
            updated.append(replace(fact, verified=False,
                                   verifier=verifier.verifier_id,
                                   note=record.detail))
            continue
        record = verifier.verify(fact, evidence, question)
        records.append(record)
        updated.append(verifier.apply(fact, record))
    return tuple(updated), tuple(records)


__all__ = ['DeterministicFactVerifier', 'verify_facts']
