"""research.pack 测试：事件包结构、引文过滤与 ingest/交付兼容。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from acquisition.driver import FixtureDriver
from acquisition.model import Budget, Evidence
from acquisition.store import AcquisitionStore
from context.engine import ingest_pack
from research.loop import ResearchRunner
from research.model import CandidateFact, ResearchLead
from research.pack import (
    PackError,
    build_event_pack,
    select_primary_evidence,
    write_delivery,
    write_event_pack,
)
from research.planner import plan_with_template

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'pages'
PAGE_FILE = FIXTURES / 'event_notice_full.json'


def load_page() -> dict:
    return json.loads(PAGE_FILE.read_text(encoding='utf-8'))


class PackTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.page = load_page()
        self.store = AcquisitionStore(self.tmp / 'store.sqlite3')
        lead = ResearchLead(lead_id='lead_pack', title='海风灯塔主题活动公告',
                            event_type='event', source_urls=(self.page['url'],))
        self.plan = plan_with_template(lead)
        runner = ResearchRunner(driver_factory=lambda source: FixtureDriver(self.page),
                                store=self.store,
                                budgets=Budget(max_units=30, max_captures=8,
                                               max_ocr_calls=8, max_vlm_calls=0,
                                               max_steps=30))
        self.outcome = runner.run(self.plan, state_path=self.tmp / 'state.json')

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _primary(self) -> Evidence:
        primary = select_primary_evidence(self.outcome, self.store.evidence_by_capture)
        self.assertIsNotNone(primary)
        return primary

    def _captures(self, primary: Evidence) -> list[dict]:
        return [{'capture_id': primary.capture_id,
                 'page_version': primary.page_version,
                 'region': primary.region, 'extraction': primary.extraction,
                 'source_url': primary.source_url, 'verified': False,
                 'bbox': list(primary.bbox) if primary.bbox else None}]

    def test_primary_prefers_longest_body(self) -> None:
        primary = self._primary()
        # 主来源应是正文最长的证据（通常是 article），而不是导航或规则片段。
        self.assertGreater(len(primary.text), 120)
        self.assertIn('官方公布', primary.text)

    def test_pack_structure(self) -> None:
        primary = self._primary()
        pack = build_event_pack(self.outcome, event_id='evt1', body=primary.text,
                                page_version=primary.page_version,
                                captures=self._captures(primary),
                                title=self.page['title'], url=primary.source_url)
        self.assertEqual(pack['event_id'], 'evt1')
        self.assertEqual(pack['evidence']['event']['event_id'], 'evt1')
        self.assertEqual(pack['evidence']['article']['body'], primary.text)
        self.assertEqual(pack['evidence']['acquisition']['page_version'],
                         primary.page_version)
        parsed = pack['final']['parsed']
        self.assertTrue(parsed['facts'])
        self.assertTrue(parsed['intelligence']['summary'])
        self.assertEqual(parsed['unknowns'], [])
        self.assertEqual(parsed['quote_checks']['facts_supported'],
                         parsed['quote_checks']['facts_total'])

    def test_sections_group_facts_by_question(self) -> None:
        primary = self._primary()
        pack = build_event_pack(self.outcome, event_id='evt_sections',
                                body=primary.text,
                                page_version=primary.page_version,
                                captures=self._captures(primary))
        sections = pack['final']['parsed']['intelligence']['sections']
        self.assertTrue(sections)
        for name, items in sections.items():
            self.assertTrue(items, name)
            self.assertTrue(all(item['question_id'] for item in items))
        # 分区内不允许重复引文。
        quotes = [item['quote'] for items in sections.values() for item in items]
        self.assertEqual(len(quotes), len(set(quotes)))

    def test_material_has_title_candidates(self) -> None:
        primary = self._primary()
        pack = build_event_pack(self.outcome, event_id='evt_titles',
                                body=primary.text,
                                page_version=primary.page_version,
                                captures=self._captures(primary))
        material = pack['final']['parsed']['material']
        candidates = material['title_candidates']
        self.assertGreaterEqual(len(candidates), 2)
        self.assertEqual(len(candidates), len(set(candidates)))
        self.assertEqual(material['title'], candidates[0])
        self.assertIn('usage_scenarios', material)

    def test_material_has_structured_hook(self) -> None:
        primary = self._primary()
        pack = build_event_pack(self.outcome, event_id='evt_material',
                                body=primary.text,
                                page_version=primary.page_version,
                                captures=self._captures(primary))
        material = pack['final']['parsed']['material']
        self.assertTrue(material['hook'])
        self.assertTrue(material['interaction_question'].endswith('？'))
        self.assertTrue(material['pre_publish_checks'])
        self.assertIn('人工审核', material['pre_publish_checks'][-1])
        self.assertTrue(material['placeholders'])
        self.assertEqual(len(material['body_outline']), 2)

    def test_interaction_question_by_event_type(self) -> None:
        from research.pack import _interaction_question
        self.assertIn('联动', _interaction_question('collab'))
        self.assertIn('更新', _interaction_question('patch'))
        self.assertIn('争议', _interaction_question('controversy'))
        self.assertIn('关注', _interaction_question('event'))
        # 未知类型回退到通用问题。
        self.assertIn('关注', _interaction_question('unknown-type'))

    def test_growth_hypothesis_is_structured_and_unvalidated(self) -> None:
        primary = self._primary()
        pack = build_event_pack(self.outcome, event_id='evt_hypo',
                                body=primary.text,
                                page_version=primary.page_version,
                                captures=self._captures(primary))
        hypothesis = pack['final']['parsed']['growth_hypothesis']
        self.assertEqual(hypothesis['status'], 'hypothesis_only_not_validated')
        self.assertTrue(hypothesis['statement'])
        self.assertTrue(hypothesis['primary_metric'])
        self.assertTrue(hypothesis['guardrail_metrics'])
        self.assertTrue(hypothesis['preconditions'])
        self.assertIn('未执行', hypothesis['note'])


    def test_write_pack_merges_summary(self) -> None:
        primary = self._primary()
        pack_dir = self.tmp / 'pack'
        for event_id in ('evt_a', 'evt_b'):
            pack = build_event_pack(self.outcome, event_id=event_id, body=primary.text,
                                    page_version=primary.page_version,
                                    captures=self._captures(primary))
            write_event_pack(pack, pack_dir)
        summary = json.loads((pack_dir / 'summary.json').read_text(encoding='utf-8'))
        self.assertEqual([item['event_id'] for item in summary['events']],
                         ['evt_a', 'evt_b'])

    def test_write_delivery_passes_checks(self) -> None:
        primary = self._primary()
        pack = build_event_pack(self.outcome, event_id='evt_delivery', body=primary.text,
                                page_version=primary.page_version,
                                captures=self._captures(primary),
                                title=self.page['title'], url=primary.source_url)
        pack_dir = self.tmp / 'pack'
        write_event_pack(pack, pack_dir)
        delivery = write_delivery(pack, pack_dir, self.tmp / 'deliveries')
        self.assertTrue(delivery['checks']['passed'])
        self.assertEqual(delivery['status'], 'needs_review')
        self.assertTrue((self.tmp / 'deliveries' / 'evt_delivery' / 'delivery.json').is_file())

    def test_quote_outside_body_is_dropped(self) -> None:
        primary = self._primary()
        # 只保留正文前 30 字：后段的引文应被丢弃。
        short_body = primary.text[:30]
        pack = build_event_pack(self.outcome, event_id='evt2', body=short_body,
                                page_version=primary.page_version,
                                captures=self._captures(primary))
        facts = pack['final']['parsed']['facts']
        self.assertEqual(facts, [])
        self.assertGreater(pack['final']['parsed']['quote_checks']['facts_dropped_from_outcome'], 0)
        # 没有可交付事实时，确定性草案仍会生成，但交给人工判断。
        self.assertTrue(pack['final']['parsed']['material']['draft'])

    def test_unverified_fact_not_delivered(self) -> None:
        primary = self._primary()
        self.outcome.facts[0]  # 只读检查
        unverified = CandidateFact(
            fact_id='f_unverified', question_id=self.plan.questions[0].question_id,
            text=primary.text[:10], quote=primary.text[:10],
            capture_id=primary.capture_id, page_version=primary.page_version,
            source_url=primary.source_url, extraction='dom', verified=False)
        import dataclasses
        outcome = dataclasses.replace(self.outcome, facts=self.outcome.facts + (unverified,))
        pack = build_event_pack(outcome, event_id='evt3', body=primary.text,
                                page_version=primary.page_version,
                                captures=self._captures(primary))
        quotes = [item['quote'] for item in pack['final']['parsed']['facts']]
        self.assertNotIn(unverified.quote, quotes)

    def test_invalid_page_version_rejected(self) -> None:
        primary = self._primary()
        with self.assertRaises(PackError):
            build_event_pack(self.outcome, event_id='evt4', body=primary.text,
                             page_version='md5:abc', captures=self._captures(primary))

    def test_empty_body_rejected(self) -> None:
        primary = self._primary()
        with self.assertRaises(PackError):
            build_event_pack(self.outcome, event_id='evt5', body='  ',
                             page_version=primary.page_version,
                             captures=self._captures(primary))

    def test_write_and_ingest(self) -> None:
        primary = self._primary()
        pack = build_event_pack(self.outcome, event_id='evt_ingest', body=primary.text,
                                page_version=primary.page_version,
                                captures=self._captures(primary),
                                title=self.page['title'], url=primary.source_url)
        pack_dir = self.tmp / 'pack'
        write_event_pack(pack, pack_dir)
        self.assertTrue((pack_dir / 'summary.json').is_file())
        self.assertTrue((pack_dir / 'evt_ingest' / 'evidence.json').is_file())
        self.assertTrue((pack_dir / 'evt_ingest' / 'final.json').is_file())
        self.assertTrue((pack_dir / 'evt_ingest' / 'intel-material.md').is_file())
        summary = json.loads((pack_dir / 'summary.json').read_text(encoding='utf-8'))
        self.assertEqual(summary['events'][0]['event_id'], 'evt_ingest')
        self.assertIs(summary['events'][0]['delivered'], True)

        result = ingest_pack(pack_dir, self.tmp / 'context.sqlite3')
        self.assertEqual(result['events'], 1)
        self.assertEqual(result['facts'], len(pack['final']['parsed']['facts']))
        self.assertGreaterEqual(result['cards'], 1)


class CrossSourceTests(unittest.TestCase):
    """V4.03：多来源事实分区与冲突候选，不混入同一事件版本。"""

    def setUp(self) -> None:
        import dataclasses

        self.dataclasses = dataclasses
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.page = load_page()
        self.store = AcquisitionStore(self.tmp / 'store.sqlite3')
        lead = ResearchLead(lead_id='lead_cross', title='海风灯塔主题活动公告',
                            event_type='event', source_urls=(self.page['url'],))
        plan = plan_with_template(lead)
        runner = ResearchRunner(driver_factory=lambda source: FixtureDriver(self.page),
                                store=self.store,
                                budgets=Budget(max_units=30, max_captures=8,
                                               max_ocr_calls=8, max_vlm_calls=0,
                                               max_steps=30))
        self.outcome = runner.run(plan, state_path=self.tmp / 'state.json')
        self.primary = select_primary_evidence(self.outcome,
                                               self.store.evidence_by_capture)
        self.other_version = 'sha256:' + 'b' * 64

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _pack(self, outcome):
        return build_event_pack(outcome, event_id='evt_cross', body=self.primary.text,
                                page_version=self.primary.page_version,
                                captures=[{'capture_id': self.primary.capture_id,
                                           'page_version': self.primary.page_version}],
                                title=self.page['title'], url=self.primary.source_url)

    def test_other_version_facts_go_to_cross_source(self) -> None:
        fact = self.outcome.facts[0]
        other_quote = '另一来源的独立表述：活动已经开启。'
        cross = self.dataclasses.replace(
            fact, fact_id='f_cross', text=other_quote, quote=other_quote,
            page_version=self.other_version,
            source_url='https://other.example.com/a')
        outcome = self.dataclasses.replace(
            self.outcome, facts=self.outcome.facts + (cross,))
        pack = self._pack(outcome)
        parsed = pack['final']['parsed']
        refs = [item for item in parsed['cross_source_facts']
                if item['page_version'] == self.other_version]
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]['reason'], 'other_version')
        # 主事实表里不允许出现其他版本。
        quotes = {item['quote'] for item in parsed['facts']}
        self.assertNotIn(other_quote, quotes)

    def test_ingest_keeps_only_primary_facts(self) -> None:
        fact = self.outcome.facts[0]
        cross = self.dataclasses.replace(fact, fact_id='f_cross',
                                         page_version=self.other_version,
                                         source_url='https://other.example.com/a')
        outcome = self.dataclasses.replace(
            self.outcome, facts=self.outcome.facts + (cross,))
        pack = self._pack(outcome)
        pack_dir = self.tmp / 'pack'
        write_event_pack(pack, pack_dir)
        result = ingest_pack(pack_dir, self.tmp / 'context.sqlite3')
        self.assertEqual(result['facts'], len(pack['final']['parsed']['facts']))

    def _two_facts(self, first_quote: str, second_quote: str):
        from research.model import CandidateFact

        base = self.outcome.facts[0]
        first = self.dataclasses.replace(
            base, fact_id='f_a', question_id='window',
            text=first_quote, quote=first_quote)
        second = CandidateFact(
            fact_id='f_b', question_id='window',
            text=second_quote, quote=second_quote,
            capture_id='cap_other', page_version=self.other_version,
            source_url='https://other.example.com/a', extraction='dom',
            verified=True, verifier='deterministic-quote-v0.1')
        return first, second

    def test_date_conflict_candidate(self) -> None:
        first, second = self._two_facts('活动时间为2026年12月10日。',
                                        '活动时间为2026年12月20日。')
        outcome = self.dataclasses.replace(
            self.outcome, facts=(first, second))
        pack = self._pack(outcome)
        window = [item for item in pack['final']['parsed']['conflicts']
                  if item['question_id'] == 'window']
        self.assertTrue(window)
        dates = set(window[0]['values'][0]['dates']) | set(window[0]['values'][1]['dates'])
        self.assertEqual(dates, {'2026年12月10日', '2026年12月20日'})
        self.assertIn('不裁决', window[0]['note'])

    def test_same_date_is_not_conflict(self) -> None:
        first, second = self._two_facts('活动时间为2026年12月10日。',
                                        '活动时间确定为2026年12月10日。')
        outcome = self.dataclasses.replace(
            self.outcome, facts=(first, second))
        pack = self._pack(outcome)
        window = [item for item in pack['final']['parsed']['conflicts']
                  if item['question_id'] == 'window']
        self.assertEqual(window, [])

    def test_richer_date_range_is_not_conflict(self) -> None:
        first, second = self._two_facts('活动时间为2026年12月10日至2026年12月31日。',
                                        '活动时间为2026年12月10日。')
        outcome = self.dataclasses.replace(
            self.outcome, facts=(first, second))
        pack = self._pack(outcome)
        window = [item for item in pack['final']['parsed']['conflicts']
                  if item['question_id'] == 'window']
        self.assertEqual(window, [])


class SidebarTests(unittest.TestCase):
    def test_marks_facts_about_other_games(self) -> None:
        from research.pack import sidebar_candidates
        facts = [{'text': '《THE FINALS》第12赛季上线', 'quote': 'q1'},
                 {'text': '《神鬼寓言4》新实机演示2027年发售', 'quote': 'q2'}]
        marked = sidebar_candidates(facts, '《THE FINALS》第12赛季加入动态解说')
        self.assertEqual([item['quote'] for item in marked], ['q2'])
        self.assertEqual(marked[0]['mentioned_games'], ['神鬼寓言4'])

    def test_does_not_mark_facts_about_title_game(self) -> None:
        from research.pack import sidebar_candidates
        facts = [{'text': '《THE FINALS》反作弊更新', 'quote': 'q1'}]
        self.assertEqual(sidebar_candidates(facts, '《THE FINALS》第12赛季'), [])

    def test_skips_when_title_lists_multiple_games(self) -> None:
        from research.pack import sidebar_candidates
        facts = [{'text': '《影之刃零》获提名', 'quote': 'q1'},
                 {'text': '《异环》获提名', 'quote': 'q2'}]
        self.assertEqual(
            sidebar_candidates(facts, 'TGA提名：《影之刃零》《异环》入围'), [])

    def test_skips_when_title_has_no_book_title(self) -> None:
        from research.pack import sidebar_candidates
        facts = [{'text': '《碧蓝档案》国服宣布活动', 'quote': 'q1'}]
        # 标题没有书名号游戏名，无法判断侧栏，不做标记。
        self.assertEqual(sidebar_candidates(facts, '还有重女？蔚蓝档案新学生爆料'), [])

    def test_same_series_is_not_marked(self) -> None:
        from research.pack import sidebar_candidates
        # 续作同系列。
        self.assertEqual(
            sidebar_candidates([{'text': '与《使命召唤：现代战争3》形成反差', 'quote': 'q1'}],
                               '《使命召唤：现代战争4》好评率新高'), [])
        # 大小写不同但同一游戏。
        self.assertEqual(
            sidebar_candidates([{'text': '《THE FINALS》更新反作弊', 'quote': 'q2'}],
                               '《The Finals》第12赛季'), [])

    def test_facts_without_game_names_not_marked(self) -> None:
        from research.pack import sidebar_candidates
        facts = [{'text': '本次更新还会调整视听和物理效果', 'quote': 'q1'}]
        self.assertEqual(sidebar_candidates(facts, '《THE FINALS》第12赛季'), [])


if __name__ == '__main__':
    unittest.main()
