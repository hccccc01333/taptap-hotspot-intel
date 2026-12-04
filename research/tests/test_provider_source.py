"""research.provider_source 测试：HTTP 来源驱动、fallback 降级接线与研究循环接入。

全部使用 fake provider / 脚本化 provider，不联网、不启动浏览器。
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from acquisition.fallback import FallbackPolicy
from acquisition.model import Budget, Objective, ResearchGoal
from acquisition.providers import ProviderRegistry, ProviderResult, ToolRouter
from acquisition.providers.fake import FakeProvider
from acquisition.store import AcquisitionStore
from research.loop import ResearchRunner
from research.model import ResearchLead
from research.planner import plan_with_template
from research.provider_source import (
    DEGRADED_MARK,
    ProviderDriver,
    ProviderSourceError,
    provider_driver_factory,
)

URL = 'https://a.com/notice'

BODY = (
    '海风灯塔主题活动公告。\n'
    '本次活动由「海风社」官方公布，将于2026年12月10日正式开启，持续至2026年12月31日。\n'
    '活动期间，玩家可以参与「点亮灯塔」任务，完成任务即可获得徽章。\n'
    '集齐五枚徽章可兑换限定头像框，奖励领取需要绑定账号。\n')

#: 只有拿到这段「已获正文」时，降级链才允许接入本地 summary 阶段。
EXCERPT = ('据玩家转述，海风灯塔活动将于12月10日开启，奖励为限定头像框；'
           '该说法尚未获得官方页面确认。')


def make_router(*, text: str = BODY, enabled: bool = True) -> ToolRouter:
    registry = ProviderRegistry()
    registry.register(FakeProvider(name='fake-http', fetch_text=text,
                                   fetch_title='公告', enabled=enabled,
                                   reason='未配置'))
    return ToolRouter(registry)


def ok_result(text: str = BODY, *, url: str = URL) -> ProviderResult:
    return ProviderResult(provider='scripted', capability='fetch', status='ok',
                          url=url, title='公告', text=text)


def failed_result(error: str) -> ProviderResult:
    return ProviderResult(provider='scripted', capability='fetch',
                          status='failed', error=error)


class ScriptedProvider:
    """按序返回 fetch 结果的 provider；用尽即抛错，让多余调用暴露出来。"""

    name = 'scripted'
    capabilities = ('search', 'fetch', 'ocr')

    def __init__(self, results: tuple[ProviderResult | Exception, ...] = ()) -> None:
        self.results = list(results)
        self.calls: list[str] = []

    def available(self) -> tuple[bool, str]:
        return True, 'ok'

    def search(self, query: str, *, limit: int = 5) -> ProviderResult:
        raise AssertionError('ProviderDriver 不应调用 search')

    def fetch(self, url: str) -> ProviderResult:
        self.calls.append(url)
        if not self.results:
            raise AssertionError('fetch 次数超出编排')
        item = self.results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def ocr(self, image):
        raise AssertionError('ProviderDriver 不应调用 ocr')


def make_scripted_router(provider: ScriptedProvider) -> ToolRouter:
    registry = ProviderRegistry()
    registry.register(provider)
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


def goal() -> ResearchGoal:
    return ResearchGoal(task_id='t', question='q',
                        objectives=(Objective(objective_id='o', question='q'),))


class FallbackWiringTests(unittest.TestCase):
    """取证路径接 acquisition.fallback：重试、降级、预算与错误语义。"""

    def test_success_path_unchanged(self) -> None:
        provider = ScriptedProvider([ok_result()])
        router = make_scripted_router(provider)
        driver = ProviderDriver(url=URL, router=router)
        view = driver.open(goal())
        self.assertEqual(view.url, URL)
        self.assertEqual(view.regions[0].text, BODY)
        # 正常成功：一次调用、一条 provider-calls 记录、结果仍是 ok。
        self.assertEqual(provider.calls, [URL])
        self.assertEqual(len(router.history), 1)
        self.assertEqual(driver.fallback.status, 'ok')
        self.assertFalse(driver.degraded)
        self.assertEqual(driver.gaps, ())
        observation = driver.extract(view, view.regions[0], 'dom')
        self.assertEqual(observation.text, BODY)
        self.assertNotIn(DEGRADED_MARK, observation.note)

    def test_timeout_retried_then_succeeds(self) -> None:
        provider = ScriptedProvider([failed_result('read timeout'), ok_result()])
        router = make_scripted_router(provider)
        driver = ProviderDriver(url=URL, router=router)
        view = driver.open(goal())
        self.assertEqual(view.regions[0].text, BODY)
        self.assertEqual(len(provider.calls), 2)
        # provider-calls 保留每次尝试（含重试），不是只留最终结果。
        self.assertEqual(len(router.history), 2)
        result = driver.fallback
        self.assertEqual([item.failure_kind for item in result.attempts],
                         ['timeout', ''])
        self.assertTrue(result.attempts[0].retryable)
        self.assertEqual(result.status, 'ok')  # 同阶段重试恢复仍算主路径成功
        self.assertFalse(driver.degraded)

    def test_timeout_degrades_to_local_summary(self) -> None:
        provider = ScriptedProvider([failed_result('read timeout')] * 2)
        router = make_scripted_router(provider)
        driver = ProviderDriver(url=URL, router=router, fallback_text=EXCERPT)
        view = driver.open(goal())
        self.assertEqual(len(provider.calls), 2)  # 单阶段上限内重试后降级
        self.assertEqual(driver.fallback.status, 'degraded')
        self.assertTrue(driver.degraded)
        self.assertFalse(driver.fallback.ok)  # degraded 不是成功
        self.assertIn('fetch:timeout', driver.gaps)
        self.assertEqual(view.regions[0].text, EXCERPT)
        observation = driver.extract(view, view.regions[0], 'dom')
        self.assertIn(DEGRADED_MARK, observation.note)
        self.assertIn('不是成功', observation.note)
        summary = driver.fallback_summary()
        self.assertEqual(summary['status'], 'degraded')
        self.assertTrue(summary['degraded'])
        self.assertFalse(summary['ok'])
        self.assertEqual(summary['attempts'], 2)
        self.assertEqual(len(summary['records']), 2)

    def test_auth_error_not_retried(self) -> None:
        provider = ScriptedProvider([failed_result('HTTP 401 Unauthorized')])
        router = make_scripted_router(provider)
        driver = ProviderDriver(url=URL, router=router)
        with self.assertRaises(ProviderSourceError) as ctx:
            driver.open(goal())
        # 不可重试：只调用一次，错误语义不变（仍抛 ProviderSourceError）。
        self.assertEqual(provider.calls, [URL])
        self.assertEqual(len(router.history), 1)
        self.assertIn('401', str(ctx.exception))
        self.assertEqual(driver.fallback.status, 'failed')
        record = driver.fallback.attempts[0]
        self.assertEqual(record.failure_kind, 'auth')
        self.assertFalse(record.retryable)

    def test_auth_error_degrades_without_retry_when_excerpt_given(self) -> None:
        provider = ScriptedProvider([failed_result('HTTP 401 Unauthorized')])
        driver = ProviderDriver(url=URL, router=make_scripted_router(provider),
                                fallback_text=EXCERPT)
        view = driver.open(goal())
        self.assertEqual(len(provider.calls), 1)  # 仍不重试
        self.assertTrue(driver.degraded)
        self.assertEqual(view.regions[0].text, EXCERPT)

    def test_zero_budget_makes_no_provider_call(self) -> None:
        provider = ScriptedProvider([])
        router = make_scripted_router(provider)
        driver = ProviderDriver(url=URL, router=router,
                                policy=FallbackPolicy(max_attempts_per_stage=1,
                                                      max_calls=0),
                                fallback_text=EXCERPT)
        with self.assertRaises(ProviderSourceError) as ctx:
            driver.open(goal())
        self.assertEqual(provider.calls, [])
        self.assertEqual(router.history, [])
        self.assertIn('预算', str(ctx.exception))
        self.assertEqual(driver.fallback.status, 'budget_exhausted')

    def test_budget_stops_retry_after_one_attempt(self) -> None:
        provider = ScriptedProvider([failed_result('request timeout')])
        router = make_scripted_router(provider)
        driver = ProviderDriver(url=URL, router=router,
                                policy=FallbackPolicy(max_attempts_per_stage=2,
                                                      max_calls=1,
                                                      max_elapsed_s=999.0))
        with self.assertRaises(ProviderSourceError) as ctx:
            driver.open(goal())
        self.assertEqual(len(provider.calls), 1)
        self.assertIn('预算', str(ctx.exception))
        self.assertEqual(driver.fallback.status, 'budget_exhausted')

    def test_unavailable_provider_still_open_failed(self) -> None:
        driver = ProviderDriver(url=URL, router=make_router(enabled=False))
        with self.assertRaises(ProviderSourceError):
            driver.open(goal())
        self.assertEqual(driver.fallback.status, 'failed')
        self.assertFalse(driver.degraded)

    def test_bad_policy_and_text_rejected(self) -> None:
        with self.assertRaises(TypeError):
            ProviderDriver(url=URL, router=make_router(), policy='x')  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            ProviderDriver(url=URL, router=make_router(), fallback_text=None)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            ProviderDriver(url=URL, router=make_router(), timeout=0)


class RunnerDegradedTests(unittest.TestCase):
    """降级结果要进入研究证据（Evidence.note），而不仅是驱动内部状态。"""

    def test_degraded_evidence_is_stored_with_marker(self) -> None:
        lead = ResearchLead(lead_id='l_degraded', title='海风灯塔主题活动公告',
                            event_type='event', source_urls=(URL,))
        plan = plan_with_template(lead)
        router = make_scripted_router(
            ScriptedProvider([failed_result('read timeout')] * 2))
        factory = provider_driver_factory(router, fallback_text=EXCERPT)
        with tempfile.TemporaryDirectory() as tmp:
            store = AcquisitionStore(Path(tmp) / 'store.sqlite3')
            try:
                runner = ResearchRunner(
                    driver_factory=factory, store=store,
                    budgets=Budget(max_units=20, max_captures=4, max_ocr_calls=0,
                                   max_vlm_calls=0, max_steps=20))
                runner.run(plan)
                driver = factory.drivers[0]
                capture_id = driver.fallback.evidence[-1].capture_id
                stored = store.evidence_by_capture(capture_id)
                records = factory.fallback_records()
            finally:
                store.close()
        self.assertTrue(driver.degraded)
        self.assertIsNotNone(stored)
        self.assertIn(DEGRADED_MARK, stored.note)
        self.assertFalse(stored.verified)  # 降级不等于事实成立
        self.assertEqual(len(records), 1)
        self.assertTrue(records[0]['degraded'])
        self.assertEqual(records[0]['status'], 'degraded')


if __name__ == '__main__':
    unittest.main()
