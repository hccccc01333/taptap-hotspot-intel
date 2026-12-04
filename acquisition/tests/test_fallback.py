"""fallback 离线测试：失败分类、重试上限、预算守卫、降级、状态恢复与坏输入。

所有测试只用脚本化 fake router 与固定时钟，不联网、不启动浏览器、不调用模型。
"""
from __future__ import annotations

import copy
import json
import unittest

from acquisition.fallback import (
    AttemptRecord,
    FallbackPolicy,
    FallbackRequest,
    FallbackRunner,
    FallbackState,
    classify_failure,
    is_retryable,
)
from acquisition.model import Evidence, stable_id
from acquisition.providers import ProviderRegistry, ProviderResult, ToolRouter
from acquisition.providers.fake import FakeProvider

URL = 'https://example.com/notice/1'
CANDIDATE = {'title': '活动公告', 'url': 'https://example.com/notice/1',
             'snippet': '活动截止日期为2026年11月20日', 'source': 'fake'}


# --------------------------------------------------------------------- 测试替身
def make_evidence(text: str = '活动时间为2026年11月10日。' * 4,
                  *, extraction: str = 'http', url: str = URL,
                  capture_id: str | None = None) -> Evidence:
    return Evidence(
        capture_id=capture_id or stable_id('capture_', {'text': text, 'url': url,
                                                        'extraction': extraction}),
        page_version='sha256:' + 'a' * 64,
        region='provider:' + extraction,
        extraction=extraction,
        text=text,
        source_url=url,
        verified=False,
        note='测试证据，未经核验',
        at='',
    )


class FakeCall:
    """与 ``ToolCall`` 同构的最小返回值（status / reason / evidence / candidates）。"""

    def __init__(self, status: str = 'ok', reason: str = '', *, evidence=None,
                 candidates=(), result=None) -> None:
        self.status = status
        self.reason = reason
        self.evidence = evidence
        self.candidates = tuple(candidates)
        self.result = result

    @property
    def ok(self) -> bool:
        return self.status == 'ok'


class ScriptedRouter:
    """按能力排队返回预设结果；未编排的调用会让测试暴露出来。"""

    def __init__(self, *, search=(), fetch=(), ocr=()) -> None:
        self._queues = {'search': list(search), 'fetch': list(fetch), 'ocr': list(ocr)}
        self.calls: list[tuple[str, str]] = []

    def _take(self, capability: str, label: str):
        self.calls.append((capability, label))
        queue = self._queues[capability]
        if not queue:
            raise RuntimeError(f'未编排的 {capability} 调用: {label!r}')
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def search(self, query: str, *, limit: int = 5):
        return self._take('search', query)

    def fetch(self, url: str):
        return self._take('fetch', url)

    def ocr(self, image):
        return self._take('ocr', str(image))


class FixedClock:
    """确定性时钟：每次读取前进 ``step`` 秒；默认不前进。"""

    def __init__(self, step: float = 0.0) -> None:
        self.now = 0.0
        self.step = float(step)

    def __call__(self) -> float:
        value = self.now
        self.now += self.step
        return value


def default_policy(**overrides) -> FallbackPolicy:
    values = {'max_attempts_per_stage': 2, 'max_calls': 6,
              'request_timeout_s': 30.0, 'max_elapsed_s': 1000.0}
    values.update(overrides)
    return FallbackPolicy(**values)


def run(router, request: FallbackRequest, *, policy: FallbackPolicy | None = None,
        clock=None, on_progress=None):
    return FallbackRunner(router, policy=policy or default_policy(),
                          clock=clock or FixedClock()).run(
        request, on_progress=on_progress)


# --------------------------------------------------------------------- 失败分类
class FailureClassificationTests(unittest.TestCase):
    def test_http_status_codes(self) -> None:
        cases = {
            'HTTP 401 API Key 缺失或无效': 'auth',
            'HTTP 403 Fetch 请求被安全策略拒绝': 'forbidden',
            'HTTP 404 未能获取可用的网页内容': 'not_found',
            'HTTP 429 超过 QPS / 并发识别上限': 'rate_limited',
            'HTTP 402 账号余额不足': 'quota',
            'HTTP 400 请求头或请求体不合法': 'invalid',
            'HTTP 500 服务器内部错误': 'server_error',
            'HTTP 503 服务繁忙': 'server_error',
            'HTTP 504 下游请求超时': 'timeout',
        }
        for reason, expected in cases.items():
            with self.subTest(reason=reason):
                self.assertEqual(classify_failure(reason), expected)

    def test_retryable_set(self) -> None:
        for kind in ('timeout', 'server_error', 'network'):
            self.assertTrue(is_retryable(kind), kind)
        for kind in ('auth', 'forbidden', 'not_found', 'rate_limited', 'quota',
                     'invalid', 'unavailable', 'blocked', 'budget', 'unknown'):
            self.assertFalse(is_retryable(kind), kind)

    def test_transport_and_structural_statuses(self) -> None:
        self.assertEqual(classify_failure('连接失败：TimeoutError: timed out'), 'timeout')
        self.assertEqual(
            classify_failure('连接失败：ConnectionResetError: reset by peer'), 'network')
        self.assertEqual(classify_failure('HTTP 503 服务繁忙', status='failed'),
                         'server_error')
        self.assertEqual(classify_failure('任意原因', status='unavailable'), 'unavailable')
        self.assertEqual(classify_failure('任意原因', status='blocked'), 'blocked')
        self.assertEqual(classify_failure('任意原因', status='budget_exhausted'), 'budget')
        self.assertEqual(classify_failure('未配置 DEEPSEEK_API_KEY'), 'unavailable')
        self.assertEqual(classify_failure('blocked:login_wall'), 'blocked')

    def test_unknown_is_not_retryable(self) -> None:
        self.assertEqual(classify_failure('随手写的奇怪错误'), 'unknown')
        self.assertFalse(is_retryable(classify_failure('随手写的奇怪错误')))


# --------------------------------------------------------------------- 主路径
class ChainSuccessTests(unittest.TestCase):
    def test_fetch_primary_success_is_ok(self) -> None:
        router = ScriptedRouter(fetch=[FakeCall('ok', evidence=make_evidence())])
        result = run(router, FallbackRequest('r1', stages=('fetch',), url=URL))
        self.assertTrue(result.ok)
        self.assertFalse(result.degraded)
        self.assertEqual(result.status, 'ok')
        self.assertEqual(result.attempt_count, 1)
        self.assertEqual(router.calls, [('fetch', URL)])
        self.assertFalse(result.evidence[0].verified)
        self.assertEqual(result.state.remaining_budget, 5)

    def test_search_then_fetch_is_ok(self) -> None:
        router = ScriptedRouter(
            search=[FakeCall('ok', candidates=(CANDIDATE,))],
            fetch=[FakeCall('ok', evidence=make_evidence())])
        result = run(router, FallbackRequest('r2', stages=('search', 'fetch'),
                                             query='明日方舟 新活动'))
        self.assertEqual(result.status, 'ok')
        self.assertEqual([(item.stage, item.status) for item in result.attempts],
                         [('search', 'ok'), ('fetch', 'ok')])
        self.assertEqual(router.calls[1], ('fetch', CANDIDATE['url']))
        self.assertEqual(result.candidates, (CANDIDATE,))
        self.assertFalse(result.state.degraded)

    def test_ocr_primary_success_is_ok(self) -> None:
        router = ScriptedRouter(ocr=[FakeCall('ok', evidence=make_evidence(
            '识别出的活动日期 2026年11月20日', extraction='ocr'))])
        result = run(router, FallbackRequest('r3', stages=('ocr',), image=object()))
        self.assertTrue(result.ok)
        self.assertEqual(result.evidence[0].extraction, 'ocr')
        self.assertEqual(result.attempt_count, 1)

    def test_search_without_candidates_degrades_to_fetch_url(self) -> None:
        router = ScriptedRouter(search=[FakeCall('ok', candidates=())],
                                fetch=[FakeCall('ok', evidence=make_evidence())])
        result = run(router, FallbackRequest('r4', stages=('search', 'fetch'),
                                             query='无结果查询', url=URL))
        self.assertEqual(result.status, 'degraded')
        self.assertFalse(result.ok)
        self.assertTrue(result.degraded)
        self.assertEqual(result.attempts[0].failure_kind, 'not_found')
        self.assertIn('search:not_found', result.gaps)
        self.assertEqual(result.attempt_count, 2)

    def test_provider_result_is_converted_to_evidence(self) -> None:
        payload = ProviderResult(provider='fake', capability='fetch', status='ok',
                                 url=URL, title='公告',
                                 text='活动时间为2026年11月10日。' * 5)
        router = ScriptedRouter(fetch=[FakeCall('ok', result=payload)])
        result = run(router, FallbackRequest('r5', stages=('fetch',), url=URL))
        self.assertTrue(result.ok)
        self.assertEqual(result.evidence[0].source_url, URL)
        self.assertFalse(result.evidence[0].verified)

    def test_search_provider_result_candidates(self) -> None:
        payload = ProviderResult(provider='fake', capability='search', status='ok',
                                 items=({'title': '公告', 'url': CANDIDATE['url'],
                                         'snippet': '摘要'},))
        router = ScriptedRouter(search=[FakeCall('ok', result=payload)],
                                fetch=[FakeCall('ok', evidence=make_evidence())])
        result = run(router, FallbackRequest('r6', stages=('search', 'fetch'),
                                             query='明日方舟', url=URL))
        self.assertTrue(result.ok)
        self.assertEqual(len(result.candidates), 1)
        self.assertEqual(router.calls[1], ('fetch', URL))


# --------------------------------------------------------------------- 重试/不可重试
class RetryTests(unittest.TestCase):
    def test_timeout_retried_then_ok(self) -> None:
        router = ScriptedRouter(fetch=[
            FakeCall('failed', '连接失败：TimeoutError: timed out'),
            FakeCall('ok', evidence=make_evidence()),
        ])
        result = run(router, FallbackRequest('r7', stages=('fetch',), url=URL),
                     policy=default_policy(max_attempts_per_stage=2, max_calls=3))
        self.assertTrue(result.ok)
        self.assertEqual([item.status for item in result.attempts], ['failed', 'ok'])
        self.assertEqual(result.gaps, ())
        self.assertTrue(any('重试' in note for note in result.notes))

    def test_5xx_retried_then_ok(self) -> None:
        router = ScriptedRouter(fetch=[
            FakeCall('failed', 'HTTP 503 服务繁忙'),
            FakeCall('ok', evidence=make_evidence()),
        ])
        result = run(router, FallbackRequest('r8', stages=('fetch',), url=URL),
                     policy=default_policy(max_attempts_per_stage=2))
        self.assertTrue(result.ok)
        self.assertEqual(result.attempts[0].failure_kind, 'server_error')
        self.assertTrue(result.attempts[0].retryable)

    def test_network_error_retried_then_ok(self) -> None:
        router = ScriptedRouter(fetch=[
            FakeCall('failed', '连接失败：ConnectionResetError: reset by peer'),
            FakeCall('ok', evidence=make_evidence()),
        ])
        result = run(router, FallbackRequest('r9', stages=('fetch',), url=URL),
                     policy=default_policy(max_attempts_per_stage=2))
        self.assertTrue(result.ok)
        self.assertEqual(result.attempts[0].failure_kind, 'network')

    def test_retry_cap_respected(self) -> None:
        router = ScriptedRouter(
            fetch=[FakeCall('failed', '连接失败：TimeoutError: timed out')] * 2,
            ocr=[FakeCall('ok', evidence=make_evidence('OCR 正文', extraction='ocr'))])
        result = run(router, FallbackRequest('r10', stages=('fetch', 'ocr'),
                                             url=URL, image=object()),
                     policy=default_policy(max_attempts_per_stage=2, max_calls=4))
        self.assertEqual(result.status, 'degraded')
        fetch_attempts = [item for item in result.attempts if item.stage == 'fetch']
        self.assertEqual(len(fetch_attempts), 2)
        self.assertEqual([item.attempt for item in fetch_attempts], [1, 2])
        self.assertIn('fetch:timeout', result.gaps)
        self.assertEqual(router.calls[-1][0], 'ocr')

    def test_401_not_retried_then_fails(self) -> None:
        router = ScriptedRouter(fetch=[FakeCall('failed', 'HTTP 401 API Key 缺失或无效')])
        result = run(router, FallbackRequest('r11', stages=('fetch',), url=URL),
                     policy=default_policy(max_attempts_per_stage=3))
        self.assertEqual(result.status, 'failed')
        self.assertEqual(router.calls, [('fetch', URL)])
        self.assertIn('fetch:auth', result.gaps)

    def test_403_not_retried_then_fails(self) -> None:
        router = ScriptedRouter(fetch=[FakeCall('failed', 'HTTP 403 安全策略拒绝')])
        result = run(router, FallbackRequest('r12', stages=('fetch',), url=URL),
                     policy=default_policy(max_attempts_per_stage=3))
        self.assertEqual(result.status, 'failed')
        self.assertEqual(len(router.calls), 1)
        self.assertIn('fetch:forbidden', result.gaps)

    def test_404_not_retried_then_fails(self) -> None:
        router = ScriptedRouter(fetch=[FakeCall('failed', 'HTTP 404 未能获取内容')])
        result = run(router, FallbackRequest('r13', stages=('fetch',), url=URL),
                     policy=default_policy(max_attempts_per_stage=3))
        self.assertEqual(result.status, 'failed')
        self.assertEqual(len(router.calls), 1)
        self.assertIn('fetch:not_found', result.gaps)

    def test_429_not_retried_then_fails(self) -> None:
        router = ScriptedRouter(fetch=[FakeCall('failed', 'HTTP 429 超过 QPS')])
        result = run(router, FallbackRequest('r14', stages=('fetch',), url=URL),
                     policy=default_policy(max_attempts_per_stage=3))
        self.assertEqual(result.status, 'failed')
        self.assertEqual(len(router.calls), 1)
        self.assertIn('fetch:rate_limited', result.gaps)

    def test_unavailable_not_retried(self) -> None:
        router = ScriptedRouter(fetch=[FakeCall('unavailable', '未配置 DEEPSEEK_API_KEY')])
        result = run(router, FallbackRequest('r15', stages=('fetch',), url=URL),
                     policy=default_policy(max_attempts_per_stage=3))
        self.assertEqual(result.status, 'failed')
        self.assertEqual(len(router.calls), 1)
        self.assertIn('fetch:unavailable', result.gaps)

    def test_blocked_not_retried_and_marked_external(self) -> None:
        router = ScriptedRouter(fetch=[FakeCall('blocked', 'login_wall')])
        result = run(router, FallbackRequest('r16', stages=('fetch',), url=URL),
                     policy=default_policy(max_attempts_per_stage=3))
        self.assertEqual(result.status, 'failed')
        self.assertEqual(len(router.calls), 1)
        self.assertIn('fetch:blocked', result.gaps)
        self.assertTrue(any('外部阻断' in note for note in result.notes))

    def test_unknown_error_not_retried(self) -> None:
        router = ScriptedRouter(fetch=[FakeCall('failed', '无法归类的错误')])
        result = run(router, FallbackRequest('r17', stages=('fetch',), url=URL),
                     policy=default_policy(max_attempts_per_stage=3))
        self.assertEqual(result.status, 'failed')
        self.assertEqual(len(router.calls), 1)
        self.assertIn('fetch:unknown', result.gaps)

    def test_quota_and_invalid_are_not_retried(self) -> None:
        cases = (('HTTP 402 账号余额不足', 'fetch:quota'),
                 ('HTTP 400 请求头或请求体不合法', 'fetch:invalid'))
        for reason, gap in cases:
            with self.subTest(reason=reason):
                router = ScriptedRouter(fetch=[FakeCall('failed', reason)])
                result = run(router, FallbackRequest('r17c', stages=('fetch',), url=URL),
                             policy=default_policy(max_attempts_per_stage=3))
                self.assertEqual(result.status, 'failed')
                self.assertEqual(len(router.calls), 1)
                self.assertIn(gap, result.gaps)

    def test_broken_call_object_becomes_invalid_failure(self) -> None:
        class BrokenCall:
            status = 'ok'
            reason = ''

            @property
            def ok(self):
                return True

            @property
            def evidence(self):
                raise RuntimeError('坏 ToolCall')

        router = ScriptedRouter(fetch=[BrokenCall()])
        result = run(router, FallbackRequest('r17b', stages=('fetch', 'summary'),
                                             url=URL, fallback_text='保底正文' * 20),
                     policy=default_policy(max_attempts_per_stage=1))
        self.assertEqual(result.status, 'degraded')
        self.assertEqual(result.attempts[0].failure_kind, 'invalid')
        self.assertIn('fetch:invalid', result.gaps)
        self.assertTrue(any('结果规范化失败' in note for note in result.notes))

    def test_router_budget_is_not_fallback_budget(self) -> None:
        router = ScriptedRouter(fetch=[
            FakeCall('budget_exhausted', 'fetch 调用预算已用尽')])
        result = run(router, FallbackRequest('r18', stages=('fetch', 'summary'),
                                             url=URL, fallback_text='已获正文' * 30),
                     policy=default_policy(max_attempts_per_stage=3))
        self.assertEqual(result.status, 'degraded')
        self.assertIn('fetch:budget', result.gaps)
        self.assertTrue(any('不是同一本账' in note for note in result.notes))
        self.assertEqual(result.attempt_count, 1)


# --------------------------------------------------------------------- 预算守卫
class BudgetTests(unittest.TestCase):
    def test_zero_budget_makes_no_calls(self) -> None:
        router = ScriptedRouter(fetch=[FakeCall('ok', evidence=make_evidence())])
        result = run(router, FallbackRequest('r19', stages=('fetch',), url=URL),
                     policy=FallbackPolicy(max_calls=0))
        self.assertEqual(result.status, 'budget_exhausted')
        self.assertEqual(result.attempt_count, 0)
        self.assertEqual(router.calls, [])
        self.assertIn('budget_exhausted', result.gaps)

    def test_budget_exhausted_after_retryable_failure(self) -> None:
        router = ScriptedRouter(fetch=[FakeCall('failed', 'HTTP 503 服务繁忙')])
        result = run(router, FallbackRequest('r20', stages=('fetch',), url=URL),
                     policy=default_policy(max_calls=1, max_attempts_per_stage=3))
        self.assertEqual(result.status, 'budget_exhausted')
        self.assertEqual(result.attempt_count, 1)
        self.assertEqual(result.state.remaining_budget, 0)
        self.assertIn('budget_exhausted', result.gaps)
        self.assertEqual(len(router.calls), 1)

    def test_budget_exhausted_preserves_search_candidates(self) -> None:
        router = ScriptedRouter(search=[FakeCall('ok', candidates=(CANDIDATE,))])
        result = run(router, FallbackRequest('r21', stages=('search', 'fetch'),
                                             query='明日方舟'),
                     policy=default_policy(max_calls=1, max_attempts_per_stage=1))
        self.assertEqual(result.status, 'budget_exhausted')
        self.assertEqual(result.attempt_count, 1)
        self.assertEqual(result.candidates, (CANDIDATE,))
        self.assertEqual(result.evidence, ())
        self.assertIn('budget_exhausted', result.gaps)

    def test_resume_state_with_evidence_and_zero_budget_preserves_evidence(self) -> None:
        evidence = make_evidence('之前已经取得的证据')
        state = FallbackState(request_id='r22', stage='fetch', remaining_budget=0,
                              evidence=(evidence,))
        result = FallbackRunner(ScriptedRouter(), policy=default_policy(max_calls=3),
                                clock=FixedClock()).run(
            FallbackRequest('r22', stages=('fetch',), url=URL), state=state)
        self.assertEqual(result.status, 'budget_exhausted')
        self.assertEqual(result.evidence, (evidence,))
        self.assertEqual(result.attempt_count, 0)
        self.assertIn('budget_exhausted', result.gaps)

    def test_total_elapsed_guard(self) -> None:
        router = ScriptedRouter(fetch=[FakeCall('failed', 'HTTP 503 服务繁忙')])
        result = run(router, FallbackRequest('r23', stages=('fetch',), url=URL),
                     policy=default_policy(max_calls=4, max_attempts_per_stage=3,
                                           request_timeout_s=10.0, max_elapsed_s=1.0),
                     clock=FixedClock(step=2.0))
        self.assertEqual(result.status, 'budget_exhausted')
        self.assertEqual(result.attempt_count, 1)
        self.assertIn('budget_exhausted', result.gaps)

    def test_request_timeout_discards_late_evidence(self) -> None:
        router = ScriptedRouter(fetch=[FakeCall('ok', evidence=make_evidence('迟到正文'))])
        result = run(router, FallbackRequest('r24', stages=('fetch', 'summary'),
                                             url=URL, fallback_text='回退正文' * 20),
                     policy=default_policy(max_attempts_per_stage=1, max_calls=3,
                                           request_timeout_s=1.0, max_elapsed_s=100.0),
                     clock=FixedClock(step=2.0))
        self.assertEqual(result.status, 'degraded')
        self.assertEqual(result.attempts[0].failure_kind, 'timeout')
        self.assertFalse(any('迟到正文' in item.text for item in result.evidence))
        self.assertTrue(any('超时' in note for note in result.notes))
        self.assertIn('fetch:timeout', result.gaps)


# --------------------------------------------------------------------- 降级与摘要
class DegradeAndGapTests(unittest.TestCase):
    def test_summary_fallback_is_degraded_and_marked_unverified(self) -> None:
        router = ScriptedRouter(fetch=[FakeCall('failed', 'HTTP 401 API Key 缺失或无效')])
        result = run(router, FallbackRequest('r25', stages=('fetch', 'summary'),
                                             url=URL, fallback_text='回退正文' * 100),
                     policy=default_policy(summary_chars=50))
        self.assertEqual(result.status, 'degraded')
        self.assertFalse(result.ok)
        evidence = result.evidence[0]
        self.assertEqual(len(evidence.text), 50)
        self.assertEqual(evidence.extraction, 'http')
        self.assertFalse(evidence.verified)
        self.assertEqual(evidence.at, '')
        self.assertTrue(evidence.page_version.startswith('sha256:'))
        self.assertIn('本地摘要降级', evidence.note)
        self.assertIn('fetch:auth', result.gaps)

    def test_summary_without_source_fails(self) -> None:
        result = run(ScriptedRouter(), FallbackRequest('r26', stages=('summary',),
                                                       url=URL))
        self.assertEqual(result.status, 'failed')
        self.assertEqual(result.attempt_count, 0)
        self.assertIn('summary:no_source', result.gaps)
        self.assertEqual(result.evidence, ())

    def test_skipped_ocr_does_not_call_router(self) -> None:
        result = run(ScriptedRouter(), FallbackRequest(
            'r27', stages=('ocr', 'summary'), fallback_text='可摘录正文' * 20))
        self.assertEqual(result.status, 'degraded')
        self.assertEqual(result.attempt_count, 0)
        self.assertTrue(any('没有 image' in note for note in result.notes))
        self.assertEqual(len(result.evidence), 1)

    def test_all_stages_skip_marks_no_evidence(self) -> None:
        result = run(ScriptedRouter(), FallbackRequest(
            'r28', stages=('fetch', 'ocr'), fallback_text='仅有一段文字'))
        self.assertEqual(result.status, 'failed')
        self.assertEqual(result.attempt_count, 0)
        self.assertIn('no_evidence', result.gaps)
        self.assertEqual(result.evidence, ())


# --------------------------------------------------------------------- 状态与恢复
class StateTests(unittest.TestCase):
    def test_state_roundtrip_through_json(self) -> None:
        router = ScriptedRouter(
            fetch=[FakeCall('failed', 'HTTP 401')],
            ocr=[FakeCall('ok', evidence=make_evidence('OCR', extraction='ocr'))])
        result = run(router, FallbackRequest('r29', stages=('fetch', 'ocr'),
                                             url=URL, image=object()),
                     policy=default_policy(max_attempts_per_stage=1))
        payload = result.state.as_dict()
        restored = FallbackState.from_dict(json.loads(json.dumps(payload, ensure_ascii=False)))
        self.assertEqual(restored, result.state)
        self.assertEqual(restored.as_dict(), payload)

    def test_resume_from_search_checkpoint(self) -> None:
        snapshots: list[FallbackState] = []
        first = ScriptedRouter(
            search=[FakeCall('ok', candidates=(CANDIDATE,))],
            fetch=[FakeCall('failed', 'HTTP 503 服务繁忙')])
        policy = default_policy(max_attempts_per_stage=1, max_calls=3)
        run(first, FallbackRequest('r30', stages=('search', 'fetch', 'summary'),
                                   query='明日方舟'),
            policy=policy, on_progress=snapshots.append)
        checkpoint = next(item for item in snapshots
                          if item.stage == 'fetch' and item.candidates)
        self.assertEqual(checkpoint.remaining_budget, 2)

        second = ScriptedRouter(fetch=[FakeCall('ok', evidence=make_evidence())])
        result = FallbackRunner(second, policy=policy, clock=FixedClock()).run(
            FallbackRequest('r30', stages=('search', 'fetch', 'summary'),
                            query='明日方舟'),
            state=checkpoint)
        self.assertTrue(result.ok)
        self.assertEqual(second.calls, [('fetch', CANDIDATE['url'])])
        self.assertEqual([item.stage for item in result.attempts],
                         ['search', 'fetch'])
        self.assertEqual(result.state.remaining_budget, 1)

    def test_resume_respects_persisted_budget(self) -> None:
        snapshots: list[FallbackState] = []
        first = ScriptedRouter(
            fetch=[FakeCall('failed', '连接失败：TimeoutError: timed out')])
        policy = default_policy(max_attempts_per_stage=2, max_calls=2)
        run(first, FallbackRequest('r31', stages=('fetch',), url=URL),
            policy=policy, on_progress=snapshots.append)
        checkpoint = next(item for item in snapshots
                          if item.stage == 'fetch' and item.attempts)
        self.assertEqual(checkpoint.remaining_budget, 1)

        second = ScriptedRouter(fetch=[FakeCall('ok', evidence=make_evidence())])
        result = FallbackRunner(second, policy=policy, clock=FixedClock()).run(
            FallbackRequest('r31', stages=('fetch',), url=URL), state=checkpoint)
        self.assertTrue(result.ok)
        self.assertEqual(result.attempt_count, 2)
        self.assertEqual(result.state.remaining_budget, 0)
        self.assertEqual(len(second.calls), 1)

    def test_resume_rejects_request_id_mismatch(self) -> None:
        state = FallbackState(request_id='other', stage='fetch', remaining_budget=1)
        with self.assertRaises(ValueError):
            FallbackRunner(ScriptedRouter(), clock=FixedClock()).run(
                FallbackRequest('r32', stages=('fetch',), url=URL), state=state)

    def test_resume_rejects_stage_outside_chain(self) -> None:
        state = FallbackState(request_id='r33', stage='ocr', remaining_budget=1)
        with self.assertRaises(ValueError):
            FallbackRunner(ScriptedRouter(), clock=FixedClock()).run(
                FallbackRequest('r33', stages=('fetch',), url=URL), state=state)

    def test_resume_rejects_budget_above_policy(self) -> None:
        state = FallbackState(request_id='r34', stage='fetch', remaining_budget=3)
        with self.assertRaises(ValueError):
            FallbackRunner(ScriptedRouter(), policy=FallbackPolicy(max_calls=2),
                           clock=FixedClock()).run(
                FallbackRequest('r34', stages=('fetch',), url=URL), state=state)

    def test_attempt_record_roundtrip(self) -> None:
        router = ScriptedRouter(fetch=[FakeCall('failed', 'HTTP 503 服务繁忙')])
        result = run(router, FallbackRequest('r35', stages=('fetch',), url=URL),
                     policy=default_policy(max_attempts_per_stage=1))
        record = result.attempts[0]
        self.assertEqual(AttemptRecord.from_dict(record.as_dict()), record)
        with self.assertRaises(ValueError):
            AttemptRecord.from_dict({'stage': 'fetch'})

    # ------------------------------------------------------------ 坏状态
    def _degraded_state_payload(self) -> dict:
        router = ScriptedRouter(
            fetch=[FakeCall('failed', 'HTTP 401 API Key 缺失或无效')])
        result = run(router, FallbackRequest('r36', stages=('fetch', 'summary'),
                                             url=URL, fallback_text='回退正文' * 20))
        return result.state.as_dict()

    def test_bad_state_is_not_a_dict(self) -> None:
        with self.assertRaises(ValueError):
            FallbackState.from_dict([])

    def test_bad_state_missing_key(self) -> None:
        payload = self._degraded_state_payload()
        payload.pop('stage')
        with self.assertRaises(ValueError):
            FallbackState.from_dict(payload)

    def test_bad_state_schema(self) -> None:
        payload = self._degraded_state_payload()
        payload['schema'] = 'acquisition-fallback-v9.9'
        with self.assertRaises(ValueError):
            FallbackState.from_dict(payload)

    def test_bad_state_negative_budget(self) -> None:
        payload = self._degraded_state_payload()
        payload['remaining_budget'] = -1
        with self.assertRaises(ValueError):
            FallbackState.from_dict(payload)

    def test_bad_state_unknown_stage(self) -> None:
        payload = self._degraded_state_payload()
        payload['stage'] = 'browse'
        with self.assertRaises(ValueError):
            FallbackState.from_dict(payload)

    def test_bad_state_extra_key(self) -> None:
        payload = self._degraded_state_payload()
        payload['unexpected'] = True
        with self.assertRaises(ValueError):
            FallbackState.from_dict(payload)

    def test_bad_state_attempt_number(self) -> None:
        payload = copy.deepcopy(self._degraded_state_payload())
        payload['attempts'][0]['attempt'] = 0
        with self.assertRaises(ValueError):
            FallbackState.from_dict(payload)

    def test_bad_state_evidence(self) -> None:
        payload = copy.deepcopy(self._degraded_state_payload())
        payload['evidence'][0]['capture_id'] = ''
        with self.assertRaises(ValueError):
            FallbackState.from_dict(payload)


# --------------------------------------------------------------------- 输入校验
class ValidationTests(unittest.TestCase):
    def test_request_requires_an_input(self) -> None:
        with self.assertRaises(ValueError):
            FallbackRequest('r37', stages=('fetch',))

    def test_request_rejects_unknown_stage(self) -> None:
        with self.assertRaises(ValueError):
            FallbackRequest('r38', stages=('browse',), url=URL)

    def test_request_rejects_duplicate_or_out_of_order_stages(self) -> None:
        with self.assertRaises(ValueError):
            FallbackRequest('r39', stages=('fetch', 'fetch'), url=URL)
        with self.assertRaises(ValueError):
            FallbackRequest('r40', stages=('fetch', 'search'), query='q', url=URL)

    def test_request_rejects_non_http_url(self) -> None:
        with self.assertRaises(ValueError):
            FallbackRequest('r41', stages=('fetch',), url='ftp://example.com/a')

    def test_request_rejects_empty_id(self) -> None:
        with self.assertRaises(ValueError):
            FallbackRequest('  ', stages=('fetch',), url=URL)

    def test_policy_rejects_bad_bounds(self) -> None:
        bad_values = (
            {'max_attempts_per_stage': 0},
            {'max_calls': -1},
            {'request_timeout_s': 0},
            {'request_timeout_s': float('nan')},
            {'max_elapsed_s': -1},
            {'summary_chars': 0},
            {'search_limit': 0},
        )
        for values in bad_values:
            with self.subTest(values=values), self.assertRaises(ValueError):
                FallbackPolicy(**values)

    def test_runner_rejects_router_missing_method(self) -> None:
        class OnlyFetch:
            def fetch(self, url):
                return FakeCall()

        with self.assertRaises(TypeError):
            FallbackRunner(OnlyFetch())

    def test_run_rejects_non_request(self) -> None:
        with self.assertRaises(TypeError):
            FallbackRunner(ScriptedRouter()).run(object())


# --------------------------------------------------------------------- 确定性
class DeterminismTests(unittest.TestCase):
    @staticmethod
    def _router() -> ScriptedRouter:
        return ScriptedRouter(
            search=[FakeCall('ok', candidates=(CANDIDATE,))],
            fetch=[FakeCall('ok', evidence=make_evidence())])

    def test_same_input_same_result(self) -> None:
        request = FallbackRequest('r42', stages=('search', 'fetch', 'summary'),
                                  query='明日方舟')
        first = run(self._router(), request)
        second = run(self._router(), request)
        self.assertEqual(first.as_dict(), second.as_dict())

    def test_summary_evidence_is_deterministic(self) -> None:
        request = FallbackRequest('r43', stages=('summary',),
                                  fallback_text='可摘录正文' * 30)
        first = run(ScriptedRouter(), request)
        second = run(ScriptedRouter(), request)
        self.assertEqual(first.evidence[0].as_dict(), second.evidence[0].as_dict())
        self.assertEqual(first.evidence[0].at, '')


# --------------------------------------------------------------------- 真实 ToolRouter
class ToolRouterIntegrationTests(unittest.TestCase):
    def test_real_tool_router_fetch_ok(self) -> None:
        provider = FakeProvider(name='fake', fetch_text='正文内容' * 30)
        registry = ProviderRegistry()
        registry.register(provider)
        router = ToolRouter(registry)
        result = run(router, FallbackRequest('r44', stages=('fetch',), url=URL))
        self.assertTrue(result.ok)
        self.assertEqual(provider.calls, ['fetch'])
        self.assertEqual(len(router.history), 1)
        self.assertFalse(result.evidence[0].verified)
        self.assertIn('provider fake', result.evidence[0].note)

    def test_real_tool_router_unavailable_then_summary(self) -> None:
        provider = FakeProvider(name='off', enabled=False, reason='未配置 DEEPSEEK_API_KEY')
        registry = ProviderRegistry()
        registry.register(provider)
        router = ToolRouter(registry)
        result = run(router, FallbackRequest('r45', stages=('fetch', 'summary'),
                                             url=URL, fallback_text='已有正文' * 30))
        self.assertEqual(result.status, 'degraded')
        self.assertEqual(result.attempts[0].failure_kind, 'unavailable')
        self.assertEqual(provider.calls, [])
        self.assertEqual(len(router.history), 1)
        self.assertEqual(len(result.evidence), 1)


if __name__ == '__main__':
    unittest.main()
