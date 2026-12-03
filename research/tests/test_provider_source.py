"""research.provider_source 测试：HTTP 来源驱动与研究循环接入。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from acquisition.model import Budget
from acquisition.providers import ProviderRegistry, ToolRouter
from acquisition.providers.fake import FakeProvider
from acquisition.store import AcquisitionStore
from research.loop import ResearchRunner
from research.model import ResearchLead
from research.planner import plan_with_template
from research.provider_source import (
    ProviderDriver,
    ProviderSourceError,
    provider_driver_factory,
)

BODY = (
    '海风灯塔主题活动公告。\n'
    '本次活动由「海风社」官方公布，将于2026年12月10日正式开启，持续至2026年12月31日。\n'
    '活动期间，玩家可以参与「点亮灯塔」任务，完成任务即可获得徽章。\n'
    '集齐五枚徽章可兑换限定头像框，奖励领取需要绑定账号。\n')


def make_router(*, text: str = BODY, enabled: bool = True) -> ToolRouter:
    registry = ProviderRegistry()
    registry.register(FakeProvider(name='fake-http', fetch_text=text,
                                   fetch_title='公告', enabled=enabled,
                                   reason='未配置'))
    return ToolRouter(registry)


class DriverTests(unittest.TestCase):
    def _goal(self):
        from acquisition.model import Objective, ResearchGoal
        return ResearchGoal(task_id='t', question='q',
                            objectives=(Objective(objective_id='o', question='q'),))

    def test_open_builds_single_region_view(self) -> None:
        driver = ProviderDriver(url='https://a.com/notice', router=make_router())
        view = driver.open(self._goal())
        self.assertEqual(view.url, 'https://a.com/notice')
        self.assertEqual(len(view.regions), 1)
        self.assertEqual(view.regions[0].text, BODY)
        self.assertTrue(view.page_version.startswith('sha256:'))

    def test_dom_extract_returns_body(self) -> None:
        driver = ProviderDriver(url='https://a.com/notice', router=make_router())
        view = driver.open(self._goal())
        observation = driver.extract(view, view.regions[0], 'dom')
        self.assertEqual(observation.text, BODY)
        self.assertEqual(observation.extraction, 'dom')
        self.assertFalse(observation.blocked)

    def test_unsupported_channel_is_empty(self) -> None:
        driver = ProviderDriver(url='https://a.com/notice', router=make_router())
        view = driver.open(self._goal())
        observation = driver.extract(view, view.regions[0], 'ocr')
        self.assertEqual(observation.text, '')

    def test_unavailable_provider_raises(self) -> None:
        driver = ProviderDriver(url='https://a.com/notice',
                                router=make_router(enabled=False))
        with self.assertRaises(ProviderSourceError):
            driver.open(self._goal())

    def test_empty_body_raises(self) -> None:
        driver = ProviderDriver(url='https://a.com/notice',
                                router=make_router(text='   '))
        with self.assertRaises(ProviderSourceError):
            driver.open(self._goal())

    def test_requires_https(self) -> None:
        with self.assertRaises(ValueError):
            ProviderDriver(url='http://a.com/x', router=make_router())


class RunnerIntegrationTests(unittest.TestCase):
    def test_runner_runs_on_provider_source(self) -> None:
        lead = ResearchLead(lead_id='l_provider', title='海风灯塔主题活动公告',
                            event_type='event',
                            source_urls=('https://a.com/notice',))
        plan = plan_with_template(lead)
        with tempfile.TemporaryDirectory() as tmp:
            store = AcquisitionStore(Path(tmp) / 'store.sqlite3')
            try:
                runner = ResearchRunner(
                    driver_factory=provider_driver_factory(make_router()),
                    store=store,
                    budgets=Budget(max_units=20, max_captures=4, max_ocr_calls=0,
                                   max_vlm_calls=0, max_steps=20))
                outcome = runner.run(plan, state_path=Path(tmp) / 'state.json')
            finally:
                store.close()
        self.assertTrue(outcome.facts)
        self.assertTrue(all(item.page_version.startswith('sha256:')
                            for item in outcome.facts))
        self.assertTrue(all(item.verified for item in outcome.facts))
        self.assertTrue(all(item.source_url == 'https://a.com/notice'
                            for item in outcome.facts))

    def test_failed_provider_becomes_open_failed(self) -> None:
        lead = ResearchLead(lead_id='l_bad', title='海风灯塔主题活动公告',
                            event_type='event',
                            source_urls=('https://a.com/notice',))
        plan = plan_with_template(lead)
        with tempfile.TemporaryDirectory() as tmp:
            store = AcquisitionStore(Path(tmp) / 'store.sqlite3')
            try:
                runner = ResearchRunner(
                    driver_factory=provider_driver_factory(
                        make_router(enabled=False)),
                    store=store,
                    budgets=Budget(max_units=20, max_captures=4, max_ocr_calls=0,
                                   max_vlm_calls=0, max_steps=20))
                outcome = runner.run(plan)
            finally:
                store.close()
        self.assertEqual(outcome.facts, ())
        self.assertEqual(outcome.stop_reason, 'sources_exhausted')
        self.assertEqual(outcome.sources_attempted, ('src1',))


if __name__ == '__main__':
    unittest.main()
