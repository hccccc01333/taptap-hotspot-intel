"""research.model 契约测试：问题映射、召回、状态机与序列化。"""
from __future__ import annotations

import unittest

from research.model import (
    RESEARCH_STOP_REASONS,
    CandidateFact,
    CandidateSource,
    QuestionState,
    ResearchLead,
    ResearchOutcome,
    ResearchPlan,
    ResearchQuestion,
    ResearchState,
    normalize_text,
    plan_digest,
    sentence_split,
)


def make_question(question_id: str = 'window', kind: str = 'date',
                  keywords: tuple[str, ...] = ()) -> ResearchQuestion:
    return ResearchQuestion(question_id=question_id, text='活动时间是什么？',
                            kind=kind, keywords=keywords)


def make_plan() -> ResearchPlan:
    lead = ResearchLead(lead_id='lead_1', title='合成活动', event_type='event')
    source = CandidateSource(source_id='src1', url='https://www.taptap.cn/example/a',
                             allowed_hosts=('www.taptap.cn',))
    return ResearchPlan(research_id='research_1', lead=lead,
                        questions=(make_question(), make_question('confirmed', 'presence',
                                                                  ('官方',))),
                        sources=(source,))


class QuestionTests(unittest.TestCase):
    def test_to_objective_maps_id_and_kind(self) -> None:
        question = make_question()
        objective = question.to_objective()
        self.assertEqual(objective.objective_id, 'window')
        self.assertEqual(objective.answer_kind, 'date')
        self.assertTrue(objective.required)

    def test_optional_question_is_not_required(self) -> None:
        question = ResearchQuestion(question_id='q1', text='补充信息?',
                                    priority='p2', required=False)
        self.assertFalse(question.to_objective().required)

    def test_date_matches_ignores_keywords(self) -> None:
        question = make_question('window', 'date', ('开始',))
        # 日期形态本身是强召回：不含关键词也应命中。
        self.assertTrue(question.matches('活动时间：2026年12月10日。'))

    def test_text_requires_keyword(self) -> None:
        question = make_question('participation', 'text', ('参与', '报名'))
        self.assertFalse(question.matches('本次活动由官方公布。'))
        self.assertTrue(question.matches('参与方式为每日登录完成任务。'))

    def test_presence_without_keywords_is_loose(self) -> None:
        question = make_question('confirmed', 'presence', ())
        self.assertTrue(question.matches('官方公布'))

    def test_count_matches_digits(self) -> None:
        question = make_question('rewards', 'count')
        self.assertTrue(question.matches('共 5 枚徽章'))

    def test_invalid_kind_rejected(self) -> None:
        with self.assertRaises(ValueError):
            ResearchQuestion(question_id='q', text='?', kind='float')


class LeadAndSourceTests(unittest.TestCase):
    def test_source_requires_https(self) -> None:
        with self.assertRaises(ValueError):
            CandidateSource(source_id='s1', url='http://example.com/a')

    def test_lead_requires_title(self) -> None:
        with self.assertRaises(ValueError):
            ResearchLead(lead_id='l1', title='')

    def test_source_host_derived(self) -> None:
        source = CandidateSource(source_id='s1', url='https://www.taptap.cn/x')
        self.assertEqual(source.host, 'www.taptap.cn')


class PlanTests(unittest.TestCase):
    def test_duplicate_question_rejected(self) -> None:
        lead = ResearchLead(lead_id='l', title='t')
        source = CandidateSource(source_id='s', url='https://a.com/x')
        with self.assertRaises(ValueError):
            ResearchPlan(research_id='r', lead=lead,
                         questions=(make_question('q'), make_question('q')),
                         sources=(source,))

    def test_expected_unknown_question_rejected(self) -> None:
        lead = ResearchLead(lead_id='l', title='t')
        source = CandidateSource(source_id='s', url='https://a.com/x',
                                 expected=('missing',))
        with self.assertRaises(ValueError):
            ResearchPlan(research_id='r', lead=lead,
                         questions=(make_question(),), sources=(source,))

    def test_fingerprint_stable_across_created_at(self) -> None:
        plan = make_plan()
        same = ResearchPlan(research_id='research_1', lead=plan.lead,
                            questions=plan.questions, sources=plan.sources,
                            planner=plan.planner, created_at='2026-01-01T00:00:00+08:00')
        self.assertEqual(plan.fingerprint(), same.fingerprint())
        self.assertEqual(plan_digest(plan), plan_digest(same))


class StateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plan = make_plan()
        self.state = ResearchState(research_id='research_1', plan=self.plan)

    def test_new_state_all_open(self) -> None:
        self.assertEqual(len(self.state.open_all()), 2)
        self.assertFalse(self.state.done())

    def test_mark_covered_then_done(self) -> None:
        self.state.mark_covered('window', ['c1'], source_id='src1')
        self.state.mark_covered('confirmed', ['c2'], source_id='src1')
        self.assertTrue(self.state.done())
        self.assertEqual(self.state.satisfied_required(), 2)
        self.assertNotIn('window', [q.question_id for q in self.state.open_all()])

    def test_insufficient_keeps_open(self) -> None:
        self.state.mark_insufficient('window', '未取得日期', source_id='src1')
        state = self.state.question('window')
        self.assertEqual(state.status, 'insufficient')
        self.assertEqual(state.attempts, 1)
        self.assertIn('window', [q.question_id for q in self.state.open_all()])

    def test_covered_not_downgraded_by_insufficient(self) -> None:
        self.state.mark_covered('window', ['c1'])
        self.state.mark_insufficient('window', '后续来源无新证据')
        self.assertEqual(self.state.question('window').status, 'covered')

    def test_record_run_accumulates_cost(self) -> None:
        self.state.record_run('src1', task_id='t1', status='succeeded',
                              stop_reason='objectives_covered', gap=None,
                              cost={'units': 3, 'captures': 1, 'ocr_calls': 0,
                                    'vlm_calls': 0}, evidence_count=2)
        self.state.record_run('src2', task_id='t2', status='failed',
                              stop_reason='open_failed', gap='open_failed',
                              cost={'units': 2}, evidence_count=0)
        self.assertEqual(self.state.spent['units'], 5)
        self.assertEqual(self.state.spent['captures'], 1)
        self.assertEqual(len(self.state.source_runs), 2)

    def test_round_trip(self) -> None:
        self.state.mark_covered('window', ['c1'], source_id='src1')
        self.state.record_run('src1', task_id='t1', status='succeeded',
                              stop_reason='objectives_covered', gap=None,
                              cost={'units': 1}, evidence_count=1)
        payload = self.state.as_dict()
        restored = ResearchState.from_dict(payload)
        self.assertEqual(restored.research_id, self.state.research_id)
        self.assertEqual(restored.question('window').status, 'covered')
        self.assertEqual(restored.spent['units'], 1)
        self.assertEqual(restored.plan.fingerprint(), self.plan.fingerprint())


class OutcomeTests(unittest.TestCase):
    def test_unknown_stop_reason_rejected(self) -> None:
        plan = make_plan()
        with self.assertRaises(ValueError):
            ResearchOutcome(research_id='r', plan=plan, questions=(), facts=(),
                            unknowns=(), sources_attempted=(), stop_reason='whatever',
                            cost={})

    def test_stop_reasons_frozen(self) -> None:
        self.assertIn('questions_covered', RESEARCH_STOP_REASONS)
        self.assertIn('budget_exhausted', RESEARCH_STOP_REASONS)

    def test_verified_requires_verifier(self) -> None:
        with self.assertRaises(ValueError):
            CandidateFact(fact_id='f1', question_id='q', text='t', quote='q',
                          capture_id='c1', page_version='sha256:x', source_url='',
                          extraction='dom', verified=True)

    def test_verified_facts_filter(self) -> None:
        ok = CandidateFact(fact_id='f1', question_id='q', text='t', quote='q',
                           capture_id='c1', page_version='sha256:x', source_url='',
                           extraction='dom', verified=True, verifier='v')
        pending = CandidateFact(fact_id='f2', question_id='q', text='t2', quote='q2',
                                capture_id='c2', page_version='sha256:x', source_url='',
                                extraction='ocr')
        plan = make_plan()
        outcome = ResearchOutcome(research_id='r', plan=plan, questions=(), facts=(ok, pending),
                                  unknowns=(), sources_attempted=(), stop_reason='questions_covered',
                                  cost={})
        self.assertEqual([item.fact_id for item in outcome.verified_facts], ['f1'])


class ExpansionTests(unittest.TestCase):
    def test_expand_keywords_keeps_order_and_dedupes(self) -> None:
        from research.model import expand_keywords
        expanded = expand_keywords(('参与', '报名'))
        self.assertEqual(expanded[0], '参与')
        self.assertEqual(expanded[1], '报名')
        self.assertEqual(len(expanded), len(set(expanded)))
        self.assertIn('参加', expanded)

    def test_expand_is_single_level(self) -> None:
        from research.model import expand_keywords
        # 「版本」→ 更新/补丁；「更新」自己的近义词「改动」不应被递归带进来。
        expanded = expand_keywords(('版本',))
        self.assertIn('更新', expanded)
        self.assertNotIn('改动', expanded)

    def test_official_does_not_expand_to_formal(self) -> None:
        from research.model import expand_keywords
        # 回归：曾把「官方」扩展到「正式」，导致「正式开启」被误判为官方确认。
        self.assertNotIn('正式', expand_keywords(('官方',)))

    def test_blank_keywords_dropped(self) -> None:
        from research.model import expand_keywords
        self.assertEqual(expand_keywords(('', '  ', '奖励')), ('奖励', '福利', '礼包', '道具'))


class TextHelperTests(unittest.TestCase):
    def test_normalize_text_collapses_cjk_spaces(self) -> None:
        self.assertEqual(normalize_text('2026 年 12 月 10 日'), '2026年12月10日')
        self.assertEqual(normalize_text('a   b'), 'a b')

    def test_sentence_split_keeps_punctuation(self) -> None:
        parts = sentence_split('第一句。第二句！第三句')
        self.assertEqual(parts, ('第一句。', '第二句！', '第三句'))

    def test_question_state_rejects_unknown_status(self) -> None:
        with self.assertRaises(ValueError):
            QuestionState(question_id='q', status='maybe')


if __name__ == '__main__':
    unittest.main()
