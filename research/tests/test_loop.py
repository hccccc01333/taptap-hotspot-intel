"""research.loop 测试：多来源、预算、失败隔离与恢复（全部离线）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from acquisition.driver import FixtureDriver
from acquisition.model import Budget
from acquisition.store import AcquisitionStore
from research.loop import ResearchRunner, ResearchRunnerError
from research.model import CandidateSource, ResearchLead
from research.planner import plan_with_template

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'pages'
PAGE_FILE = FIXTURES / 'event_notice_full.json'


def load_page(path: Path = PAGE_FILE) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def make_lead(urls: tuple[str, ...] | None = None, title: str = '海风灯塔主题活动公告') -> ResearchLead:
    page = load_page()
    return ResearchLead(lead_id='lead_test', title=title, event_type='event',
                        source_urls=urls or (page['url'],))


class RunnerEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.page = load_page()
        self.store = AcquisitionStore(self.tmp / 'store.sqlite3')

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def make_runner(self, *, drivers: dict[str, FixtureDriver] | None = None,
                    budgets: Budget | None = None) -> ResearchRunner:
        pages = drivers or {}

        def factory(source: CandidateSource) -> FixtureDriver:
            driver = pages.get(source.source_id)
            if driver is None:
                raise FileNotFoundError(f'no fixture for {source.source_id}')
            return driver

        return ResearchRunner(driver_factory=factory, store=self.store,
                              budgets=budgets or Budget(max_units=30, max_captures=8,
                                                        max_ocr_calls=8, max_vlm_calls=0,
                                                        max_steps=30))

    def test_full_cover_and_facts(self) -> None:
        plan = plan_with_template(make_lead())
        runner = self.make_runner(drivers={'src1': FixtureDriver(self.page)})
        outcome = runner.run(plan, state_path=self.tmp / 'state.json')
        self.assertEqual(outcome.stop_reason, 'questions_covered')
        self.assertEqual(outcome.coverage(), (4, 4))
        self.assertEqual(outcome.unknowns, ())
        self.assertTrue(outcome.facts)
        self.assertTrue(all(item.verified for item in outcome.facts))
        self.assertTrue((self.tmp / 'state.json').is_file())
        self.assertGreater(outcome.cost['units'], 0)

    def test_unanswered_question_becomes_unknown(self) -> None:
        page = dict(self.page)
        # 去掉 articles/rules 里所有「官方公布」措辞，让 confirmed 问题无法覆盖。
        page['regions'] = [dict(region) for region in page['regions']]
        for region in page['regions']:
            if region['region_id'] in ('article', 'rules'):
                region['text'] = region['text'].replace('官方公布', '发布').replace('官方提示', '提示')
        plan = plan_with_template(make_lead())
        runner = self.make_runner(drivers={'src1': FixtureDriver(page)})
        outcome = runner.run(plan, state_path=self.tmp / 'state.json')
        self.assertEqual(outcome.stop_reason, 'sources_exhausted')
        self.assertIn('confirmed', outcome.unknowns)
        self.assertLess(outcome.coverage()[0], outcome.coverage()[1])

    def test_budget_exhausted(self) -> None:
        plan = plan_with_template(make_lead())
        runner = self.make_runner(drivers={'src1': FixtureDriver(self.page)},
                                  budgets=Budget(max_units=1, max_captures=1,
                                                 max_ocr_calls=0, max_vlm_calls=0,
                                                 max_steps=2))
        outcome = runner.run(plan, state_path=self.tmp / 'state.json')
        self.assertIn(outcome.stop_reason, ('budget_exhausted', 'max_steps'))
        self.assertLessEqual(outcome.cost['units'], 1)

    def test_driver_failure_isolated(self) -> None:
        gap_page = self._gap_page()
        plan = plan_with_template(make_lead(urls=(gap_page['url'],
                                                  'https://www.taptap.cn/example/second')))
        runner = self.make_runner(drivers={'src1': FixtureDriver(gap_page)})
        outcome = runner.run(plan, state_path=self.tmp / 'state.json')
        # src2 没有可用驱动：失败被记录，研究继续并以未覆盖问题结束。
        self.assertEqual(outcome.sources_attempted, ('src1', 'src2'))
        self.assertEqual(outcome.stop_reason, 'sources_exhausted')
        self.assertIn('participation', outcome.unknowns)
        self.assertTrue(any(item.get('error') for item in
                            json.loads((self.tmp / 'state.json').read_text(encoding='utf-8'))
                            ['source_runs']))

    def test_second_source_fills_gap(self) -> None:
        gap_page = self._gap_page()
        plan = plan_with_template(make_lead(urls=(gap_page['url'],
                                                  self.page['url'])))
        runner = self.make_runner(drivers={
            'src1': FixtureDriver(gap_page),
            'src2': FixtureDriver(self.page),
        })
        outcome = runner.run(plan, state_path=self.tmp / 'state.json')
        self.assertEqual(outcome.sources_attempted, ('src1', 'src2'))
        self.assertEqual(outcome.coverage(), (4, 4))
        self.assertEqual(outcome.unknowns, ())

    def _gap_page(self) -> dict:
        """只保留「官方公布 + 活动时间」的页面：让参与方式与奖励成为缺口。"""
        page = json.loads(json.dumps(self.page))
        for region in page['regions']:
            if region['region_id'] == 'article':
                region['text'] = ('海风灯塔主题活动公告（合成）。本次活动由虚拟工作室'
                                  '「海风社」官方公布，将于2026年12月10日正式开启，'
                                  '持续至2026年12月31日。')
            elif region['region_id'] == 'rules':
                region['text'] = '活动规则（合成）：活动时间为2026年12月10日至2026年12月31日。'
            elif region['region_id'] == 'comments':
                region['text'] = '玩家评论（合成）：看起来活动时间够长。'
        return page


class ResumeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.page = load_page()
        self.store = AcquisitionStore(self.tmp / 'store.sqlite3')

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def runner(self) -> ResearchRunner:
        return ResearchRunner(driver_factory=lambda source: FixtureDriver(self.page),
                              store=self.store,
                              budgets=Budget(max_units=30, max_captures=8,
                                             max_ocr_calls=8, max_vlm_calls=0,
                                             max_steps=30))

    def test_resume_skips_completed_sources(self) -> None:
        plan = plan_with_template(make_lead())
        state_path = self.tmp / 'state.json'
        first = self.runner().run(plan, state_path=state_path)
        self.assertEqual(first.stop_reason, 'questions_covered')
        second = self.runner().run(plan, state_path=state_path, resume=True)
        self.assertEqual(second.stop_reason, 'questions_covered')
        self.assertEqual(len(second.sources_attempted), 1)

    def test_resume_rejects_plan_drift(self) -> None:
        plan = plan_with_template(make_lead())
        state_path = self.tmp / 'state.json'
        self.runner().run(plan, state_path=state_path)
        other = plan_with_template(make_lead(title='完全不同的线索'))
        with self.assertRaises(ResearchRunnerError):
            self.runner().run(other, state_path=state_path, resume=True)


if __name__ == '__main__':
    unittest.main()
