"""Provider 层测试：注册、路由、降级、证据适配与诚实可用性。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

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
    def test_history_records_every_call_including_failures(self) -> None:
        provider = FakeProvider(name='fake', fail_with='boom')
        registry = ProviderRegistry()
        registry.register(provider)
        router = ToolRouter(registry, limits={'fetch': 1})
        router.fetch('https://a.com/1')
        router.fetch('https://a.com/2')
        self.assertEqual([call.status for call in router.history],
                         ['failed', 'budget_exhausted'])
        self.assertEqual(router.history[0].reason, 'boom')
        self.assertEqual(router.calls['fetch'], 1)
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


SEARCH_OK = {'results': [{
    'rerank_score': 2.4,
    'title': 'Arknights 新活动情报',
    'url': 'https://example.com/a',
    'snippet': '短摘要',
    'summary': '长摘要',
    'content': '',
    'site_name': 'Example',
    'site_icon': 'https://example.com/favicon.ico',
    'date': '2026-06-01T00:00:00+00:00',
    'authority': 3,
}]}


def _ocr_poster(status: int, payload: object, sink: list | None = None):
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)

    def poster(url, headers, fields, files, timeout):
        if sink is not None:
            sink.append({'url': url, 'headers': headers, 'fields': fields,
                         'files': files, 'timeout': timeout})
        return status, text

    return poster


OCR_OK = {
    'id': 'ocr-test',
    'object': 'ocr.result',
    'created': 1762790000,
    'purpose': 'text_recognition',
    'page_count': 2,
    'pages': [
        {'index': 0, 'text': '第一页正文', 'finish_reason': 'stop'},
        {'index': 1, 'text': '第二页正文', 'finish_reason': 'stop'},
    ],
    'usage': {'input_tokens': 10, 'output_tokens': 20, 'total_tokens': 30},
}


def _poster(status: int, payload: object, sink: list | None = None):
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)

    def poster(url, headers, body, timeout):
        if sink is not None:
            sink.append({'url': url, 'headers': headers, 'body': body, 'timeout': timeout})
        return status, text

    return poster


class DeepSeekTests(unittest.TestCase):
    def test_reports_unavailable_without_key(self) -> None:
        provider = DeepSeekProvider(api_key='')
        available, reason = provider.available()
        self.assertFalse(available)
        self.assertIn('DEEPSEEK_API_KEY', reason)

    def test_available_with_key_and_declares_three_capabilities(self) -> None:
        provider = DeepSeekProvider(api_key='fake-key')
        self.assertEqual(provider.available(), (True, 'ok'))
        self.assertEqual(provider.capabilities, ('search', 'fetch', 'ocr'))

    def test_search_posts_documented_payload_and_parses(self) -> None:
        calls: list = []
        provider = DeepSeekProvider(api_key='fake-key', poster=_poster(200, SEARCH_OK, calls))
        result = provider.search('明日方舟 新活动', limit=5, need_content=True)
        self.assertTrue(result.ok)
        self.assertEqual(len(result.items), 1)
        item = result.items[0]
        self.assertEqual(item['url'], 'https://example.com/a')
        self.assertEqual(item['authority'], 3)
        self.assertEqual(item['rerank_score'], 2.4)
        self.assertEqual(result.cost['billed_requests'], 1)
        call = calls[0]
        self.assertEqual(call['url'], 'https://api.deepseek.com/v1/tools/search')
        self.assertEqual(call['headers']['Authorization'], 'Bearer fake-key')
        self.assertEqual(call['body'], {'query': '明日方舟 新活动', 'count': 5,
                                        'need_content': True})

    def test_search_empty_results_is_ok_and_unbilled(self) -> None:
        provider = DeepSeekProvider(api_key='fake-key', poster=_poster(200, {'results': []}))
        result = provider.search('no-such-thing', limit=3)
        self.assertTrue(result.ok)
        self.assertEqual(result.items, ())
        self.assertEqual(result.cost['billed_requests'], 0)

    def test_search_rejects_invalid_query_without_network(self) -> None:
        calls: list = []
        provider = DeepSeekProvider(api_key='fake-key', poster=_poster(200, SEARCH_OK, calls))
        for bad in ('', '   ', 'x' * 129, None):
            result = provider.search(bad)  # type: ignore[arg-type]
            self.assertEqual(result.status, 'failed')
        result = provider.search('q', limit=0)
        self.assertEqual(result.status, 'failed')
        result = provider.search('q', limit=51)
        self.assertEqual(result.status, 'failed')
        self.assertEqual(calls, [])

    def test_search_maps_http_errors_and_does_not_retry_429(self) -> None:
        error = {'error': {'message': "'count' must be between 1 and 50",
                           'type': 'invalid_request_error', 'param': None,
                           'code': 'invalid_request_error'}}
        for status, fragment in ((401, 'API Key'), (402, '余额'), (429, 'QPS')):
            calls: list = []
            provider = DeepSeekProvider(api_key='k', poster=_poster(status, error, calls))
            result = provider.search('q')
            self.assertEqual(result.status, 'failed')
            self.assertIn(fragment, result.error)
            self.assertIn('invalid_request_error', result.error)
            self.assertEqual(len(calls), 1)

    def test_search_rejects_malformed_payloads(self) -> None:
        bad_payloads = (
            {},
            {'results': 'nope'},
            {'results': [{'title': 'A'}]},
            {'results': [{'title': 'A', 'url': 'ftp://a'}]},
            {'results': [{'title': 'A', 'url': 'https://a', 'authority': 9}]},
            {'results': [{'title': 'A', 'url': 'https://a', 'rerank_score': 'high'}]},
        )
        for payload in bad_payloads:
            provider = DeepSeekProvider(api_key='k', poster=_poster(200, payload))
            result = provider.search('q')
            self.assertEqual(result.status, 'failed', payload)
            self.assertIn('响应解析失败', result.error)
        provider = DeepSeekProvider(api_key='k', poster=_poster(200, 'not-json'))
        self.assertEqual(provider.search('q').status, 'failed')

    def test_network_error_maps_to_failed(self) -> None:
        def boom(url, headers, body, timeout):
            raise TimeoutError('read timed out')

        provider = DeepSeekProvider(api_key='k', poster=boom)
        result = provider.search('q')
        self.assertEqual(result.status, 'failed')
        self.assertIn('连接失败', result.error)

    def test_fetch_returns_markdown_and_cost(self) -> None:
        calls: list = []
        provider = DeepSeekProvider(api_key='k', poster=_poster(
            200, {'title': 'Example article', 'content': '# 标题\n\n正文'}, calls))
        result = provider.fetch('https://example.com/a')
        self.assertTrue(result.ok)
        self.assertEqual(result.title, 'Example article')
        self.assertEqual(result.text, '# 标题\n\n正文')
        self.assertEqual(result.cost['chars'], len(result.text))
        self.assertEqual(result.cost['billed_requests'], 1)
        self.assertEqual(calls[0]['url'], 'https://api.deepseek.com/v1/tools/fetch')
        self.assertEqual(calls[0]['body'], {'url': 'https://example.com/a'})

    def test_fetch_rejects_invalid_urls_without_network(self) -> None:
        calls: list = []
        provider = DeepSeekProvider(api_key='k', poster=_poster(200, {}, calls))
        for bad in ('', 'ftp://a.com/x', 'https://user:pass@a.com/x',
                    'https://a.com/' + 'x' * 8192, 'https:// bad.com'):
            result = provider.fetch(bad)
            self.assertEqual(result.status, 'failed', bad)
        self.assertEqual(calls, [])

    def test_fetch_empty_content_fails(self) -> None:
        provider = DeepSeekProvider(api_key='k', poster=_poster(
            200, {'title': 'T', 'content': '  '}))
        result = provider.fetch('https://example.com/a')
        self.assertEqual(result.status, 'failed')
        self.assertIn('正文为空', result.error)

    def test_fetch_maps_404_and_403(self) -> None:
        for status, fragment in ((404, '未能获取'), (403, '安全策略')):
            provider = DeepSeekProvider(api_key='k', poster=_poster(status, {
                'error': {'message': 'blocked', 'code': 'forbidden'}}))
            result = provider.fetch('https://example.com/a')
            self.assertEqual(result.status, 'failed')
            self.assertIn(fragment, result.error)
            self.assertIn('blocked', result.error)

    def test_calls_without_key_report_unavailable(self) -> None:
        provider = DeepSeekProvider(api_key='')
        for result in (provider.search('q'), provider.fetch('https://a.com/x')):
            self.assertEqual(result.status, 'unavailable')
            self.assertIn('DEEPSEEK_API_KEY', result.error)

    def test_ocr_posts_multipart_and_joins_pages(self) -> None:
        calls: list = []
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'scan.png'
            path.write_bytes(b'\x89PNG\r\n')
            provider = DeepSeekProvider(api_key='k',
                                        ocr_poster=_ocr_poster(200, OCR_OK, calls))
            result = provider.ocr(str(path))
        self.assertTrue(result.ok)
        self.assertEqual(result.text, '第一页正文\n\n第二页正文')
        self.assertEqual(result.title, 'scan.png')
        self.assertEqual(result.cost['pages'], 2)
        self.assertEqual(result.cost['truncated_pages'], 0)
        self.assertEqual(result.error, '')
        call = calls[0]
        self.assertEqual(call['url'], 'https://api.deepseek.com/v1/tools/ocr')
        self.assertEqual(call['headers']['Authorization'], 'Bearer k')
        self.assertEqual(call['fields'], {'purpose': 'text_recognition'})
        filename, data, content_type = call['files']['file']
        self.assertEqual(filename, 'scan.png')
        self.assertEqual(data, b'\x89PNG\r\n')
        self.assertEqual(content_type, 'image/png')

    def test_ocr_truncated_page_is_ok_but_flagged(self) -> None:
        payload = {'object': 'ocr.result', 'purpose': 'text_recognition', 'page_count': 2,
                   'pages': [{'index': 0, 'text': 'A', 'finish_reason': 'stop'},
                             {'index': 1, 'text': 'B', 'finish_reason': 'length'}]}
        provider = DeepSeekProvider(api_key='k', ocr_poster=_ocr_poster(200, payload))
        result = provider.ocr(b'img')
        self.assertTrue(result.ok)
        self.assertIn('不完整', result.error)
        self.assertEqual(result.cost['truncated_pages'], 1)

    def test_ocr_error_object_on_200_fails(self) -> None:
        payload = {'error': {'message': 'OCR did not finish in time',
                             'type': 'gateway_timeout_error', 'param': None,
                             'code': 'gateway_timeout_error'}}
        provider = DeepSeekProvider(api_key='k', ocr_poster=_ocr_poster(200, payload))
        result = provider.ocr(b'img')
        self.assertEqual(result.status, 'failed')
        self.assertIn('gateway_timeout_error', result.error)

    def test_ocr_maps_http_errors_without_retry(self) -> None:
        for status, fragment in ((413, '大小限制'), (429, '并发'), (503, '繁忙')):
            calls: list = []
            provider = DeepSeekProvider(
                api_key='k',
                ocr_poster=_ocr_poster(status, {'error': {'message': 'x'}}, calls))
            result = provider.ocr(b'img')
            self.assertEqual(result.status, 'failed')
            self.assertIn(fragment, result.error)
            self.assertEqual(len(calls), 1)

    def test_ocr_rejects_bad_purpose_and_missing_file_without_network(self) -> None:
        calls: list = []
        provider = DeepSeekProvider(api_key='k',
                                    ocr_poster=_ocr_poster(200, OCR_OK, calls))
        self.assertEqual(provider.ocr(b'img', purpose='translate').status, 'failed')
        self.assertEqual(provider.ocr('missing-file.pdf').status, 'failed')
        self.assertEqual(calls, [])

    def test_ocr_rejects_malformed_payloads(self) -> None:
        bad_payloads = (
            {'object': 'ocr.result', 'purpose': 'text_recognition', 'page_count': 1,
             'pages': [{'index': 1, 'text': 'A', 'finish_reason': 'stop'}]},
            {'object': 'ocr.result', 'purpose': 'text_recognition', 'page_count': 2,
             'pages': [{'index': 0, 'text': 'A', 'finish_reason': 'stop'}]},
            {'object': 'ocr.result', 'purpose': 'text_recognition', 'page_count': 1,
             'pages': [{'index': 0, 'text': 'A', 'finish_reason': 'weird'}]},
            {'object': 'other', 'purpose': 'text_recognition', 'page_count': 0,
             'pages': []},
        )
        for payload in bad_payloads:
            provider = DeepSeekProvider(api_key='k',
                                        ocr_poster=_ocr_poster(200, payload))
            result = provider.ocr(b'img')
            self.assertEqual(result.status, 'failed', payload)
            self.assertIn('响应解析失败', result.error)


SAMPLES = (Path(__file__).resolve().parents[3] / 'docs_local' / 'evaluations'
           / 'deepseek-provider-20261203')


@unittest.skipUnless((SAMPLES / 'search_ok.json').is_file()
                     and (SAMPLES / 'fetch_ok.json').is_file()
                     and (SAMPLES / 'ocr_ok.json').is_file(),
                     '录制的真实样本在 docs_local（不入库），CI 无样本时跳过')
class DeepSeekRecordedSampleTests(unittest.TestCase):
    def _replay(self, name: str):
        record = json.loads((SAMPLES / name).read_text(encoding='utf-8'))
        response = record['response']
        text = response if isinstance(response, str) else json.dumps(
            response, ensure_ascii=False)
        return record, text

    def test_search_sample_replays_without_guessing(self) -> None:
        record, text = self._replay('search_ok.json')
        provider = DeepSeekProvider(api_key='k',
                                    poster=_poster(record['http_status'], text))
        result = provider.search(record['request']['query'],
                                 limit=record['request'].get('count', 5))
        self.assertTrue(result.ok)
        self.assertEqual(len(result.items), len(record['response']['results']))

    def test_fetch_sample_replays_into_evidence_contract(self) -> None:
        record, text = self._replay('fetch_ok.json')
        provider = DeepSeekProvider(api_key='k',
                                    poster=_poster(record['http_status'], text))
        result = provider.fetch(record['request']['url'])
        self.assertTrue(result.ok)
        self.assertTrue(result.text.strip())
        evidence = to_evidence(result)
        self.assertIsNotNone(evidence)
        self.assertFalse(evidence.verified)
        self.assertTrue(evidence.page_version.startswith('sha256:'))
        self.assertEqual(evidence.source_url, record['request']['url'])

    def test_ocr_sample_replays_into_evidence_contract(self) -> None:
        record, text = self._replay('ocr_ok.json')
        provider = DeepSeekProvider(api_key='k',
                                    ocr_poster=_ocr_poster(record['http_status'], text))
        result = provider.ocr(b'sample', purpose=record['request']['purpose'])
        # 回放用内存字节，只校验「录制响应 → 解析 → 证据」链路
        self.assertTrue(result.ok)
        self.assertGreaterEqual(result.cost['pages'], 1)
        self.assertTrue(result.text.strip())
        evidence = to_evidence(result)
        self.assertIsNotNone(evidence)
        self.assertFalse(evidence.verified)
        self.assertEqual(evidence.extraction, 'ocr')



if __name__ == '__main__':
    unittest.main()
