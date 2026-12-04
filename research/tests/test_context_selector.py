"""research.context_selector 测试：打分、选择、压缩、对比与坏输入。

全部用例离线、确定性，不访问网络、不调用模型、不做嵌入。
"""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from research.context_selector import (
    Item,
    SelectionError,
    baseline_select,
    budget_from_tokens,
    compare,
    compress_text,
    entities_of,
    infer_kind,
    knowledge_seed_items,
    live_pack_items,
    question_terms,
    render_line,
    score_item,
    select,
    split_sentences,
)

ROOT = Path(__file__).resolve().parents[2]


def make_item(item_id: str = 'a', text: str = '默认条目文本。', *,
              source: str = 's1', stage: str = 'reservation', kb: str = 'KB02',
              date: str = '2026-11-01', kind: str = 'mechanism') -> Item:
    return Item(item_id=item_id, text=text, source=source, stage=stage, kb=kb,
                date=date, kind=kind)


def score_of(item: Item, *, terms=('预约',), entities=(), as_of='2026-12-04',
             stage=None, rarity=1.0):
    return score_item(item, terms=terms, entities=entities, as_of=_date(as_of),
                      stage=stage, source_rarity=rarity)


def _date(value: str):
    from research.context_selector import parse_date
    return parse_date(value)


class QuestionTermTests(unittest.TestCase):
    def test_bigrams_extracted_and_question_words_removed(self) -> None:
        terms = question_terms('首次开放预约和首发时，首页推荐会给出多少曝光？')
        self.assertIn('预约', terms)
        self.assertIn('首页', terms)
        self.assertIn('推荐', terms)
        self.assertIn('曝光', terms)
        self.assertNotIn('多少', terms)

    def test_empty_or_non_string_question_raises(self) -> None:
        with self.assertRaises(SelectionError):
            question_terms('')
        with self.assertRaises(SelectionError):
            question_terms('   ')
        with self.assertRaises(SelectionError):
            question_terms(123)  # type: ignore[arg-type]

    def test_entities_from_brackets_ascii_and_digits(self) -> None:
        entities = entities_of('《明日方舟》2026「感谢庆典」TapTap 活动')
        self.assertIn('明日方舟', entities)
        self.assertIn('2026', entities)
        self.assertIn('感谢庆典', entities)
        self.assertIn('taptap', entities)

    def test_no_terms_question_still_selects_with_note(self) -> None:
        selection = select('？？？', [make_item(text='预约信息。')], 200)
        self.assertEqual(selection.keywords, ())
        self.assertIn('没有可抽取的关键词', selection.note)
        self.assertEqual(selection.keyword_coverage, 0.0)


class ScoreTests(unittest.TestCase):
    def test_keyword_coverage_raises_score(self) -> None:
        hit = make_item('a', '首次开放预约会有首页推荐。')
        miss = make_item('b', '版本更新与预约无关。')
        hit_score, hit_parts, _, _ = score_of(hit, terms=('预约', '推荐'))
        miss_score, miss_parts, _, _ = score_of(miss, terms=('预约', '推荐'))
        self.assertGreater(hit_score, miss_score)
        self.assertAlmostEqual(hit_parts['keyword'], 1.0)
        self.assertAlmostEqual(miss_parts['keyword'], 0.5)

    def test_entity_overlap_raises_score(self) -> None:
        with_entity = make_item('a', '《明日方舟》更新了预约页。')
        without = make_item('b', '某游戏更新了预约页。')
        high = score_of(with_entity, terms=('更新',), entities=('明日方舟',))
        low = score_of(without, terms=('更新',), entities=('明日方舟',))
        self.assertGreater(high[0], low[0])
        self.assertAlmostEqual(high[1]['entity'], 1.0)
        self.assertEqual(low[1]['entity'], 0.0)

    def test_mechanism_outranks_case_at_equal_content(self) -> None:
        mechanism = make_item('a', '首发当天首页推荐给予曝光。', kind='mechanism')
        case = make_item('b', '首发当天首页推荐给予曝光。', kind='case')
        self.assertGreater(score_of(mechanism)[0], score_of(case)[0])

    def test_recency_prefers_newer_item(self) -> None:
        new = make_item('a', '首发推荐规则。', date='2026-11-01')
        old = make_item('b', '首发推荐规则。', date='2025-01-01')
        self.assertGreater(score_of(new)[0], score_of(old)[0])

    def test_stage_match_adds_points(self) -> None:
        matching = make_item('a', '首发推荐规则。', stage='first_launch')
        other = make_item('b', '首发推荐规则。', stage='long_term')
        high = score_of(matching, stage='first_launch')
        low = score_of(other, stage='first_launch')
        self.assertGreater(high[0], low[0])
        self.assertAlmostEqual(high[1]['stage'], 1.0)
        self.assertAlmostEqual(low[1]['stage'], 0.0)

    def test_score_is_deterministic(self) -> None:
        item = make_item()
        first = score_of(item)
        second = score_of(item)
        self.assertEqual(first, second)

    def test_infer_kind_heuristics(self) -> None:
        self.assertEqual(infer_kind('2026 TapTap 游戏发布会案例：参与路径如下。'), 'case')
        self.assertEqual(infer_kind('奖励每档只能配置一次，不得修改。'), 'constraint')
        self.assertEqual(infer_kind('首页推荐机制按曝光转化率调整。'), 'mechanism')
        self.assertEqual(infer_kind('版权所有 © 2026 TapTap'), 'noise')
        self.assertEqual(infer_kind('更新日期：2026-10-18'), 'fact')

    def test_budget_from_tokens_is_documented_approximation(self) -> None:
        self.assertEqual(budget_from_tokens(100), 160)
        with self.assertRaises(SelectionError):
            budget_from_tokens(0)
        with self.assertRaises(SelectionError):
            budget_from_tokens(True)  # type: ignore[arg-type]


class SelectionTests(unittest.TestCase):
    def test_budget_is_respected_and_not_exceeded(self) -> None:
        items = [make_item(f'i{n}', f'第{n}条预约与首页推荐说明，内容足够长。')
                 for n in range(1, 9)]
        selection = select('预约首页推荐', items, 300)
        self.assertTrue(selection.selected)
        self.assertLessEqual(selection.used_chars, 300)
        self.assertEqual(selection.used_chars, len(selection.rendered))

    def test_zero_budget_returns_empty_selection(self) -> None:
        selection = select('预约', [make_item()], 0)
        self.assertEqual(selection.selected, ())
        self.assertEqual(selection.rendered, '')
        self.assertEqual(selection.dropped[0]['reason'], 'budget_reached')

    def test_bad_budget_values_raise(self) -> None:
        for value in (-1, True, '100', 1.5, None):
            with self.assertRaises(SelectionError):
                select('预约', [make_item()], value)  # type: ignore[arg-type]

    def test_no_half_item_when_first_does_not_fit(self) -> None:
        item = make_item('a', '很长的条目文本。' * 8)
        full = select('预约', [item], 1000)
        cost = full.used_chars
        selection = select('预约', [item], cost - 1)
        self.assertEqual(selection.selected, ())
        self.assertEqual(selection.rendered, '')
        self.assertEqual(selection.dropped[0]['reason'], 'budget_reached')

    def test_budget_boundary_exact_fit(self) -> None:
        item = make_item('a', '刚好放得下的一条预约说明。')
        cost = len(render_line(item, item.text))
        self.assertEqual(len(select('预约', [item], cost).selected), 1)
        self.assertEqual(len(select('预约', [item], cost - 1).selected), 0)

    def test_overflow_stop_does_not_skip_to_smaller_items(self) -> None:
        long_item = make_item('long', '首页推荐与预约曝光说明。' * 4, kind='mechanism')
        short_item = make_item('short', '预约说明。', kind='fact')
        short_cost = len(render_line(short_item, short_item.text))
        budget = short_cost + 2
        stopped = select('预约首页曝光', [long_item, short_item], budget)
        self.assertEqual([item.item_id for item in stopped.selected], [])
        reasons = {item['item_id']: item['reason'] for item in stopped.dropped}
        self.assertEqual(reasons['long'], 'budget_reached')
        self.assertEqual(reasons['short'], 'after_stop')
        skipped = select('预约首页曝光', [long_item, short_item], budget, overflow='skip')
        self.assertEqual([item.item_id for item in skipped.selected], ['short'])

    def test_empty_items_returns_empty_selection(self) -> None:
        selection = select('预约', [], 100)
        self.assertEqual(selection.selected, ())
        self.assertEqual(selection.items_total, 0)
        self.assertIn('没有候选条目', selection.note)
        payload = selection.as_dict()
        self.assertEqual(payload['schema'], 'research-context-selector-v0.1')

    def test_bad_items_container_raises(self) -> None:
        for value in ('abc', b'abc', {'text': 'x', 'source': 's'}, 123, None):
            with self.assertRaises(SelectionError):
                select('预约', value, 100)  # type: ignore[arg-type]

    def test_bad_item_fields_raise(self) -> None:
        cases = [
            {'text': '', 'source': 's'},
            {'text': 123, 'source': 's'},
            {'text': '正文', 'source': ''},
            {'text': '正文', 'source': 's', 'stage': 'nope'},
            {'text': '正文', 'source': 's', 'kb': 123},
            {'text': '正文', 'source': 's', 'date': '2026/01/01'},
            {'text': '正文', 'source': 's', 'kind': 'unknown-kind'},
            {'text': '正文', 'source': 's', 'extra': 1},
            {'source': 's'},
        ]
        for payload in cases:
            with self.assertRaises(SelectionError, msg=str(payload)):
                select('预约', [payload], 100)

    def test_duplicate_item_ids_raise(self) -> None:
        with self.assertRaises(SelectionError):
            select('预约', [make_item('a'), make_item('a')], 100)

    def test_dedupe_merges_identical_text(self) -> None:
        first = make_item('a', '完全相同的预约说明。', source='s1')
        second = make_item('b', '完全相同的预约说明。', source='s2')
        selection = select('预约', [first, second], 1000)
        self.assertEqual([item.item_id for item in selection.selected], ['a'])
        reasons = {item['item_id']: item['reason'] for item in selection.dropped}
        self.assertEqual(reasons['b'], 'duplicate')
        self.assertEqual(selection.unique_total, 1)

    def test_dedupe_can_be_disabled(self) -> None:
        first = make_item('a', '完全相同的预约说明。', source='s1')
        second = make_item('b', '完全相同的预约说明。', source='s2')
        selection = select('预约', [first, second], 1000, dedupe=False)
        self.assertEqual(len(selection.selected), 2)
        self.assertEqual(selection.unique_retained, 1)

    def test_same_source_share_cap_blocks_dominant_source(self) -> None:
        dominant = [make_item(f'a{n}', f'首页推荐与预约曝光说明第{n}条。', source='A')
                    for n in range(6)]
        alternative = [make_item(f'b{n}', f'普通说明第{n}条。', source='B', kind='fact')
                       for n in range(2)]
        selection = select('预约首页曝光', dominant + alternative, 10000,
                           max_source_share=0.7, share_min_selected=2)
        self.assertLess(len(selection.selected), 8)
        self.assertEqual(selection.distinct_sources(), 2)
        self.assertIn('cap_blocked', selection.dropped_reason_counts())

    def test_kb_share_cap_blocks_dominant_kb(self) -> None:
        items = [make_item(f'a{n}', f'首页推荐与预约曝光说明第{n}条。', source=f's{n}',
                           kb='KB01') for n in range(6)]
        items += [make_item(f'b{n}', f'普通说明第{n}条。', source=f't{n}', kb='KB02',
                            kind='fact') for n in range(2)]
        selection = select('预约首页曝光', items, 10000, max_source_share=1.0,
                           max_kb_share=0.7, share_min_selected=2)
        self.assertLess(len(selection.selected), 8)
        self.assertIn('cap_blocked', selection.dropped_reason_counts())

    def test_cap_not_applied_when_single_source(self) -> None:
        items = [make_item(f'a{n}', f'首页推荐与预约曝光说明第{n}条。', source='A')
                 for n in range(5)]
        selection = select('预约首页曝光', items, 10000)
        self.assertEqual(len(selection.selected), 5)

    def test_max_items_cap(self) -> None:
        items = [make_item(f'i{n}', f'预约说明第{n}条。') for n in range(3)]
        selection = select('预约', items, 10000, max_items=1)
        self.assertEqual(len(selection.selected), 1)
        reasons = [item['reason'] for item in selection.dropped]
        self.assertEqual(reasons, ['max_items', 'max_items'])

    def test_tie_scores_keep_input_order(self) -> None:
        first = make_item('a', '完全相同的预约说明。', source='s1')
        second = make_item('b', '完全相同的预约说明。', source='s2')
        selection = select('预约', [first, second], 10000, dedupe=False)
        self.assertEqual([item.item_id for item in selection.selected], ['a', 'b'])
        self.assertEqual(selection.selected[0].score, selection.selected[1].score)

    def test_deterministic_result(self) -> None:
        items = [make_item(f'i{n}', f'第{n}条首页推荐与预约说明。') for n in range(4)]
        first = select('预约首页推荐', items, 400).as_dict()
        second = select('预约首页推荐', items, 400).as_dict()
        self.assertEqual(first, second)

    def test_as_dict_is_json_serialisable(self) -> None:
        selection = select('预约首页推荐', [make_item()], 400)
        payload = json.dumps(selection.as_dict(), ensure_ascii=False)
        loaded = json.loads(payload)
        self.assertEqual(loaded['schema'], 'research-context-selector-v0.1')
        self.assertEqual(loaded['selected'][0]['item_id'], 'a')
        self.assertIn('keywords', loaded)


class CompressionTests(unittest.TestCase):
    QUESTION = '首发时首页推荐曝光怎么安排？'

    def test_keeps_first_sentence(self) -> None:
        text = ('机制说明：本次开放预约会给予曝光。'
                '版本更新或重复发布不适用。'
                '活动详情以公告为准。')
        item = make_item('a', text)
        selection = select(self.QUESTION, [item], 1000, max_item_chars=30)
        selected = selection.selected[0]
        self.assertTrue(selected.compressed)
        self.assertTrue(selected.text.startswith('机制说明：本次开放预约会给予曝光。'))
        self.assertLess(selected.chars, selected.original_chars)

    def test_keeps_sentences_with_keywords(self) -> None:
        text = ('背景说明：本次活动持续三天。'
                '首发当天会在首页推荐给予曝光。'
                '其余内容以公告为准。')
        item = make_item('a', text)
        selection = select(self.QUESTION, [item], 1000, max_item_chars=30)
        selected = selection.selected[0]
        self.assertTrue(selected.compressed)
        self.assertIn('首发当天会在首页推荐给予曝光。', selected.text)
        self.assertNotIn('其余内容以公告为准。', selected.text)

    def test_only_whole_sentences_are_kept(self) -> None:
        text = ('背景说明：本次活动持续三天。'
                '首发当天会在首页推荐给予曝光。'
                '其余内容以公告为准。')
        item = make_item('a', text)
        selection = select(self.QUESTION, [item], 1000, max_item_chars=30)
        for sentence in selection.selected[0].text.split('\n'):
            self.assertIn(sentence, text)

    def test_compressed_item_keeps_source_annotation(self) -> None:
        item = make_item('a', '开局一句。首发首页推荐曝光。' * 6, source='官方站点')
        selection = select(self.QUESTION, [item], 1000, max_item_chars=30)
        selected = selection.selected[0]
        self.assertTrue(selected.compressed)
        self.assertIn('来源：官方站点', selection.rendered)
        self.assertIn(item.item_id, selection.rendered)

    def test_single_long_sentence_is_not_truncated(self) -> None:
        text = '这是一个没有句末标点的超长句子' * 4
        result = compress_text(text, terms=('预约',), entities=(), max_chars=20)
        self.assertFalse(result.compressed)
        self.assertTrue(result.oversize)
        self.assertEqual(result.text, text)

    def test_short_text_is_not_compressed(self) -> None:
        text = '短句。'
        result = compress_text(text, terms=('预约',), entities=(), max_chars=20)
        self.assertFalse(result.compressed)
        self.assertEqual(result.text, text)

    def test_no_keywords_means_no_compression(self) -> None:
        text = '第一句说明。第二句说明。第三句说明。'
        result = compress_text(text, terms=(), entities=(), max_chars=6)
        self.assertFalse(result.compressed)
        self.assertEqual(result.text, text)

    def test_split_sentences_keeps_closing_quote(self) -> None:
        parts = split_sentences('第一句。」第二句。')
        self.assertEqual(parts, ('第一句。」', '第二句。'))


class BaselineTests(unittest.TestCase):
    def test_baseline_takes_original_order_and_stops(self) -> None:
        items = [make_item(f'i{n}', f'第{n}条普通说明，长度适中。') for n in range(1, 7)]
        total = sum(len(render_line(item, item.text)) for item in items)
        budget = total // 2
        selection = baseline_select('预约', items, budget)
        self.assertLessEqual(selection.used_chars, budget)
        self.assertEqual(
            [item.item_id for item in selection.selected],
            [item.item_id for item in items][:len(selection.selected)])
        reasons = [item['reason'] for item in selection.dropped]
        self.assertEqual(reasons[0], 'budget_reached')
        self.assertTrue(all(reason == 'after_stop' for reason in reasons[1:]))

    def test_baseline_does_not_compress_or_dedupe(self) -> None:
        long_text = '首发首页推荐曝光。' * 8
        items = [make_item('a', long_text), make_item('b', long_text, source='s2')]
        selection = baseline_select('首发首页推荐曝光', items, 10000)
        self.assertEqual(len(selection.selected), 2)
        self.assertEqual(selection.compressed_items(), 0)
        self.assertEqual(selection.unique_retained, 1)


class CompareTests(unittest.TestCase):
    def test_compare_reports_rows_and_delta(self) -> None:
        noisy = [make_item(f'n{n}', f'页脚与导航说明第{n}条。', source='S', kind='noise')
                 for n in range(3)]
        relevant = [make_item(f'r{n}', f'首次开放预约会在首页推荐给予曝光，第{n}条。',
                              source='S', kind='mechanism') for n in range(3)]
        result = compare('首次开放预约首页推荐曝光', noisy + relevant,
                         budgets=(200, 400), as_of='2026-12-04')
        self.assertEqual([row['budget_chars'] for row in result['rows']], [200, 400])
        first = result['rows'][0]
        self.assertIn('baseline', first)
        self.assertIn('selector', first)
        self.assertEqual(first['delta']['keyword_coverage'],
                         round(first['selector']['keyword_coverage']
                               - first['baseline']['keyword_coverage'], 4))
        self.assertGreaterEqual(first['selector']['keyword_coverage'],
                                first['baseline']['keyword_coverage'])
        self.assertEqual(result['unique_total'], 6)

    def test_compare_rejects_bad_budgets(self) -> None:
        with self.assertRaises(SelectionError):
            compare('预约', [make_item()], budgets=(0,))
        with self.assertRaises(SelectionError):
            compare('预约', [make_item()], budgets=())


class CorpusTests(unittest.TestCase):
    def test_knowledge_seeds_load(self) -> None:
        items, notes = knowledge_seed_items(ROOT)
        if not items:
            self.skipTest('知识库种子不存在')
        self.assertGreaterEqual(len(items), 40)
        self.assertTrue(any(item.kind == 'mechanism' for item in items))
        self.assertTrue(any(item.kind == 'case' for item in items))
        selection = select('新游上架需要哪些资质，社区内容红线怎么判定？', items, 400,
                           as_of='2026-12-04')
        self.assertTrue(selection.selected)
        json.dumps(selection.as_dict(), ensure_ascii=False)

    def test_live_packs_load(self) -> None:
        pack_dirs = sorted(
            path for path in ROOT.glob('data/v4/research/live-20261203/*/pack/*')
            if (path / 'final.json').is_file())
        if not pack_dirs:
            self.skipTest('真实事件包不存在')
        items, notes = live_pack_items(pack_dirs)
        self.assertGreaterEqual(len(items), 10)
        self.assertEqual(len({item.source for item in items}), len(pack_dirs))
        selection = select('感谢庆典直播和奖励发放时间是什么时候？', items, 800,
                           as_of='2026-12-04')
        self.assertGreater(selection.unique_retained, 0)
        self.assertTrue(any('没有发布时间' in note for note in notes))


if __name__ == '__main__':
    unittest.main()
