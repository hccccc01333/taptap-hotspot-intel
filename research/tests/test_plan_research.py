"""research.planner.plan_research 测试：自动选择、回退与来源解析（模型用 stub）。"""
from __future__ import annotations

import unittest

from research.model import CandidateSource, ResearchLead
from research.planner import PlannerError, plan_research, resolve_sources


def lead() -> ResearchLead:
    return ResearchLead(lead_id='l1', title='海风灯塔活动公告', event_type='event',
                        source_urls=('https://a.com/1',))


VALID = ('{"questions":[{"id":"deadline","text":"活动截止时间是什么？",'
         '"kind":"date","priority":"p0","keywords":["截止"]}]}')


class StubClient:
    model = 'stub/model'

    def __init__(self, output: str = VALID, available: bool = True,
                 error: Exception | None = None) -> None:
        self.output = output
        self._available = available
        self.error = error
        self.calls = 0

    def available(self):
        return self._available, ('ok' if self._available else '未配置')

    def complete(self, prompt: str, *, timeout=None) -> str:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.output


class PlanResearchTests(unittest.TestCase):
    def test_model_plan_used_when_available(self) -> None:
        client = StubClient()
        plan, info = plan_research(lead(), client=client)
        self.assertEqual(info['planner'], 'model')
        self.assertEqual(plan.planner, 'model')
        self.assertEqual(plan.questions[0].question_id, 'deadline')
        self.assertEqual(client.calls, 1)

    def test_falls_back_to_template_on_model_error(self) -> None:
        client = StubClient(error=RuntimeError('boom'))
        plan, info = plan_research(lead(), client=client)
        self.assertEqual(info['planner'], 'template_fallback')
        self.assertIn('boom', info['model_error'])
        self.assertEqual(plan.planner, 'template')
        self.assertTrue(plan.questions)

    def test_falls_back_on_invalid_json(self) -> None:
        client = StubClient(output='不是 JSON')
        plan, info = plan_research(lead(), client=client)
        self.assertEqual(info['planner'], 'template_fallback')
        self.assertTrue(plan.questions)

    def test_unavailable_client_falls_back(self) -> None:
        client = StubClient(available=False)
        plan, info = plan_research(lead(), client=client)
        self.assertEqual(info['planner'], 'template_fallback')
        self.assertIn('不可用', info['model_error'])
        self.assertEqual(client.calls, 0)

    def test_no_client_is_pure_template(self) -> None:
        plan, info = plan_research(lead(), client=None)
        self.assertEqual(info['planner'], 'template')
        self.assertEqual(plan.planner, 'template')

    def test_fallback_preserves_trim_and_expand(self) -> None:
        client = StubClient(error=RuntimeError('x'))
        plan, _info = plan_research(lead(), client=client, expand=False)
        keywords = [q.keywords for q in plan.questions if q.question_id == 'participation']
        self.assertEqual(keywords[0], ('参与', '报名', '方式'))

    def test_model_needs_sources(self) -> None:
        lead_no_url = ResearchLead(lead_id='l2', title='无来源线索')
        client = StubClient()
        # 无来源时模型规划失败，模板回退也失败，最终抛 PlannerError。
        with self.assertRaises(PlannerError):
            plan_research(lead_no_url, client=client)


class ResolveSourcesTests(unittest.TestCase):
    def test_explicit_wins(self) -> None:
        source = CandidateSource(source_id='s1', url='https://b.com/2',
                                 allowed_hosts=('b.com',))
        resolved = resolve_sources(lead(), sources=[source])
        self.assertEqual(resolved[0].source_id, 's1')

    def test_lead_urls_used(self) -> None:
        resolved = resolve_sources(lead())
        self.assertEqual(resolved[0].url, 'https://a.com/1')

    def test_missing_sources_raises(self) -> None:
        with self.assertRaises(PlannerError):
            resolve_sources(ResearchLead(lead_id='x', title='无'))


if __name__ == '__main__':
    unittest.main()
