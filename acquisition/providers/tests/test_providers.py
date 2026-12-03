"""Provider 层测试：注册、路由、降级、证据适配与诚实可用性。"""
from __future__ import annotations

import unittest

from acquisition.providers import (
    ProviderRegistry,
    ProviderResult,
    ToolRouter,
    to_evidence,
    to_search_candidates,
    unavailable,
)
from acquisition.providers.deepseek import DeepSeekProvider
from acquisition.providers.fake import FakeProvider


class RegistryTests(unittest.TestCase):
    def test_candidates_sorted_by_priority(self) -> None:
        registry = ProviderRegistry()
        registry.register(FakeProvider(name='b'), priority=20)
        registry.register(FakeProvider(name='a'), priority=10)
        names = [item.name for item in registry.candidates('search')]
        self.assertEqual(names, ['a', 'b'])

    def test_unknown_capability_rejected(self) -> None:
        registry = ProviderRegistry()
        with self.assertRaises(ValueError):
            registry.register(FakeProvider(name='x', capabilities=('browse',)))
        with self.assertRaises(ValueError):
            registry.candidates('browse')

    def test_unavailable_provider_reported(self) -> None:
        registry = ProviderRegistry()
        registry.register(FakeProvider(name='off', enabled=False, reason='未配置'))
        candidate = registry.candidates('fetch')[0]
        self.assertFalse(candidate.available)
        self.assertEqual(candidate.reason, '未配置')

    def test_provider_exception_does_not_break_registry(self) -> None:
        class Broken(FakeProvider):
            def available(self):
                raise RuntimeError('boom')

        registry = ProviderRegistry()
        registry.register(Broken(name='broken'))
        candidate = registry.candidates('search')[0]
        self.assertFalse(candidate.available)
        self.assertIn('boom', candidate.reason)


class RouterTests(unittest.TestCase):
    def test_search_returns_candidates_not_evidence(self) -> None:
        provider = FakeProvider(name='fake', search_results=(
            {'title': 'A', 'url': 'https://a.com/1', 'snippet': 's1'},
            {'title': 'B', 'url': 'http://insecure', 'snippet': 's2'},
        ))
        registry = ProviderRegistry()
        registry.register(provider)
        router = ToolRouter(registry)
        call = router.search('the finals')
        self.assertTrue(call.ok)
        self.assertIsNone(call.evidence)
        self.assertEqual(len(call.candidates), 1)  # 非 https 被过滤
        self.assertEqual(call.candidates[0]['url'], 'https://a.com/1')
        self.assertEqual(call.provider, 'fake')

    def test_fetch_produces_unverified_evidence(self) -> None:
        provider = FakeProvider(name='fake', fetch_text='正文内容' * 20,
                                fetch_title='标题')
        registry = ProviderRegistry()
        registry.register(provider)
        call = ToolRouter(registry).fetch('https://a.com/1')
        self.assertTrue(call.ok)
        self.assertIsNotNone(call.evidence)
        self.assertFalse(call.evidence.verified)
        self.assertEqual(call.evidence.source_url, 'https://a.com/1')
        self.assertTrue(call.evidence.page_version.startswith('sha256:'))
        self.assertIn('provider fake', call.evidence.note)
        self.assertEqual(call.evidence.extraction, 'http')

    def test_failover_to_second_provider(self) -> None:
        broken = FakeProvider(name='broken', fail_with='timeout')
        good = FakeProvider(name='good', fetch_text='内容' * 20)
        registry = ProviderRegistry()
        registry.register(broken, priority=1)
        registry.register(good, priority=2)
        call = ToolRouter(registry).fetch('https://a.com/1')
        self.assertTrue(call.ok)
        self.assertEqual(call.provider, 'good')
        statuses = [item.status for item in call.attempts]
        self.assertEqual(statuses, ['failed', 'ok'])

    def test_all_providers_unavailable(self) -> None:
        registry = ProviderRegistry()
        registry.register(FakeProvider(name='off', enabled=False, reason='未配置'))
        call = ToolRouter(registry).fetch('https://a.com/1')
        self.assertFalse(call.ok)
        self.assertEqual(call.status, 'failed')
        self.assertIn('未配置', call.reason)

    def test_budget_stops_calls(self) -> None:
        provider = FakeProvider(name='fake', fetch_text='内容' * 20)
        registry = ProviderRegistry()
        registry.register(provider)
        router = ToolRouter(registry, limits={'fetch': 1})
        first = router.fetch('https://a.com/1')
        second = router.fetch('https://a.com/2')
        self.assertTrue(first.ok)
        self.assertEqual(second.status, 'budget_exhausted')
        self.assertEqual(router.remaining('fetch'), 0)

    def test_ocr_evidence_uses_ocr_channel(self) -> None:
        provider = FakeProvider(name='fake', ocr_text='图片里的文字')
        registry = ProviderRegistry()
        registry.register(provider)
        call = ToolRouter(registry).ocr('image-bytes')
        self.assertTrue(call.ok)
        self.assertEqual(call.evidence.extraction, 'ocr')
        self.assertFalse(call.evidence.verified)


class AdapterTests(unittest.TestCase):
    def test_failed_result_has_no_evidence(self) -> None:
        result = ProviderResult(provider='p', capability='fetch', status='failed',
                                error='x')
        self.assertIsNone(to_evidence(result))

    def test_empty_text_has_no_evidence(self) -> None:
        result = ProviderResult(provider='p', capability='fetch', status='ok',
                                url='https://a.com', text='   ')
        self.assertIsNone(to_evidence(result))

    def test_search_result_has_no_evidence(self) -> None:
        result = ProviderResult(provider='p', capability='search', status='ok',
                                items=({'title': 't', 'url': 'https://a.com'},))
        self.assertIsNone(to_evidence(result))
        self.assertEqual(len(to_search_candidates(result)), 1)

    def test_unavailable_helper_status(self) -> None:
        result = unavailable('p', 'search', '未配置')
        self.assertEqual(result.status, 'unavailable')
        self.assertFalse(result.ok)


class DeepSeekTests(unittest.TestCase):
    def test_reports_unavailable_without_key(self) -> None:
        provider = DeepSeekProvider(api_key='')
        available, reason = provider.available()
        self.assertFalse(available)
        self.assertIn('DEEPSEEK_API_KEY', reason)

    def test_reports_not_implemented_even_with_key(self) -> None:
        provider = DeepSeekProvider(api_key='fake-key')
        available, reason = provider.available()
        self.assertFalse(available)
        self.assertIn('未实现', reason)

    def test_calls_return_explicit_unavailable(self) -> None:
        provider = DeepSeekProvider(api_key='')
        for result in (provider.search('q'), provider.fetch('https://a.com'),
                       provider.ocr('img')):
            self.assertEqual(result.status, 'unavailable')
            self.assertIn('未实现', result.error)


if __name__ == '__main__':
    unittest.main()
