"""research.context_engineering 测试：检索、预算与不虚构边界。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from acquisition.driver import FixtureDriver
from acquisition.model import Budget, Evidence
from acquisition.store import AcquisitionStore
from research.context_engineering import build_context_card
from research.loop import ResearchRunner
from research.model import ResearchLead
from research.planner import plan_with_template

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'pages'
PAGE_FILE = FIXTURES / 'event_notice_full.json'


class ContextCardTests(unittest.TestCase):
    def setUp(self) -> None:
        import json
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.page = json.loads(PAGE_FILE.read_text(encoding='utf-8'))
        self.store = AcquisitionStore(self.tmp / 'store.sqlite3')
        lead = ResearchLead(lead_id='lead_ctx', title='海风灯塔主题活动公告',
                            event_type='event', source_urls=(self.page['url'],))
        plan = plan_with_template(lead)
        runner = ResearchRunner(driver_factory=lambda source: FixtureDriver(self.page),
                                store=self.store,
                                budgets=Budget(max_units=30, max_captures=8,
                                               max_ocr_calls=8, max_vlm_calls=0,
                                               max_steps=30))
        self.outcome = runner.run(plan, state_path=self.tmp / 'state.json')

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _card(self, **kwargs):
        return build_context_card(self.outcome, self.store.evidence_by_capture, **kwargs)

    def test_selects_slices_within_budget(self) -> None:
        card = self._card(budget_chars=800)
        self.assertTrue(card.selected)
        self.assertLessEqual(card.total_chars, 800)
        self.assertTrue(all(item.text for item in card.selected))
        self.assertGreater(card.full_chars, card.total_chars)
        self.assertLess(card.compression_ratio, 1.0)

    def test_slices_are_verbatim(self) -> None:
        card = self._card(budget_chars=1200)
        evidence_texts = []
        for capture_id in self.outcome.evidence_ids:
            evidence = self.store.evidence_by_capture(capture_id)
            if evidence is not None:
                evidence_texts.append(evidence.text)
        for item in card.selected:
            self.assertTrue(any(item.text in text for text in evidence_texts),
                            item.text)

    def test_every_required_question_has_bottom_line(self) -> None:
        card = self._card(budget_chars=2000)
        required = {item.question_id for item in self.outcome.plan.required_questions}
        self.assertTrue(required.issubset(set(card.covered_questions)))

    def test_tight_budget_is_recorded_not_truncated(self) -> None:
        card = self._card(budget_chars=100)
        self.assertTrue(card.selected, '保底优先于预算')
        self.assertIn('超预算', card.note)

    def test_uncovered_questions_are_explicit(self) -> None:
        card = self._card(budget_chars=1)  # 极端预算：只能保底
        self.assertTrue(card.covered_questions)
        # 未覆盖的问题必须显式出现，不能假装有上下文。
        self.assertTrue(set(card.uncovered_questions).issubset(
            {item.question_id for item in self.outcome.plan.required_questions}))

    def test_serialisation(self) -> None:
        card = self._card(budget_chars=600)
        payload = card.as_dict()
        self.assertEqual(payload['schema'], 'research-context-card-v0.1')
        self.assertTrue(payload['selected'])
        self.assertIn('确定性上下文选择', payload['note'])

    def test_invalid_budget(self) -> None:
        with self.assertRaises(ValueError):
            self._card(budget_chars=0)
        with self.assertRaises(ValueError):
            self._card(min_per_question=0)


class EmptyEvidenceTests(unittest.TestCase):
    def test_no_evidence_yields_empty_card(self) -> None:
        from research.model import ResearchLead, ResearchQuestion, ResearchPlan, ResearchOutcome

        lead = ResearchLead(lead_id='l', title='空证据')
        from research.model import CandidateSource
        source = CandidateSource(source_id='s', url='https://a.com/x',
                                 allowed_hosts=('a.com',))
        plan = ResearchPlan(research_id='r', lead=lead,
                            questions=(ResearchQuestion(question_id='q', text='?'),),
                            sources=(source,))
        outcome = ResearchOutcome(research_id='r', plan=plan, questions=(),
                                  facts=(), unknowns=('q',), sources_attempted=(),
                                  stop_reason='sources_exhausted', cost={})
        card = build_context_card(outcome, lambda cid: None, budget_chars=400)
        self.assertEqual(card.selected, ())
        self.assertEqual(card.full_chars, 0)
        self.assertEqual(card.uncovered_questions, ('q',))


if __name__ == '__main__':
    unittest.main()
