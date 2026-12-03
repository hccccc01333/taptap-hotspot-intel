"""research.verifier 测试：引文逐字、版本绑定、形态与视觉通道边界。"""
from __future__ import annotations

import unittest

from acquisition.model import Evidence
from research.model import CandidateFact, ResearchQuestion
from research.verifier import DeterministicFactVerifier, verify_facts


def make_evidence(text: str, *, page_version: str = 'sha256:' + 'a' * 64,
                  extraction: str = 'dom') -> Evidence:
    return Evidence(capture_id='cap1', page_version=page_version, region='article_body',
                    extraction=extraction, text=text, source_url='https://x.cn/a')


def make_fact(quote: str, *, page_version: str = 'sha256:' + 'a' * 64,
              extraction: str = 'dom', question_id: str = 'window') -> CandidateFact:
    return CandidateFact(fact_id='f1', question_id=question_id, text=quote, quote=quote,
                         capture_id='cap1', page_version=page_version,
                         source_url='https://x.cn/a', extraction=extraction)


class DeterministicVerifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.verifier = DeterministicFactVerifier()
        self.body = '活动时间为2026年12月10日至2026年12月31日。参与方式见活动规则。'

    def test_exact_quote_supported_for_dom(self) -> None:
        record = self.verifier.verify(make_fact('活动时间为2026年12月10日至2026年12月31日。'),
                                      make_evidence(self.body),
                                      ResearchQuestion(question_id='window', text='时间?',
                                                       kind='date'))
        self.assertEqual(record.status, 'supported')
        self.assertEqual(record.verifier, self.verifier.verifier_id)

    def test_rewritten_quote_unsupported(self) -> None:
        record = self.verifier.verify(make_fact('活动时间是2026年12月10日到31日。'),
                                      make_evidence(self.body),
                                      ResearchQuestion(question_id='window', text='时间?',
                                                       kind='date'))
        self.assertEqual(record.status, 'unsupported')
        self.assertIn('逐字出现', record.detail)

    def test_page_version_mismatch_unsupported(self) -> None:
        record = self.verifier.verify(
            make_fact('活动时间为2026年12月10日至2026年12月31日。',
                      page_version='sha256:' + 'b' * 64),
            make_evidence(self.body),
            ResearchQuestion(question_id='window', text='时间?', kind='date'))
        self.assertEqual(record.status, 'unsupported')
        self.assertIn('版本不一致', record.detail)

    def test_date_question_without_date_insufficient(self) -> None:
        body = '参与方式见活动规则页面。'
        record = self.verifier.verify(make_fact('参与方式见活动规则页面。'),
                                      make_evidence(body),
                                      ResearchQuestion(question_id='window', text='时间?',
                                                       kind='date'))
        self.assertEqual(record.status, 'insufficient')

    def test_ocr_never_supported(self) -> None:
        record = self.verifier.verify(make_fact('活动时间为2026年12月10日至2026年12月31日。',
                                                extraction='ocr'),
                                      make_evidence(self.body, extraction='ocr'),
                                      ResearchQuestion(question_id='window', text='时间?',
                                                       kind='date'))
        self.assertEqual(record.status, 'needs_review')
        self.assertIn('视觉转录', record.detail)

    def test_apply_sets_verified_only_on_supported(self) -> None:
        fact = make_fact('活动时间为2026年12月10日至2026年12月31日。')
        record = self.verifier.verify(fact, make_evidence(self.body))
        applied = self.verifier.apply(fact, record)
        self.assertTrue(applied.verified)
        self.assertEqual(applied.verifier, self.verifier.verifier_id)

        failed = self.verifier.verify(make_fact('改写过的句子。'), make_evidence(self.body))
        self.assertFalse(self.verifier.apply(make_fact('改写过的句子。'), failed).verified)

    def test_whitespace_normalisation_is_allowed(self) -> None:
        body = '活动时间：2026 年 12 月 10 日 开启。'
        record = self.verifier.verify(make_fact('活动时间：2026年12月10日开启。'),
                                      make_evidence(body))
        self.assertEqual(record.status, 'supported')


class BatchVerifyTests(unittest.TestCase):
    def test_missing_evidence_is_insufficient(self) -> None:
        facts = (make_fact('活动时间为2026年12月10日。'),)
        updated, records = verify_facts(facts, {}, {})
        self.assertEqual(len(updated), 1)
        self.assertFalse(updated[0].verified)
        self.assertEqual(records[0].status, 'insufficient')

    def test_batch_keeps_order(self) -> None:
        body = '活动时间为2026年12月10日。奖励为限定徽章。'
        facts = (make_fact('活动时间为2026年12月10日。'),
                 make_fact('奖励为限定徽章。', question_id='rewards'))
        updated, records = verify_facts(
            facts, {'cap1': make_evidence(body)},
            {'window': ResearchQuestion(question_id='window', text='时间?', kind='date'),
             'rewards': ResearchQuestion(question_id='rewards', text='奖励?',
                                         kind='text', keywords=('奖励',))})
        self.assertEqual([item.status for item in records], ['supported', 'supported'])
        self.assertTrue(all(item.verified for item in updated))


if __name__ == '__main__':
    unittest.main()
