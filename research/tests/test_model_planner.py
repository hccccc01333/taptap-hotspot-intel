"""research.model_planner 测试：JSON 解析、严格校验与回退边界（不触网）。"""
from __future__ import annotations

import unittest

from research.model import CandidateSource, ResearchLead
from research.model_planner import (
    MAX_QUESTIONS,
    ModelPlanner,
    ModelPlannerError,
    parse_questions,
)


def source() -> CandidateSource:
    return CandidateSource(source_id='src1', url='https://a.com/1',
                           allowed_hosts=('a.com',))


def lead() -> ResearchLead:
    return ResearchLead(lead_id='l1', title='海风灯塔活动公告', event_type='event')


VALID = {'questions': [
    {'id': 'deadline', 'text': '活动截止时间是什么？', 'kind': 'date',
     'priority': 'p0', 'keywords': ['截止', '时间']},
    {'id': 'rewards', 'text': '奖励是什么？', 'kind': 'text',
     'priority': 'p1', 'keywords': ['奖励']},
    {'id': 'extra', 'text': '补充信息？', 'kind': 'text',
     'priority': 'p2', 'keywords': []},
]}


class ParseTests(unittest.TestCase):
    def test_valid_payload(self) -> None:
        questions = parse_questions(VALID)
        self.assertEqual(len(questions), 3)
        self.assertTrue(questions[0].required)
        self.assertFalse(questions[2].required)  # p2 默认可选
        self.assertEqual(questions[0].keywords, ('截止', '时间'))
        self.assertEqual(questions[0].note, '模型规划')

    def test_rejects_missing_questions(self) -> None:
        with self.assertRaises(ModelPlannerError):
            parse_questions({})
        with self.assertRaises(ModelPlannerError):
            parse_questions({'questions': []})

    def test_rejects_too_many(self) -> None:
        items = [{'id': f'q{i}', 'text': '问题？', 'kind': 'text',
                  'priority': 'p1'} for i in range(MAX_QUESTIONS + 1)]
        with self.assertRaises(ModelPlannerError):
            parse_questions({'questions': items})

    def test_rejects_bad_id(self) -> None:
        for bad in ('Deadline', '中文id', 'a', 'q' * 45, '-lead'):
            payload = {'questions': [{'id': bad, 'text': '问题？',
                                      'kind': 'text', 'priority': 'p1'}]}
            with self.assertRaises(ModelPlannerError, msg=bad):
                parse_questions(payload)

    def test_rejects_duplicate_id(self) -> None:
        payload = {'questions': [
            {'id': 'same', 'text': 'a？', 'kind': 'text', 'priority': 'p1'},
            {'id': 'same', 'text': 'b？', 'kind': 'text', 'priority': 'p1'}]}
        with self.assertRaises(ModelPlannerError):
            parse_questions(payload)

    def test_rejects_bad_enums(self) -> None:
        for field, value in (('kind', 'number'), ('priority', 'p9')):
            item = {'id': 'q1', 'text': '问题？', 'kind': 'text', 'priority': 'p1'}
            item[field] = value
            with self.assertRaises(ModelPlannerError, msg=field):
                parse_questions({'questions': [item]})

    def test_rejects_non_bool_required(self) -> None:
        item = {'id': 'q1', 'text': '问题？', 'kind': 'text',
                'priority': 'p1', 'required': 'yes'}
        with self.assertRaises(ModelPlannerError):
            parse_questions({'questions': [item]})

    def test_rejects_long_keyword(self) -> None:
        item = {'id': 'q1', 'text': '问题？', 'kind': 'text',
                'priority': 'p1', 'keywords': ['这个关键词实在是太长了不适合召回']}
        with self.assertRaises(ModelPlannerError):
            parse_questions({'questions': [item]})


class ClientStub:
    model = 'opencode/stub'

    def __init__(self, output: str = '', error: Exception | None = None) -> None:
        self.output = output
        self.error = error
        self.prompts: list[str] = []

    def complete(self, prompt: str, *, timeout: float | None = None) -> str:
        self.prompts.append(prompt)
        if self.error is not None:
            raise self.error
        return self.output


class PlannerTests(unittest.TestCase):
    def test_plan_from_fenced_json(self) -> None:
        stub = ClientStub('```json\n' + __import__('json').dumps(VALID) + '\n```')
        plan, call = ModelPlanner(client=stub).plan(lead(), sources=[source()])
        self.assertEqual(plan.planner, 'model')
        self.assertEqual(len(plan.questions), 3)
        self.assertTrue(call.ok)
        self.assertIn('海风灯塔活动公告', stub.prompts[0])

    def test_client_error_becomes_planner_error(self) -> None:
        stub = ClientStub(error=RuntimeError('timeout'))
        with self.assertRaises(ModelPlannerError):
            ModelPlanner(client=stub).plan(lead(), sources=[source()])

    def test_invalid_json_becomes_planner_error(self) -> None:
        stub = ClientStub('这里没有 JSON')
        with self.assertRaises(ModelPlannerError):
            ModelPlanner(client=stub).plan(lead(), sources=[source()])

    def test_requires_sources(self) -> None:
        with self.assertRaises(ModelPlannerError):
            ModelPlanner(client=ClientStub('{}')).plan(lead())


if __name__ == '__main__':
    unittest.main()
