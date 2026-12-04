"""research.context_recall 测试：截断、优先级、去重、预算边界、缺文件。

全部离线：不联网、不调用模型，夹具在临时目录里现场生成。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from research.context_recall import (
    PackLoadError,
    allocate,
    classify_fact,
    dedupe_key,
    evaluate_pack,
    evaluate_packs,
    load_fact_pack,
    parse_budgets,
    render_report,
    write_evaluation,
)

HEADLINE = '感谢庆典前瞻直播'
#: 正文顺序：模板 → 噪声 → 日期（最该保留）→ 变更 → 陈述。
FACTS = (
    '过渡句：以下，则是本期通讯的主要内容。',
    '请在手机上点击「确认登录」',
    '2026年10月24日19:30将开启感谢庆典前瞻直播。',
    '本次更新还会调整视听效果。',
    '玩家社区反应积极。',
)


def make_pack(root: str | Path, facts=(), *, sections=None, unknowns=(),
              watch=(), event_id: str = 'evt_demo',
              final_payload=None, with_final: bool = True,
              with_evidence: bool = True) -> Path:
    """在临时目录里生成一个符合 ``research-event-pack-v0.1`` 形状的事件包。"""
    folder = Path(root) / event_id
    folder.mkdir(parents=True, exist_ok=True)
    if with_final:
        payload = final_payload if final_payload is not None else {
            'schema': 'research-event-pack-v0.1',
            'parsed': {
                'headline': HEADLINE,
                'facts': [{'text': text, 'quote': text} for text in facts],
                'unknowns': list(unknowns),
                'intelligence': {'sections': sections or {},
                                 'watch_next': list(watch)},
            },
        }
        (folder / 'final.json').write_text(
            json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    if with_evidence:
        evidence = {'event': {'event_id': event_id, 'title': HEADLINE},
                    'article': {'title': HEADLINE, 'body': '正文'}}
        (folder / 'evidence.json').write_text(
            json.dumps(evidence, ensure_ascii=False), encoding='utf-8')
    return folder


class PackLoadingTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_loads_facts_in_body_order(self) -> None:
        pack = load_fact_pack(make_pack(self.tmp, FACTS))
        self.assertEqual(pack.event_id, 'evt_demo')
        self.assertEqual([item.text for item in pack.facts], list(FACTS))
        self.assertEqual([item.fact_id for item in pack.facts],
                         ['f01', 'f02', 'f03', 'f04', 'f05'])
        self.assertEqual(pack.facts_chars, sum(len(text) for text in FACTS))
        # 含引文的用量单独统计，不混进主口径。
        self.assertEqual(pack.facts_chars_with_quote, pack.facts_chars * 2)

    def test_sections_and_questions_are_read_from_the_pack(self) -> None:
        sections = {'other': [
            {'text': FACTS[2], 'quote': FACTS[2], 'question_id': 'patch_date'}]}
        pack = load_fact_pack(make_pack(
            self.tmp, FACTS, sections=sections,
            unknowns=('是否有新干员实装？', '无未回答问题；仍需独立事实核验与人工审核'),
            watch=('是否有新干员实装？',)))
        self.assertEqual(pack.facts[2].question_id, 'patch_date')
        self.assertEqual(pack.facts[2].section, 'other')
        self.assertEqual(pack.facts[0].question_id, '')
        # 固定模板不是研究问题，必须被剔除；重复项只留一条。
        self.assertEqual(pack.questions, ('是否有新干员实装？',))

    def test_missing_final_json_raises(self) -> None:
        folder = make_pack(self.tmp, FACTS, with_final=False)
        with self.assertRaises(PackLoadError) as ctx:
            load_fact_pack(folder)
        self.assertIn('缺少 final.json', str(ctx.exception))

    def test_missing_directory_raises(self) -> None:
        with self.assertRaises(PackLoadError):
            load_fact_pack(self.tmp / 'nope')

    def test_invalid_json_raises(self) -> None:
        folder = make_pack(self.tmp, FACTS, with_final=False)
        (folder / 'final.json').write_text('{ not json', encoding='utf-8')
        with self.assertRaises(PackLoadError):
            load_fact_pack(folder)

    def test_missing_parsed_raises(self) -> None:
        folder = make_pack(self.tmp, FACTS, with_final=False)
        (folder / 'final.json').write_text(json.dumps({'schema': 'x'}),
                                           encoding='utf-8')
        with self.assertRaises(PackLoadError) as ctx:
            load_fact_pack(folder)
        self.assertIn('parsed', str(ctx.exception))

    def test_missing_evidence_json_is_tolerated(self) -> None:
        folder = make_pack(self.tmp, FACTS, with_evidence=False)
        pack = load_fact_pack(folder)
        self.assertEqual(len(pack.facts), len(FACTS))
        # 没有 evidence 时 event_id 退回目录名，并留下可读的 note。
        self.assertEqual(pack.event_id, folder.name)
        self.assertTrue(any('evidence.json' in note for note in pack.notes))

    def test_empty_facts_yield_empty_pack_without_crashing(self) -> None:
        pack = load_fact_pack(make_pack(self.tmp, ()))
        self.assertEqual(pack.facts, ())
        selection = allocate(pack, budget_chars=1000)
        self.assertEqual(selection.retained, ())
        self.assertEqual(selection.used_chars, 0)
        self.assertEqual(selection.retention(0), 0.0)
        row = evaluate_pack(pack, budgets=(1000,))['events'][0]
        self.assertEqual(row['A']['retention'], 0.0)
        self.assertFalse(row['has_facts'])

    def test_blank_fact_text_is_excluded_and_noted(self) -> None:
        payload = {'parsed': {'headline': HEADLINE,
                              'facts': [{'text': '   ', 'quote': '   '},
                                        {'text': FACTS[2], 'quote': FACTS[2]}]}}
        pack = load_fact_pack(make_pack(self.tmp, final_payload=payload))
        self.assertEqual(len(pack.facts), 1)
        self.assertTrue(any('没有可用正文' in note for note in pack.notes))


class ClassifyTests(unittest.TestCase):
    def test_fact_types(self) -> None:
        cases = {
            '2026年10月24日19:30将开启前瞻直播。': 'date',
            '更新日期：2026-10-18': 'date',
            '本次更新还会调整视听效果。': 'change',
            '本作已收获2655篇用户评价，好评率达91%。': 'number',
            '玩家社区反应积极。': 'statement',
            '*制作组通讯并不代表版本最终内容*': 'meta',
            '请在手机上点击「确认登录」': 'noise',
            'APP玩家专属福利：每日登录抽大奖，各类福利领不停': 'noise',
            '【活动福利】': 'noise',
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(classify_fact(text), expected)

    def test_dedupe_key_normalises_width_and_space(self) -> None:
        self.assertEqual(dedupe_key('重复 事实：版本将于10月24日上线。'),
                         dedupe_key('重复事实：版本将于10月24日上线。'))
        self.assertEqual(dedupe_key('ＡＢＣ１２３'), dedupe_key('abc123'))
        self.assertNotEqual(dedupe_key('同一事实'), dedupe_key('同一事实。'))

    def test_parse_budgets(self) -> None:
        self.assertEqual(parse_budgets('1000,2000,4000'), (1000, 2000, 4000))
        self.assertEqual(parse_budgets('2000，1000,2000'), (1000, 2000))
        for bad in ('', '0', '-5', 'abc'):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_budgets(bad)


class AllocationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.pack = load_fact_pack(make_pack(self.tmp, FACTS))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_baseline_truncates_at_first_overflow(self) -> None:
        selection = allocate(self.pack, budget_chars=len(FACTS[0]), order='body')
        self.assertEqual(selection.retained_ids, ('f01',))
        reasons = {item['fact_id']: item['reason'] for item in selection.dropped}
        # 放不下的那条是截断点，其后的事实根本没有参与预算判断。
        self.assertEqual(reasons['f02'], 'budget_reached')
        self.assertEqual(reasons['f03'], 'after_truncation')
        self.assertEqual(reasons['f05'], 'after_truncation')
        self.assertEqual(len(selection.dropped), len(FACTS) - 1)

    def test_used_chars_equals_rendered_length(self) -> None:
        for budget in (0, 20, 60, 10_000):
            with self.subTest(budget=budget):
                selection = allocate(self.pack, budget_chars=budget)
                self.assertEqual(selection.used_chars, len(selection.rendered))
                self.assertLessEqual(selection.used_chars, budget)

    def test_zero_budget_returns_empty_selection(self) -> None:
        selection = allocate(self.pack, budget_chars=0)
        self.assertEqual(selection.retained, ())
        self.assertEqual(selection.covered_facts, 0)
        self.assertEqual(selection.dropped[0]['reason'], 'budget_reached')
        self.assertEqual(selection.retention(len(FACTS)), 0.0)

    def test_budget_one_below_first_fact_returns_empty(self) -> None:
        selection = allocate(self.pack, budget_chars=len(FACTS[0]) - 1)
        self.assertEqual(selection.retained, ())

    def test_exact_fit_includes_the_fact(self) -> None:
        selection = allocate(self.pack, budget_chars=len(FACTS[2]), order='priority')
        self.assertEqual(selection.retained_ids, ('f03',))

    def test_negative_and_non_integer_budget_are_rejected(self) -> None:
        for bad in (-1, '100', 100.5, True):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    allocate(self.pack, budget_chars=bad)  # type: ignore[arg-type]

    def test_unknown_order_and_fill_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            allocate(self.pack, budget_chars=100, order='random')
        with self.assertRaises(ValueError):
            allocate(self.pack, budget_chars=100, fill='sprinkle')

    def test_priority_orders_date_first_and_noise_last(self) -> None:
        selection = allocate(self.pack, budget_chars=10_000, order='priority')
        self.assertEqual(selection.retained_ids[0], 'f03', '日期事实应最先保留')
        self.assertEqual(selection.retained_ids[-1], 'f02', '导航噪声应最后保留')

    def test_priority_beats_body_order_on_a_tight_budget(self) -> None:
        budget = len(FACTS[2])  # 只装得下一条
        body = allocate(self.pack, budget_chars=budget, order='body')
        priority = allocate(self.pack, budget_chars=budget, order='priority')
        self.assertEqual(body.retained_ids, ('f01',), '基线只剩过渡句')
        self.assertEqual(priority.retained_ids, ('f03',), '改进版留下日期事实')

    def test_priority_tie_break_prefers_shorter_then_body_order(self) -> None:
        facts = ('玩家社区反应积极。', '社区讨论集中在玩法层面与节奏。')
        pack = load_fact_pack(make_pack(self.tmp, facts, event_id='evt_tie'))
        selection = allocate(pack, budget_chars=10_000, order='priority')
        self.assertEqual(selection.retained_ids, ('f01', 'f02'))
        # 同分同长时按正文顺序，保证两次运行结果一致。
        again = allocate(pack, budget_chars=10_000, order='priority')
        self.assertEqual(selection.retained_ids, again.retained_ids)

    def test_fill_skip_recovers_facts_after_an_overflow(self) -> None:
        facts = ('短事实一。', '这是一条很长的事实' * 4, '短事实二。')
        pack = load_fact_pack(make_pack(self.tmp, facts, event_id='evt_fill'))
        budget = len(facts[0]) + 1 + len(facts[2])
        stop = allocate(pack, budget_chars=budget, order='body', fill='stop')
        skip = allocate(pack, budget_chars=budget, order='body', fill='skip')
        self.assertEqual(stop.retained_ids, ('f01',))
        self.assertEqual(skip.retained_ids, ('f01', 'f03'))
        self.assertEqual(
            [item['reason'] for item in stop.dropped].count('after_truncation'), 1)

    def test_dedupe_charges_once_but_keeps_coverage(self) -> None:
        facts = ('重复事实：版本将于10月24日上线。', '重复 事实：版本将于10月24日上线。')
        pack = load_fact_pack(make_pack(self.tmp, facts, event_id='evt_dup'))
        budget = len(facts[0])
        deduped = allocate(pack, budget_chars=budget, order='body', dedupe=True)
        plain = allocate(pack, budget_chars=budget, order='body', dedupe=False)
        # 去重后一条文本就覆盖两条事实，且只花一份预算。
        self.assertEqual(len(deduped.retained), 1)
        self.assertEqual(deduped.covered_facts, 2)
        self.assertEqual(deduped.retention(2), 1.0)
        # 不去重时第二条要再花一份预算，装不下就是 1/2。
        self.assertEqual(plain.covered_facts, 1)
        self.assertEqual(plain.retention(2), 0.5)
        reasons = {item['reason'] for item in deduped.dropped}
        self.assertEqual(reasons, {'duplicate'})

    def test_dedupe_of_dropped_canonical_is_marked(self) -> None:
        facts = ('重复事实：版本将于10月24日上线。', '重复事实：版本将于10月24日上线。')
        pack = load_fact_pack(make_pack(self.tmp, facts, event_id='evt_dup2'))
        selection = allocate(pack, budget_chars=1, order='body', dedupe=True)
        self.assertEqual(selection.covered_facts, 0)
        self.assertIn('duplicate_of_dropped',
                      {item['reason'] for item in selection.dropped})


class EvaluationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_evaluate_pack_reports_a_and_b_per_budget(self) -> None:
        pack = load_fact_pack(make_pack(self.tmp, FACTS))
        row = evaluate_pack(pack, budgets=(20, 10_000))
        self.assertEqual([item['budget_chars'] for item in row['events']], [20, 10_000])
        tight, loose = row['events']
        self.assertEqual(tight['A']['facts_total'], len(FACTS))
        self.assertEqual(loose['A']['retention'], 1.0)
        self.assertEqual(loose['B']['retention'], 1.0)
        self.assertIn('dropped', tight['A'])
        self.assertLess(tight['A']['retention'], 1.0)
        # 消融只给计数，不重复输出丢弃清单（避免报告膨胀）。
        self.assertNotIn('dropped', tight['ablation']['B_order_only'])

    def test_substantive_metric_excludes_meta_and_noise(self) -> None:
        # FACTS 里只有第 2 条是噪声，其余 4 条都是实质事实。
        pack = load_fact_pack(make_pack(self.tmp, FACTS))
        self.assertEqual(pack.substantive_total, 4)
        row = evaluate_pack(pack, budgets=(10_000,))['events'][0]
        self.assertEqual(row['A']['substantive_total'], 4)
        self.assertEqual(row['A']['substantive_retained'], 4)
        self.assertEqual(row['A']['substantive_retention'], 1.0)
        self.assertEqual(row['A']['low_value_retained'], 1)

    def test_body_order_spends_budget_on_templates_but_priority_does_not(self) -> None:
        facts = (
            '以下，则是本期通讯的主要内容。',            # meta
            '请在手机上点击「确认登录」',                # noise
            '2026年10月24日19:30开启感谢庆典前瞻直播。',  # date
            '本次更新还会调整视听效果。',                # change
        )
        pack = load_fact_pack(make_pack(self.tmp, facts, event_id='evt_low'))
        self.assertEqual(pack.substantive_total, 2)
        # 只够装前两条短事实：A 全花在模板与导航上，B 换来一条日期事实。
        budget = len(facts[0]) + 1 + len(facts[1])
        row = evaluate_pack(pack, budgets=(budget,))['events'][0]
        self.assertEqual(row['A']['low_value_retained'], 2)
        self.assertEqual(row['A']['substantive_retained'], 0)
        self.assertEqual(row['B']['low_value_retained'], 0)
        self.assertEqual(row['B']['substantive_retained'], 1)
        # 数量口径 A 更高，实质口径 B 更高——这正是两个口径要一起看的原因。
        self.assertGreater(row['A']['retention'], row['B']['retention'])
        self.assertGreater(row['B']['substantive_retention'],
                           row['A']['substantive_retention'])

    def test_evaluate_packs_aggregates_and_skips_missing(self) -> None:
        good = make_pack(self.tmp, FACTS, event_id='evt_good')
        empty = make_pack(self.tmp, (), event_id='evt_empty')
        result = evaluate_packs([good, empty, self.tmp / 'missing'], budgets='25,1000')
        self.assertEqual(result['budgets'], [25, 1000])
        self.assertEqual(len(result['packs']), 2)
        self.assertEqual(len(result['skipped']), 1)
        self.assertIn('不存在', result['skipped'][0]['reason'])
        summary = result['summary']
        self.assertEqual(summary['packs_total'], 2)
        self.assertEqual(summary['packs_with_facts'], 1)
        self.assertEqual(summary['packs_without_facts'], 1)
        tight = summary['by_budget'][0]
        # 宏平均只算有事实的包，零事实包不把均值拉到 0。
        self.assertLessEqual(tight['A']['macro_retention'], 1.0)
        self.assertLess(tight['A']['micro_retention'], 1.0, '25 字预算装不下全部事实')
        # 这个夹具上 B 用同样的预算装下更多事实（日期/变更优先，模板与噪声排后）。
        self.assertGreater(tight['B']['macro_retention'],
                           tight['A']['macro_retention'])
        self.assertIn('by_type', tight['A'])
        self.assertEqual(sum(tight['A']['by_type'].values()), tight['A']['retained_facts'])

    def test_zero_fact_pack_is_zero_and_not_macro_averaged(self) -> None:
        empty = make_pack(self.tmp, (), event_id='evt_empty')
        result = evaluate_packs([empty], budgets='100')
        block = result['summary']['by_budget'][0]
        self.assertEqual(block['A']['micro_retention'], 0.0)
        self.assertEqual(block['A']['macro_retention'], 0.0)
        self.assertEqual(block['facts_total'], 0)

    def test_result_is_deterministic(self) -> None:
        folder = make_pack(self.tmp, FACTS)
        first = evaluate_packs([folder], budgets='20,1000')
        second = evaluate_packs([folder], budgets='20,1000')
        self.assertEqual(first, second)

    def test_report_and_files(self) -> None:
        folder = make_pack(self.tmp, FACTS)
        result = evaluate_packs([folder], budgets='20,1000')
        markdown = render_report(result)
        self.assertIn('保留率', markdown)
        self.assertIn('局限', markdown)
        self.assertIn('不是语义召回', markdown)
        self.assertIn('预算不足（截断点', markdown)
        out = self.tmp / 'out'
        json_path, markdown_path = write_evaluation(
            result, out, run={'command': 'test', 'generated_at': '2026-12-04T00:00:00+08:00'})
        self.assertTrue(json_path.is_file())
        self.assertTrue(markdown_path.is_file())
        payload = json.loads(json_path.read_text(encoding='utf-8'))
        self.assertEqual(payload['schema'], 'research-context-recall-v0.1')
        self.assertEqual(payload['run']['command'], 'test')
        self.assertIn('# V4.09 上下文事实保留率', markdown_path.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
