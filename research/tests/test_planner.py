"""research.planner 测试：模板、来源推导与失败边界（不调用模型）。"""
from __future__ import annotations

import unittest

from research.model import CandidateSource, ResearchLead
from research.planner import (
    PlannerError,
    TemplatePlanner,
    lead_from_text,
    normalize_event_type,
    plan_with_template,
    sources_from_lead,
    template_for,
)


class EventTypeTests(unittest.TestCase):
    def test_aliases(self) -> None:
        self.assertEqual(normalize_event_type('联动'), 'collab')
        self.assertEqual(normalize_event_type('版本更新'), 'patch')
        self.assertEqual(normalize_event_type('争议'), 'controversy')
        self.assertEqual(normalize_event_type('industry'), 'industry')

    def test_unknown_falls_back_to_event(self) -> None:
        self.assertEqual(normalize_event_type('某种未知类型'), 'event')
        self.assertEqual(normalize_event_type(''), 'event')

    def test_templates_have_p0_and_unique_ids(self) -> None:
        for event_type in ('collab', 'patch', 'event', 'controversy', 'industry'):
            template = template_for(event_type)
            ids = [item['id'] for item in template]
            self.assertEqual(len(ids), len(set(ids)), event_type)
            self.assertTrue(any(item['priority'] == 'p0' for item in template), event_type)


class SourceTests(unittest.TestCase):
    def test_sources_from_lead_requires_urls(self) -> None:
        lead = ResearchLead(lead_id='l1', title='线索')
        with self.assertRaises(PlannerError):
            sources_from_lead(lead)

    def test_sources_from_lead_derives_hosts(self) -> None:
        lead = ResearchLead(lead_id='l1', title='线索',
                            source_urls=('https://www.taptap.cn/a', 'https://news.example.com/b'))
        sources = sources_from_lead(lead, roles=('official', 'media'))
        self.assertEqual([item.source_id for item in sources], ['src1', 'src2'])
        self.assertEqual(sources[0].allowed_hosts, ('www.taptap.cn',))
        self.assertEqual(sources[1].role, 'media')


class PlanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.lead = ResearchLead(lead_id='l1', title='海风灯塔活动公告',
                                 event_type='event',
                                 source_urls=('https://www.taptap.cn/example/notice',))

    def test_plan_has_required_questions(self) -> None:
        plan = plan_with_template(self.lead)
        self.assertEqual(plan.planner, 'template')
        self.assertEqual(len(plan.sources), 1)
        self.assertTrue(plan.required_questions)
        self.assertTrue(all(item.required for item in plan.required_questions))
        self.assertTrue(any(not item.required for item in plan.questions),
                        '模板应至少含一个可选问题（p2）')

    def test_question_ids_unique_and_known(self) -> None:
        plan = plan_with_template(self.lead)
        ids = [item.question_id for item in plan.questions]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(plan.sources[0].expected, ())

    def test_explicit_sources_override(self) -> None:
        source = CandidateSource(source_id='manual', url='https://example.org/x',
                                 role='media', allowed_hosts=('example.org',))
        plan = TemplatePlanner().plan(self.lead, sources=(source,))
        self.assertEqual([item.source_id for item in plan.sources], ['manual'])

    def test_no_sources_raises(self) -> None:
        lead = ResearchLead(lead_id='l2', title='无线索来源')
        with self.assertRaises(PlannerError):
            TemplatePlanner().plan(lead)

    def test_collab_uses_collab_template(self) -> None:
        lead = ResearchLead(lead_id='l3', title='联动爆料', event_type='collab',
                            source_urls=('https://www.taptap.cn/x',))
        plan = plan_with_template(lead)
        ids = [item.question_id for item in plan.questions]
        self.assertIn('partner', ids)
        self.assertIn('risk', ids)

    def test_plan_is_deterministic_for_same_lead(self) -> None:
        first = plan_with_template(self.lead)
        second = plan_with_template(self.lead)
        self.assertEqual(first.fingerprint(), second.fingerprint())


class RelaxRequiredTests(unittest.TestCase):
    def _plan(self, event_type: str, relax: bool = True):
        lead = ResearchLead(lead_id='l_relax', title='海风灯塔主题活动公告',
                            event_type=event_type,
                            source_urls=('https://www.taptap.cn/x',))
        return plan_with_template(lead, relax_required=relax)

    def test_event_template_relaxes_missing_questions(self) -> None:
        plan = self._plan('event')
        by_id = {item.question_id: item for item in plan.questions}
        self.assertFalse(by_id['participation'].required)
        self.assertFalse(by_id['rewards'].required)
        self.assertTrue(by_id['confirmed'].required)
        self.assertTrue(by_id['window'].required)
        relaxed = {item['question_id'] for item in plan.trimmed}
        self.assertEqual(relaxed, {'participation', 'rewards'})

    def test_questions_are_kept_not_deleted(self) -> None:
        plan = self._plan('event')
        by_id = {item.question_id: item for item in plan.questions}
        self.assertIn('rewards', by_id)
        self.assertTrue(by_id['rewards'].applicable)
        self.assertIn('放宽为可选', by_id['rewards'].note)

    def test_collab_keeps_participation_required(self) -> None:
        plan = self._plan('collab')
        by_id = {item.question_id: item for item in plan.questions}
        self.assertTrue(by_id['participation'].required)
        self.assertFalse(by_id['risk'].required)

    def test_default_keeps_required(self) -> None:
        plan = self._plan('event', relax=False)
        by_id = {item.question_id: item for item in plan.questions}
        self.assertTrue(by_id['participation'].required)
        self.assertTrue(by_id['rewards'].required)


class ExpandPolicyTests(unittest.TestCase):
    def test_should_expand_modes(self) -> None:
        from research.planner import should_expand
        self.assertTrue(should_expand('event', 'all'))
        self.assertTrue(should_expand('event', 'tuned'))
        self.assertFalse(should_expand('controversy', 'tuned'))
        self.assertFalse(should_expand('event', 'none'))
        with self.assertRaises(ValueError):
            should_expand('event', 'unknown')

    def test_tuned_policy_skips_controversy(self) -> None:
        lead = ResearchLead(lead_id='l_pol', title='某游戏皮肤被指抄袭',
                            event_type='controversy',
                            source_urls=('https://www.taptap.cn/x',))
        tuned = plan_with_template(lead, expand=True, expand_policy='tuned')
        all_plan = plan_with_template(lead, expand=True, expand_policy='all')
        plain = plan_with_template(lead, expand=False)
        tuned_kw = {item.question_id: item.keywords for item in tuned.questions}
        all_kw = {item.question_id: item.keywords for item in all_plan.questions}
        plain_kw = {item.question_id: item.keywords for item in plain.questions}
        self.assertNotEqual(tuned_kw, all_kw, 'controversy 下 tuned 不应扩展')
        self.assertEqual(tuned_kw, plain_kw, 'tuned 应退化为无扩展')

    def test_tuned_keeps_expansion_for_event(self) -> None:
        lead = ResearchLead(lead_id='l_evt', title='海风灯塔主题活动公告',
                            event_type='event',
                            source_urls=('https://www.taptap.cn/x',))
        tuned = plan_with_template(lead, expand=True, expand_policy='tuned')
        all_plan = plan_with_template(lead, expand=True, expand_policy='all')
        tuned_kw = {item.question_id: item.keywords for item in tuned.questions}
        all_kw = {item.question_id: item.keywords for item in all_plan.questions}
        self.assertEqual(tuned_kw, all_kw)


class LeadFromTextTests(unittest.TestCase):
    def test_builds_lead_with_urls(self) -> None:
        lead = lead_from_text('标题行\n补充说明', urls=('https://a.com/x',),
                              event_type='event')
        self.assertEqual(lead.title, '标题行')
        self.assertEqual(lead.source_urls, ('https://a.com/x',))
        self.assertTrue(lead.lead_id.startswith('lead_'))

    def test_empty_text_rejected(self) -> None:
        with self.assertRaises(PlannerError):
            lead_from_text('   ')


class TrimTests(unittest.TestCase):
    def _plan(self, title: str, description: str = '', event_type: str = 'event'):
        lead = ResearchLead(lead_id='l_trim', title=title, description=description,
                            event_type=event_type,
                            source_urls=('https://www.taptap.cn/x',))
        return plan_with_template(lead)

    def test_activity_wording_never_trims(self) -> None:
        plan = self._plan('海风灯塔主题活动公告')
        self.assertEqual(plan.trimmed, ())
        self.assertTrue(all(item.applicable for item in plan.questions))

    def test_leak_rumor_trims_participation_and_rewards(self) -> None:
        plan = self._plan('还有重女？蔚蓝档案新学生爆料')
        trimmed = {item['question_id'] for item in plan.trimmed}
        self.assertEqual(trimmed, {'participation', 'rewards'})
        by_id = {item.question_id: item for item in plan.questions}
        self.assertFalse(by_id['participation'].applicable)
        self.assertFalse(by_id['rewards'].applicable)
        self.assertNotIn('participation',
                         [item.question_id for item in plan.required_questions])
        # 问题本身仍保留在计划里，便于复查。
        self.assertIn('participation', by_id)

    def test_revenue_report_trims_more(self) -> None:
        plan = self._plan('燕云十六声营收上榜，畅销榜排名第9')
        trimmed = {item['question_id'] for item in plan.trimmed}
        self.assertEqual(trimmed, {'participation', 'rewards', 'player_voice'})

    def test_controversy_clue_with_event_template_trims_activity_questions(self) -> None:
        plan = self._plan('某游戏皮肤被指抄袭，官方回应争议', event_type='event')
        trimmed = {item['question_id'] for item in plan.trimmed}
        self.assertEqual(trimmed, {'participation', 'rewards'})

    def test_controversy_template_has_no_activity_questions(self) -> None:
        plan = self._plan('某游戏皮肤被抄袭争议', event_type='controversy')
        ids = {item.question_id for item in plan.questions}
        self.assertNotIn('participation', ids)
        self.assertNotIn('rewards', ids)
        self.assertEqual(plan.trimmed, ())

    def test_expand_can_be_disabled(self) -> None:
        lead = ResearchLead(lead_id='l_exp', title='海风灯塔主题活动公告',
                            event_type='event',
                            source_urls=('https://www.taptap.cn/x',))
        expanded = plan_with_template(lead, expand=True)
        plain = plan_with_template(lead, expand=False)
        expanded_kw = {item.question_id: item.keywords for item in expanded.questions}
        plain_kw = {item.question_id: item.keywords for item in plain.questions}
        self.assertGreater(len(expanded_kw['participation']),
                           len(plain_kw['participation']))
        self.assertEqual(plain_kw['participation'], ('参与', '报名', '方式'))

    def test_trim_reason_is_recorded(self) -> None:
        plan = self._plan('新角色爆料')
        self.assertTrue(plan.trimmed)
        self.assertTrue(all(item.get('reason') for item in plan.trimmed))
        by_id = {item.question_id: item for item in plan.questions}
        self.assertIn('不适用于本线索', by_id['participation'].note)


if __name__ == '__main__':
    unittest.main()
