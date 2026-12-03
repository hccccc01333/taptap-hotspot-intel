"""research.replay 测试：真实取证产物回放的契约与只读边界。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from acquisition.model import Budget
from acquisition.store import AcquisitionStore
from research.loop import ResearchRunner
from research.model import ResearchLead
from research.planner import plan_with_template
from research.replay import (
    ReplayDriver,
    ReplayError,
    ReplayEvent,
    load_replay_event,
    replay_evidence,
)

FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'replay' / 'real_shape_evidence.json'


class LoadTests(unittest.TestCase):
    def test_loads_fixture(self) -> None:
        event = load_replay_event(FIXTURE)
        self.assertEqual(event.event_id, 'replay_notice_demo')
        self.assertIn('官方公布', event.body)
        self.assertTrue(event.page_version.startswith('sha256:'))
        self.assertEqual(len(event.page_version), 71)

    def test_synthesises_page_version_when_missing(self) -> None:
        payload = json.loads(FIXTURE.read_text(encoding='utf-8'))
        payload['acquisition'].pop('page_version')
        payload['article'].pop('page_version')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'evidence.json'
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            event = load_replay_event(path)
            self.assertTrue(event.page_version.startswith('sha256:'))

    def test_missing_body_rejected(self) -> None:
        payload = json.loads(FIXTURE.read_text(encoding='utf-8'))
        payload['article']['body'] = '   '
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'evidence.json'
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            with self.assertRaises(ReplayError):
                load_replay_event(path)

    def test_bad_page_version_rejected(self) -> None:
        payload = json.loads(FIXTURE.read_text(encoding='utf-8'))
        payload['acquisition']['page_version'] = 'md5:abc'
        payload['article'].pop('page_version')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'evidence.json'
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            with self.assertRaises(ReplayError):
                load_replay_event(path)


class DriverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.event = load_replay_event(FIXTURE)
        self.driver = ReplayDriver(self.event)
        self.lead = ResearchLead(lead_id='l1', title=self.event.title,
                                 source_urls=(self.event.url,))
        self.plan = plan_with_template(self.lead)

    def test_open_binds_original_page_version(self) -> None:
        from acquisition.model import Objective, ResearchGoal
        goal = ResearchGoal(task_id='t', question='q',
                            objectives=(Objective(objective_id='o', question='q'),))
        view = self.driver.open(goal)
        self.assertEqual(view.page_version, self.event.page_version)
        self.assertEqual(view.url, self.event.url)
        self.assertEqual(len(view.regions), 1)
        self.assertEqual(view.regions[0].text, self.event.body)

    def test_dom_extract_returns_body(self) -> None:
        from acquisition.model import Objective, ResearchGoal
        goal = ResearchGoal(task_id='t', question='q',
                            objectives=(Objective(objective_id='o', question='q'),))
        view = self.driver.open(goal)
        observation = self.driver.extract(view, view.regions[0], 'dom')
        self.assertEqual(observation.text, self.event.body)
        self.assertEqual(observation.extraction, 'dom')
        self.assertFalse(observation.blocked)

    def test_non_dom_extract_is_empty_not_faked(self) -> None:
        from acquisition.model import Objective, ResearchGoal
        goal = ResearchGoal(task_id='t', question='q',
                            objectives=(Objective(objective_id='o', question='q'),))
        view = self.driver.open(goal)
        observation = self.driver.extract(view, view.regions[0], 'ocr')
        self.assertEqual(observation.text, '')
        self.assertIn('回放驱动只保存 DOM 正文', observation.note)

    def test_interact_does_not_change_version(self) -> None:
        from acquisition.model import Objective, ResearchGoal
        goal = ResearchGoal(task_id='t', question='q',
                            objectives=(Objective(objective_id='o', question='q'),))
        view = self.driver.open(goal)
        observation = self.driver.interact(view, view.regions[0])
        self.assertEqual(observation.page_version, view.page_version)
        self.assertIs(observation.view, view)

    def test_replay_evidence_is_unverified(self) -> None:
        evidence = replay_evidence(FIXTURE, self.event)
        self.assertFalse(evidence.verified)
        self.assertEqual(evidence.page_version, self.event.page_version)


class EndToEndTests(unittest.TestCase):
    def test_runner_on_replay_event(self) -> None:
        event = load_replay_event(FIXTURE)
        lead = ResearchLead(lead_id='l1', title=event.title, event_type='event',
                            source_urls=(event.url,))
        plan = plan_with_template(lead)
        with tempfile.TemporaryDirectory() as tmp:
            store = AcquisitionStore(Path(tmp) / 'store.sqlite3')
            try:
                runner = ResearchRunner(
                    driver_factory=lambda source: ReplayDriver(event), store=store,
                    budgets=Budget(max_units=20, max_captures=4, max_ocr_calls=4,
                                   max_vlm_calls=0, max_steps=20))
                outcome = runner.run(plan, state_path=Path(tmp) / 'state.json')
            finally:
                store.close()
        self.assertIn(outcome.stop_reason,
                      ('questions_covered', 'sources_exhausted'))
        self.assertTrue(outcome.facts)
        self.assertTrue(all(item.verified for item in outcome.facts))
        self.assertTrue(all(item.page_version == event.page_version
                            for item in outcome.facts))


if __name__ == '__main__':
    unittest.main()
