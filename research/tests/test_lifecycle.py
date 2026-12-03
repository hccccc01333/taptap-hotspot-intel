"""research.lifecycle 测试：引文存续检查与 stale 候选边界。"""
from __future__ import annotations

import unittest

from research.lifecycle import compare_versions
from research.model import CandidateFact

V1 = 'sha256:' + 'a' * 64
V2 = 'sha256:' + 'b' * 64


def make_fact(quote: str, *, page_version: str = V1, fact_id: str = 'f1') -> CandidateFact:
    return CandidateFact(fact_id=fact_id, question_id='window', text=quote, quote=quote,
                         capture_id='cap1', page_version=page_version,
                         source_url='https://x.cn/a', extraction='dom',
                         verified=True, verifier='deterministic-quote-v0.1')


class CompareTests(unittest.TestCase):
    def test_same_version_skips_staleness(self) -> None:
        report = compare_versions([make_fact('活动时间为2026年12月10日。')],
                                  event_id='e1', old_page_version=V1,
                                  new_page_version=V1,
                                  new_body='完全没有相关内容的正文。')
        self.assertFalse(report.version_changed)
        self.assertEqual(report.stale, ())
        self.assertEqual(len(report.present), 1)

    def test_quote_present_in_new_body(self) -> None:
        body = '活动时间为2026年12月10日。新增了一条说明。'
        report = compare_versions([make_fact('活动时间为2026年12月10日。')],
                                  event_id='e1', old_page_version=V1,
                                  new_page_version=V2, new_body=body)
        self.assertTrue(report.version_changed)
        self.assertEqual(len(report.present), 1)
        self.assertEqual(report.stale, ())

    def test_quote_missing_becomes_stale(self) -> None:
        body = '活动时间改为2027年1月20日。'
        report = compare_versions([make_fact('活动时间为2026年12月10日。')],
                                  event_id='e1', old_page_version=V1,
                                  new_page_version=V2, new_body=body)
        self.assertEqual(len(report.stale), 1)
        self.assertEqual(report.stale[0].status, 'stale')
        self.assertIn('不可见', report.stale[0].detail)

    def test_whitespace_normalised_match(self) -> None:
        body = '活动时间：2026 年 12 月 10 日 开启。'
        report = compare_versions([make_fact('活动时间：2026年12月10日开启。')],
                                  event_id='e1', old_page_version=V1,
                                  new_page_version=V2, new_body=body)
        self.assertEqual(len(report.present), 1)
        self.assertEqual(report.stale, ())

    def test_cross_version_fact_skipped(self) -> None:
        fact = make_fact('活动时间为2026年12月10日。', page_version=V2)
        report = compare_versions([fact], event_id='e1', old_page_version=V1,
                                  new_page_version=V2, new_body='无关正文。')
        self.assertEqual(report.present, ())
        self.assertEqual(report.stale, ())

    def test_report_serialisation(self) -> None:
        report = compare_versions([make_fact('活动时间为2026年12月10日。')],
                                  event_id='e1', old_page_version=V1,
                                  new_page_version=V2, new_body='活动时间改为2027年1月20日。')
        payload = report.as_dict()
        self.assertEqual(payload['schema'], 'research-lifecycle-v0.1')
        self.assertEqual(payload['stale'][0]['status'], 'stale')
        self.assertTrue(payload['note'])

    def test_invalid_arguments(self) -> None:
        with self.assertRaises(ValueError):
            compare_versions([make_fact('x')], event_id='', old_page_version=V1,
                             new_page_version=V2, new_body='正文')
        with self.assertRaises(ValueError):
            compare_versions([make_fact('x')], event_id='e', old_page_version=V1,
                             new_page_version='md5:abc', new_body='正文')
        with self.assertRaises(ValueError):
            compare_versions([make_fact('x')], event_id='e', old_page_version=V1,
                             new_page_version=V2, new_body='   ')


if __name__ == '__main__':
    unittest.main()
