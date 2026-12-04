"""V4.21 业务上下文桥的离线测试：预算、检索、压缩、坏条目与确定性。

不联网、不调用模型、不依赖运行时数据库；知识库读取只用仓库内 seed。
"""
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agent_v3.context_bridge import (
    BusinessContext,
    DEFAULT_BUDGET_CHARS,
    build_business_context,
)
from agent_v3.main_agent import business_context_prompt
from business_knowledge.agent_context import ENV_FLAG, prompt_context
from research.context_selector import select


def fact(item_id, text, source='example.com', date='2026-12-04', kind='fact', **extra):
    value = {'item_id': item_id, 'text': text, 'source': source,
             'date': date, 'kind': kind}
    value.update(extra)
    return value


def selected(item_id, text, source='example.com', date='2026-12-04'):
    return SimpleNamespace(item_id=item_id, text=text, source=source,
                           stage='unknown', kb='', date=date, kind='fact')


class ContextBridgeTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict('os.environ', {ENV_FLAG: '1'}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)

    # ------------------------------------------------------------ 空输入
    def test_empty_items_returns_empty_context(self):
        context = build_business_context('没有任何条目', items=[])
        self.assertIsInstance(context, BusinessContext)
        self.assertEqual(context.text, '')
        self.assertEqual(context.used_ids, ())
        self.assertEqual(context.budget_chars, DEFAULT_BUDGET_CHARS)
        self.assertEqual(context.gaps, ())

    def test_zero_budget_returns_before_loading_knowledge(self):
        with patch('agent_v3.context_bridge.load_units',
                   side_effect=AssertionError('预算为 0 不应读取知识库')):
            context = build_business_context('预约', budget_chars=0)
        self.assertEqual(context.as_dict(),
                         {'text': '', 'used_ids': [], 'budget_chars': 0, 'gaps': []})

    def test_invalid_budget_is_rejected(self):
        for value in (-1, True, 700.0, '700'):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    build_business_context('预约', budget_chars=value, items=[])

    def test_items_must_be_a_sequence(self):
        for value in ('abc', b'abc', {'text': 'x', 'source': 'y'}):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    build_business_context('预约', items=value)

    def test_env_switch_disables_injection(self):
        with patch.dict('os.environ', {ENV_FLAG: '0'}, clear=False):
            context = build_business_context(
                '预约', items=[fact('a', '预约转化需要单独统计。')])
        self.assertEqual(context.text, '')
        self.assertEqual(context.used_ids, ())

    # ------------------------------------------------------------ 检索与来源
    def test_real_seed_retrieval_is_cited_and_bounded(self):
        context = build_business_context('首次开放预约和首发时，首页推荐会给出多少曝光？')
        self.assertLessEqual(len(context.text), DEFAULT_BUDGET_CHARS)
        self.assertGreater(len(context.text), 0)
        self.assertIn('TAP-DIST-001', context.used_ids)
        self.assertEqual(context.used_ids[0], 'TAP-DIST-001')
        self.assertIn('[TAP-DIST-001][KB02/reservation]', context.text)
        self.assertIn('（来源：developer.taptap.cn；2026-12-03）', context.text)
        self.assertEqual(context.gaps, ())

    def test_every_output_line_carries_a_source(self):
        context = build_business_context(
            '预约转化', budget_chars=400,
            items=[fact('a', '预约转化按曝光到预约单独统计。'),
                   fact('b', '测试招募需要审核，资源位按热度排序。', source='b.example')])
        lines = context.text.splitlines()
        self.assertTrue(lines)
        for line in lines:
            self.assertRegex(line, r'^- \[[^\]]+\].+（来源：[^）]+）$')

    def test_question_guides_which_item_fits(self):
        items = [
            fact('a', '预约转化口径：曝光到预约需单独统计。', kind='fact'),
            fact('b', '社区发帖需要遵守版规并接受审核。', kind='fact'),
        ]
        context = build_business_context('预约转化口径', budget_chars=60, items=items)
        self.assertEqual(context.used_ids, ('a',))
        self.assertIn('预约转化口径', context.text)

    def test_event_facts_from_topic_join_the_pool(self):
        topic = {
            'title': '感谢庆典直播公布奖励发放时间',
            'evidence': [{
                'evidence_id': 'e1', 'title': '感谢庆典直播',
                'body': '官方在庆典直播中公布奖励发放时间与领取入口。',
                'platform': 'taptap', 'url': 'https://www.taptap.cn/moment/1',
                'published_at': '2026-12-04T10:00:00+08:00',
            }],
        }
        with patch('agent_v3.context_bridge._knowledge_entries', return_value=[]):
            context = build_business_context(topic, budget_chars=300)
        self.assertIn('ev:e1', context.used_ids)
        self.assertIn('来源：taptap / www.taptap.cn', context.text)
        self.assertIn('2026-12-04', context.text)
        self.assertEqual(context.gaps, ())

    def test_event_fact_and_knowledge_share_one_pool(self):
        topic = {
            'title': '感谢庆典直播公布奖励发放时间',
            'research_questions': ['庆典直播的奖励发放时间是什么时候？'],
            'evidence': [{
                'evidence_id': 'e1', 'title': '感谢庆典直播',
                'body': '官方在庆典直播中公布奖励发放时间与领取入口，玩家可在活动页面查看。',
                'platform': 'taptap', 'url': 'https://www.taptap.cn/moment/1',
                'published_at': '2026-12-04T10:00:00+08:00',
            }],
        }
        context = build_business_context(topic, budget_chars=DEFAULT_BUDGET_CHARS)
        self.assertEqual(context.used_ids[0], 'ev:e1')
        self.assertTrue(any(item_id.startswith('TAP-') for item_id in context.used_ids))
        self.assertIn('庆典直播', context.text)
        self.assertIn('（来源：', context.text)

    def test_missing_knowledge_seed_returns_empty_with_gap(self):
        with patch('agent_v3.context_bridge.DEFAULT_SEED', Path('no/such/seed.jsonl')):
            context = build_business_context({'title': '预约'})
        self.assertEqual(context.text, '')
        self.assertEqual(context.used_ids, ())
        self.assertEqual(len(context.gaps), 1)
        self.assertEqual(context.gaps[0]['kind'], 'knowledge_unavailable')

    # ------------------------------------------------------------ 预算与压缩
    def test_budget_is_a_hard_cap_and_items_are_not_half_cut(self):
        items = [fact('a', '预约里程碑按阶段解锁奖励，详情页自动展示进度。'),
                 fact('b', '里程碑奖励每档只能配置一次，修改会重置进度。', source='b.example'),
                 fact('c', '测试招募页按热度与结束时间排序。', source='c.example')]
        context = build_business_context('预约里程碑奖励', budget_chars=100, items=items)
        self.assertLessEqual(len(context.text), 100)
        lines = context.text.splitlines()
        self.assertTrue(1 <= len(lines) < len(items))
        for line in lines:
            self.assertTrue(line.endswith('）'))

    def test_oversized_first_item_is_dropped_whole(self):
        text = '预约规则说明' + '很长的单句内容' * 40 + '。'
        context = build_business_context('预约规则', budget_chars=60,
                                         items=[fact('a', text)])
        self.assertEqual(context.text, '')
        self.assertEqual(context.used_ids, ())

    def test_long_entry_is_compressed_without_truncating_sentences(self):
        filler = '这一段是页面导航与版权说明，用于填充长度但不包含问题关键词，也不提供任何规则信息。' * 3
        text = ('首次开放预约时系统自动在首页推荐给予曝光倾斜。'
                '版本更新或重复发布不适用首曝扶持，倾斜幅度不是固定曝光承诺。'
                + filler)
        context = build_business_context('首页推荐曝光倾斜 版本更新 首曝扶持',
                                         budget_chars=500,
                                         items=[fact('a', text, kind='mechanism')])
        self.assertIn('首次开放预约时系统自动在首页推荐给予曝光倾斜。', context.text)
        self.assertIn('版本更新或重复发布不适用首曝扶持', context.text)
        self.assertNotIn('页面导航与版权说明', context.text)
        self.assertLess(len(context.text), len(text))
        self.assertEqual(context.used_ids, ('a',))

    # ------------------------------------------------------------ 坏条目
    def test_bad_entries_are_skipped_and_recorded(self):
        items = [
            fact('ok1', '预约里程碑按阶段解锁奖励。'),
            {'item_id': 'bad1', 'text': '', 'source': 'x.example'},
            {'item_id': 'bad2', 'text': '缺少来源的条目。'},
            'not-a-mapping',
            fact('ok2', '测试招募需要审核，资源位按热度排序。', source='b.example'),
        ]
        context = build_business_context('预约里程碑 测试招募', budget_chars=400,
                                         items=items)
        self.assertEqual(set(context.used_ids), {'ok1', 'ok2'})
        self.assertEqual({gap['kind'] for gap in context.gaps}, {'invalid_item'})
        self.assertEqual(len(context.gaps), 3)
        for gap in context.gaps:
            self.assertEqual(set(gap), {'kind', 'item_id', 'reason'})

    def test_duplicate_item_id_is_skipped(self):
        context = build_business_context(
            '预约', budget_chars=200,
            items=[fact('a', '预约里程碑按阶段解锁奖励。'),
                   fact('a', '测试招募需要审核。')])
        self.assertEqual(context.used_ids, ('a',))
        self.assertEqual(context.gaps[0]['kind'], 'duplicate_item_id')

    def test_all_bad_entries_return_empty_with_gaps(self):
        context = build_business_context('预约', items=[{}, {'text': ''}])
        self.assertEqual(context.text, '')
        self.assertEqual(context.used_ids, ())
        self.assertEqual(len(context.gaps), 2)
        self.assertTrue(all(gap['kind'] == 'invalid_item' for gap in context.gaps))

    def test_unknown_fields_or_kind_are_bad_entries(self):
        context = build_business_context(
            '预约', budget_chars=200,
            items=[fact('a', '预约里程碑按阶段解锁奖励。', bogus=1),
                   fact('b', '一个好的条目。', kind='not-a-kind'),
                   fact('c', '预约转化需要单独统计。', kind='fact')])
        self.assertEqual(context.used_ids, ('c',))
        self.assertEqual({gap['kind'] for gap in context.gaps}, {'invalid_item'})
        self.assertEqual(len(context.gaps), 2)

    # ------------------------------------------------------------ 确定性
    def test_repeated_calls_are_deterministic(self):
        items = [fact('a', '预约里程碑按阶段解锁奖励。'),
                 fact('b', '测试招募页按热度与结束时间排序。', source='b.example')]
        first = build_business_context('预约与测试', budget_chars=300, items=items)
        second = build_business_context('预约与测试', budget_chars=300, items=items)
        self.assertEqual(first.as_dict(), second.as_dict())

    def test_default_knowledge_selection_is_deterministic(self):
        question = '首发时首页推荐如何扶持新游戏？'
        first = build_business_context(question)
        second = build_business_context(question)
        self.assertEqual(first.as_dict(), second.as_dict())

    # ------------------------------------------------------------ 注入选择器
    def test_injected_selector_receives_question_items_and_budget(self):
        calls = []

        def fake_selector(question, items, budget):
            calls.append((question, [item.item_id for item in items], budget))
            return select(question, items, budget)

        items = [fact('a', '预约里程碑按阶段解锁奖励。')]
        context = build_business_context({'title': '预约里程碑'},
                                         budget_chars=200, items=items,
                                         selector=fake_selector)
        self.assertEqual(calls, [('预约里程碑', ['a'], 200)])
        self.assertEqual(context.used_ids, ('a',))

    def test_selector_output_over_budget_is_rebuilt_whole(self):
        first = selected('a', '第一条完整事实说明。', source='a.example')
        second = selected('b', '第二条完整事实说明。', source='b.example')
        fake = SimpleNamespace(
            rendered='- [a] 第一条完整事实说明。（来源：a.example；2026-12-04）\n'
                     '- [b] 第二条完整事实说明。（来源：b.example；2026-12-04）',
            selected=(first, second))
        context = build_business_context(
            '事实', budget_chars=50, items=[fact('x', '占位条目。')],
            selector=lambda question, items, budget: fake)
        self.assertLessEqual(len(context.text), 50)
        self.assertEqual(context.used_ids, ('a',))
        self.assertEqual(context.text.count('\n'), 0)
        self.assertTrue(context.text.endswith('）'))
        self.assertEqual(context.gaps[0]['kind'], 'render_over_budget')

    # ------------------------------------------------------------ 主 Agent 接线
    def test_main_agent_helper_returns_dynamic_selection(self):
        text = business_context_prompt(
            {'title': '首次开放预约和首发时，首页推荐会给出多少曝光？'})
        self.assertLessEqual(len(text), DEFAULT_BUDGET_CHARS)
        self.assertIn('TAP-DIST-001', text)
        self.assertIn('（来源：', text)

    def test_main_agent_helper_falls_back_when_selection_fails(self):
        baseline = prompt_context(max_chars=DEFAULT_BUDGET_CHARS)
        self.assertTrue(baseline)
        with patch('agent_v3.context_bridge.build_business_context',
                   side_effect=RuntimeError('fixture failure')):
            self.assertEqual(business_context_prompt('预约'), baseline)

    def test_main_agent_helper_falls_back_on_empty_or_oversize(self):
        baseline = prompt_context(max_chars=DEFAULT_BUDGET_CHARS)
        for value in ('', 'x' * (DEFAULT_BUDGET_CHARS + 1)):
            with self.subTest(length=len(value)):
                with patch('agent_v3.context_bridge.build_business_context',
                           return_value=SimpleNamespace(text=value)):
                    self.assertEqual(business_context_prompt('预约'), baseline)

    # ------------------------------------------------------------ 序列化
    def test_as_dict_is_json_serializable(self):
        context = build_business_context(
            '预约', budget_chars=200,
            items=[fact('a', '预约里程碑按阶段解锁奖励。'),
                   {'text': ''}])
        payload = json.loads(json.dumps(context.as_dict(), ensure_ascii=False))
        self.assertEqual(set(payload), {'text', 'used_ids', 'budget_chars', 'gaps'})
        self.assertEqual(payload['used_ids'], ['a'])
        self.assertEqual(payload['gaps'][0]['kind'], 'invalid_item')


if __name__ == '__main__':
    unittest.main()
