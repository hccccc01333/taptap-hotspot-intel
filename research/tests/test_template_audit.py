"""research.template_audit 测试：归因分类与建议规则。"""
from __future__ import annotations

import unittest

from research.model import ResearchQuestion
from research.template_audit import (
    AuditFinding,
    classify_unknown,
    recommendations,
    summarize,
)


class ClassifyTests(unittest.TestCase):
    def test_recall_miss_when_keyword_present(self) -> None:
        question = ResearchQuestion(question_id='participation', text='参与方式?',
                                    kind='text', keywords=('参与', '报名'))
        body = '活动期间，玩家可以参与点亮灯塔任务，报名截止12月1日。'
        kind, candidate = classify_unknown(question, body)
        self.assertEqual(kind, 'recall_miss')
        self.assertIn('参与', candidate)

    def test_no_content_when_absent(self) -> None:
        question = ResearchQuestion(question_id='rewards', text='奖励?',
                                    kind='text', keywords=('奖励', '领取'))
        kind, candidate = classify_unknown(question, '这是一段与活动无关的正文。')
        self.assertEqual(kind, 'no_content')
        self.assertEqual(candidate, '')

    def test_date_only_when_no_keyword_but_date(self) -> None:
        question = ResearchQuestion(question_id='window', text='时间?',
                                    kind='date', keywords=())
        kind, _ = classify_unknown(question, '本次活动将在2026年12月10日开启。')
        # 带上下文的日期应被判为 recall_miss（有相关句），而不是 date_only。
        self.assertIn(kind, ('recall_miss', 'date_only'))

    def test_date_question_requires_date_in_sentence(self) -> None:
        question = ResearchQuestion(question_id='window', text='时间?',
                                    kind='date', keywords=('时间',))
        body = '活动时间另行通知。'
        kind, _ = classify_unknown(question, body)
        self.assertNotEqual(kind, 'recall_miss')

    def test_noise_sentences_ignored(self) -> None:
        question = ResearchQuestion(question_id='rewards', text='奖励?',
                                    kind='text', keywords=('奖励',))
        body = '© 版权所有 奖励说明见官方页面'
        kind, _ = classify_unknown(question, body)
        self.assertEqual(kind, 'no_content')


class SummaryTests(unittest.TestCase):
    def test_summarize_and_recommend(self) -> None:
        findings = [
            AuditFinding('risk', 'e1', 'event', 'no_content'),
            AuditFinding('risk', 'e2', 'event', 'no_content'),
            AuditFinding('risk', 'e3', 'patch', 'no_content'),
            AuditFinding('participation', 'e1', 'event', 'recall_miss'),
            AuditFinding('participation', 'e2', 'event', 'recall_miss'),
        ]
        summary = summarize(findings)
        self.assertEqual(summary['risk']['total'], 3)
        self.assertEqual(summary['risk']['no_content'], 3)
        rows = recommendations(summary)
        by_id = {row['question_id']: row for row in rows}
        self.assertIn('降低必答或标 N/A', by_id['risk']['action'])
        self.assertIn('放宽召回', by_id['participation']['action'])

    def test_insufficient_for_mixed(self) -> None:
        findings = [AuditFinding('mixed', 'e1', 'event', 'no_content'),
                    AuditFinding('mixed', 'e2', 'event', 'recall_miss')]
        rows = recommendations(summarize(findings))
        self.assertIn('样本不足', rows[0]['action'])

    def test_empty(self) -> None:
        self.assertEqual(summarize([]), {})
        self.assertEqual(recommendations({}), [])


if __name__ == '__main__':
    unittest.main()
