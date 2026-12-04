# -*- coding: utf-8 -*-
"""deepseek_capability_audit 的纯函数与离线管线测试（不联网）。

覆盖：查询本地校验、计费口径、记录收敛、汇总、报告渲染、检查表预算，
以及 ``run_audit(dry_run=True)`` 写盘管线。所有 provider 调用都注入假 poster，
不会访问 api.deepseek.com。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(os.path.dirname(_HERE))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:  # OCR 图片依赖 Pillow；缺库时只跳过涉及绘图的测试
    import PIL  # noqa: F401
    _PIL_AVAILABLE = True
except Exception:  # pragma: no cover - 本仓库环境有 Pillow
    _PIL_AVAILABLE = False

from acquisition.providers.base import ProviderResult, failed  # noqa: E402
from acquisition.providers.deepseek import DeepSeekProvider  # noqa: E402
from scripts.deepseek_capability_audit import (  # noqa: E402
    AUDIT_CHECKS,
    BILLING_NOTE,
    MAX_NETWORK_CALLS,
    OCR_PRICE_YUAN_PER_PAGE,
    SEARCH_PRICE_YUAN,
    AuditCheck,
    billing_for,
    build_ocr_sample,
    build_record,
    build_skipped_record,
    estimated_network_calls,
    local_query_problem,
    matches_expectation,
    public_request,
    redact,
    render_report,
    run_audit,
    summarize,
)


def _check(check_id: str) -> AuditCheck:
    return next(check for check in AUDIT_CHECKS if check.id == check_id)


def _search_result(items: int = 2, chars: int = 120, status: str = 'ok') -> ProviderResult:
    payload = tuple({'title': f't{index}', 'url': f'https://example.com/{index}'}
                    for index in range(items))
    cost = ({'requests': 1, 'billed_requests': 1 if items else 0,
             'items': items, 'chars': chars} if status == 'ok'
            else {'requests': 1, 'billed_requests': 0, 'items': 0, 'chars': 0})
    return ProviderResult(provider='deepseek', capability='search', status=status,
                          items=payload if status == 'ok' else (), cost=cost)


def _fetch_result(chars: int = 100, status: str = 'ok') -> ProviderResult:
    if status != 'ok':
        return failed('deepseek', 'fetch', 'HTTP 404 未能获取可用的网页内容')
    return ProviderResult(provider='deepseek', capability='fetch', status='ok',
                          url='https://example.com/a', text='正' * chars,
                          cost={'requests': 1, 'billed_requests': 1, 'chars': chars})


def _ocr_result(chars: int = 3, pages: int = 1, status: str = 'ok') -> ProviderResult:
    if status != 'ok':
        return failed('deepseek', 'ocr', 'HTTP 401 API Key 缺失或无效')
    return ProviderResult(provider='deepseek', capability='ocr', status='ok',
                          text='页' * chars,
                          cost={'requests': 1, 'pages': pages,
                                'truncated_pages': 0, 'chars': chars})


class QueryValidationTests(unittest.TestCase):
    def test_blank_rejected(self) -> None:
        self.assertEqual(local_query_problem(''), 'query 不能为空白')
        self.assertEqual(local_query_problem('   \n'), 'query 不能为空白')

    def test_too_long_rejected(self) -> None:
        self.assertIn('128', local_query_problem('明' * 129))
        self.assertEqual(local_query_problem('明' * 128), '')

    def test_non_string_rejected(self) -> None:
        self.assertEqual(local_query_problem(None), 'query 必须是字符串')
        self.assertEqual(local_query_problem(123), 'query 必须是字符串')

    def test_normal_query_allowed(self) -> None:
        self.assertEqual(local_query_problem('明日方舟 新活动'), '')

    def test_provider_rejects_locally_without_any_request(self) -> None:
        calls: list[str] = []

        def poster(url, headers, body, timeout):
            calls.append(url)
            return 200, '{"results": []}'

        provider = DeepSeekProvider(api_key='offline-test-key', poster=poster)
        for query in ('', '   ', '明' * 129):
            result = provider.search(query)
            self.assertEqual(result.status, 'failed')
            self.assertTrue(local_query_problem(query))
        self.assertEqual(calls, [])
        # 合法 query 才真正打到 poster，说明上面的 0 次不是 poster 失效
        self.assertEqual(provider.search('明日方舟').status, 'ok')
        self.assertEqual(len(calls), 1)


class BillingTests(unittest.TestCase):
    def test_search_bills_successful_requests_only(self) -> None:
        charged = billing_for('search', 'ok', {'billed_requests': 1, 'items': 2})
        self.assertEqual(charged['billed_units'], 1)
        self.assertAlmostEqual(charged['yuan'], SEARCH_PRICE_YUAN)

    def test_search_without_results_costs_nothing(self) -> None:
        self.assertEqual(
            billing_for('search', 'ok', {'billed_requests': 0, 'items': 0})['yuan'], 0.0)

    def test_failed_and_skipped_cost_nothing(self) -> None:
        self.assertEqual(billing_for('search', 'failed', {'billed_requests': 1})['yuan'], 0.0)
        self.assertEqual(billing_for('fetch', 'failed', {'requests': 1})['yuan'], 0.0)
        self.assertEqual(billing_for('ocr', 'skipped', {'pages': 3})['yuan'], 0.0)

    def test_fetch_charges_one_successful_request(self) -> None:
        self.assertAlmostEqual(billing_for('fetch', 'ok', {'chars': 10})['yuan'], 0.005)

    def test_ocr_charges_per_page(self) -> None:
        charged = billing_for('ocr', 'ok', {'pages': 3})
        self.assertEqual(charged['billed_units'], 3)
        self.assertAlmostEqual(charged['yuan'], 3 * OCR_PRICE_YUAN_PER_PAGE)


class RedactTests(unittest.TestCase):
    def test_bearer_and_sk_secrets_removed(self) -> None:
        text = 'Authorization: Bearer sk-abcdef123456789 失败'
        cleaned = redact(text)
        self.assertNotIn('Bearer', cleaned)
        self.assertNotIn('sk-abcdef', cleaned)
        self.assertIn('[redacted]', cleaned)
        self.assertIn('失败', cleaned)

    def test_plain_text_untouched(self) -> None:
        self.assertEqual(redact('HTTP 404 未能获取可用的网页内容'),
                         'HTTP 404 未能获取可用的网页内容')


class RecordTests(unittest.TestCase):
    def test_ok_search_record_has_no_credential(self) -> None:
        check = _check('search_basic')
        record = build_record(check, _search_result(items=2, chars=120),
                              elapsed_ms=12.6, requests_sent=1, http_status=200)
        self.assertEqual(record['status'], 'ok')
        self.assertEqual(record['elapsed_ms'], 13)
        self.assertEqual(record['chars'], 120)
        self.assertEqual(record['items'], 2)
        self.assertEqual(record['retries'], 0)
        self.assertTrue(record['matched_expectation'])
        serialized = json.dumps(record, ensure_ascii=False)
        self.assertNotIn('Authorization', serialized)
        self.assertNotIn('Bearer', serialized)
        self.assertNotIn('api_key', serialized)

    def test_failed_fetch_keeps_error_and_cost_zero(self) -> None:
        check = _check('fetch_404')
        record = build_record(check, _fetch_result(status='failed'),
                              elapsed_ms=88.0, requests_sent=1, http_status=404)
        self.assertEqual(record['status'], 'failed')
        self.assertIn('404', record['error'])
        self.assertEqual(record['cost']['yuan'], 0.0)
        self.assertTrue(record['matched_expectation'])

    def test_error_text_is_redacted(self) -> None:
        result = failed('deepseek', 'search',
                        'HTTP 401 API Key 缺失或无效：Bearer sk-secret123456789')
        record = build_record(_check('auth_invalid_key'), result,
                              elapsed_ms=5.0, requests_sent=1, http_status=401)
        self.assertNotIn('sk-secret', json.dumps(record, ensure_ascii=False))

    def test_local_rejection_must_not_send_requests(self) -> None:
        check = _check('search_blank')
        self.assertTrue(matches_expectation(check, 'failed', 0))
        self.assertFalse(matches_expectation(check, 'failed', 1))
        self.assertFalse(matches_expectation(check, 'ok', 0))
        self.assertFalse(matches_expectation(check, 'skipped', 0))

    def test_local_rejection_record_flags_mismatch_when_request_sent(self) -> None:
        record = build_record(_check('search_blank'),
                              failed('deepseek', 'search', 'query 不能为空白'),
                              elapsed_ms=1.0, requests_sent=1, http_status=None)
        self.assertFalse(record['matched_expectation'])

    def test_skipped_record_is_not_a_charged_call(self) -> None:
        record = build_skipped_record(_check('fetch_404'), '网络调用预算已用尽')
        self.assertEqual(record['status'], 'skipped')
        self.assertEqual(record['requests_sent'], 0)
        self.assertEqual(record['cost']['yuan'], 0.0)
        self.assertFalse(record['matched_expectation'])

    def test_public_request_truncates_long_query(self) -> None:
        check = _check('search_too_long')
        request = public_request(check)
        self.assertNotIn('query', request)
        self.assertEqual(request['query_chars'], 129)
        self.assertTrue(request['query_preview'].endswith('…'))

    def test_public_request_keeps_ocr_image_name_only(self) -> None:
        request = public_request(_check('ocr_synthetic'))
        self.assertEqual(request['image'], 'ocr_sample.png')
        self.assertEqual(request['purpose'], 'text_recognition')


class SummarizeTests(unittest.TestCase):
    def _records(self) -> list[dict]:
        return [
            build_record(_check('search_basic'), _search_result(items=2, chars=120),
                         elapsed_ms=100, requests_sent=1, http_status=200),
            build_record(_check('search_blank'),
                         failed('deepseek', 'search', 'query 不能为空白'),
                         elapsed_ms=200, requests_sent=0, http_status=None),
            build_record(_check('fetch_official'), _fetch_result(chars=100),
                         elapsed_ms=300, requests_sent=1, http_status=200),
            build_record(_check('ocr_synthetic'), _ocr_result(chars=3),
                         elapsed_ms=400, requests_sent=1, http_status=200),
        ]

    def test_counts_rates_and_contract(self) -> None:
        summary = summarize(self._records())
        self.assertEqual(summary['checks'], 4)
        self.assertEqual(summary['attempted'], 4)
        self.assertEqual(summary['ok'], 3)
        self.assertEqual(summary['failed'], 1)
        self.assertEqual(summary['skipped'], 0)
        self.assertAlmostEqual(summary['success_rate'], 0.75)
        self.assertEqual(summary['expected_ok'], 3)
        self.assertEqual(summary['expected_ok_passed'], 3)
        self.assertAlmostEqual(summary['expected_ok_rate'], 1.0)
        self.assertEqual(summary['contract_matched'], 4)
        self.assertAlmostEqual(summary['contract_match_rate'], 1.0)

    def test_latency_chars_and_calls(self) -> None:
        summary = summarize(self._records())
        self.assertEqual(summary['network_calls'], 3)
        self.assertEqual(summary['retries'], 0)
        self.assertEqual(summary['chars'], 223)
        self.assertEqual(summary['latency_ms']['samples'], 4)
        self.assertAlmostEqual(summary['latency_ms']['mean_ms'], 250.0)
        self.assertEqual(summary['latency_ms']['max_ms'], 400)
        self.assertEqual(summary['latency_ms']['p50_ms'], 300)

    def test_cost_and_capability_breakdown(self) -> None:
        summary = summarize(self._records())
        cost = summary['cost']
        self.assertAlmostEqual(cost['search_yuan'], SEARCH_PRICE_YUAN)
        self.assertAlmostEqual(cost['fetch_yuan'], 0.005)
        self.assertAlmostEqual(cost['ocr_yuan'], OCR_PRICE_YUAN_PER_PAGE)
        self.assertAlmostEqual(cost['total_yuan'], 0.0115)
        self.assertEqual(cost['billed_requests'], 2)
        self.assertEqual(cost['billed_pages'], 1)
        self.assertEqual(cost['formula'], BILLING_NOTE)
        self.assertEqual(summary['by_capability']['search']['checks'], 2)
        self.assertEqual(summary['by_capability']['search']['ok'], 1)
        self.assertEqual(summary['by_capability']['search']['failed'], 1)
        self.assertEqual(summary['by_capability']['fetch']['chars'], 100)

    def test_empty_records_are_safe(self) -> None:
        summary = summarize([])
        self.assertEqual(summary['checks'], 0)
        self.assertEqual(summary['success_rate'], 0.0)
        self.assertEqual(summary['latency_ms']['samples'], 0)
        self.assertEqual(summary['cost']['total_yuan'], 0.0)


class ReportTests(unittest.TestCase):
    def _render(self, *, dry_run: bool = False) -> str:
        records = [
            build_record(_check('search_basic'), _search_result(items=2, chars=120),
                         elapsed_ms=120, requests_sent=1, http_status=200),
            build_record(_check('fetch_404'), _fetch_result(status='failed'),
                         elapsed_ms=80, requests_sent=1, http_status=404),
        ]
        summary = summarize(records)
        summary.update({'generated_at': '2026-12-04T00:00:00+08:00',
                        'dry_run': dry_run, 'planned_checks': len(AUDIT_CHECKS),
                        'executed_checks': len(records), 'max_network_calls': MAX_NETWORK_CALLS})
        return render_report(records, summary)

    def test_tables_and_checks_present(self) -> None:
        report = self._render()
        self.assertIn('# V4.06 DeepSeek 能力审计报告', report)
        self.assertIn('## 1. 逐项结果', report)
        self.assertIn('`search_basic`', report)
        self.assertIn('`fetch_404`', report)
        self.assertIn('## 2. 按能力汇总', report)
        self.assertIn('## 4. 计费估算', report)

    def test_billing_and_scope_disclaimers_present(self) -> None:
        report = self._render()
        self.assertIn('5 元 / 1000 次', report)
        self.assertIn('1.5 元 / 1000 页', report)
        self.assertIn('不代表线上稳定性', report)
        self.assertIn('fake-IP', report)
        self.assertIn('不重试', report)

    def test_dry_run_banner_and_zero_network(self) -> None:
        report = self._render(dry_run=True)
        self.assertIn('dry-run', report)
        self.assertIn('固定假数据', report)
        self.assertIn('0 次真实网络', report)

    def test_pipe_in_error_is_escaped_and_secret_redacted(self) -> None:
        records = [build_record(
            _check('fetch_404'),
            failed('deepseek', 'fetch', 'HTTP 404 失败 | Bearer sk-secret123456789'),
            elapsed_ms=10, requests_sent=1, http_status=404)]
        summary = summarize(records)
        summary.update({'dry_run': False, 'planned_checks': len(AUDIT_CHECKS),
                        'executed_checks': 1, 'max_network_calls': MAX_NETWORK_CALLS})
        report = render_report(records, summary)
        self.assertIn('\\|', report)
        self.assertNotIn('sk-secret', report)

    def test_failed_section_lists_boundary_items(self) -> None:
        report = self._render()
        self.assertIn('## 3. 失败与边界', report)
        self.assertIn('HTTP 404 未能获取可用的网页内容', report)


class ChecklistTests(unittest.TestCase):
    def test_ids_unique_and_capabilities_known(self) -> None:
        ids = [check.id for check in AUDIT_CHECKS]
        self.assertEqual(len(ids), len(set(ids)))
        for check in AUDIT_CHECKS:
            self.assertIn(check.capability, ('search', 'fetch', 'ocr'))
            self.assertIn(check.expectation, ('ok', 'failed'))
            self.assertIn(check.kind, ('search', 'fetch', 'ocr', 'auth'))

    def test_network_budget_is_respected(self) -> None:
        self.assertEqual(estimated_network_calls(), 12)
        self.assertLessEqual(estimated_network_calls(), MAX_NETWORK_CALLS)

    def test_local_rejections_are_marked_local_only(self) -> None:
        local = {check.id for check in AUDIT_CHECKS if check.local_only}
        self.assertEqual(local, {'search_blank', 'search_too_long'})

    def test_required_audit_items_present(self) -> None:
        ids = {check.id for check in AUDIT_CHECKS}
        for required in ('search_basic', 'search_count_1', 'search_count_50',
                         'search_need_content', 'search_site_operator',
                         'search_blank', 'search_too_long', 'fetch_official',
                         'fetch_taptap_moment', 'fetch_third_party', 'fetch_404',
                         'fetch_image', 'ocr_synthetic', 'auth_invalid_key'):
            self.assertIn(required, ids)


@unittest.skipUnless(_PIL_AVAILABLE, '需要 Pillow 生成 OCR 样例图')
class PipelineTests(unittest.TestCase):
    def test_build_ocr_sample_creates_png(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'sample.png'
            info = build_ocr_sample(path)
            self.assertTrue(path.is_file())
            self.assertEqual(info['width'], 960)
            self.assertEqual(info['height'], 360)
            self.assertGreater(info['bytes'], 1000)
            self.assertTrue(path.read_bytes().startswith(b'\x89PNG'))

    def test_dry_run_pipeline_writes_offline_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            records, summary = run_audit(out=Path(tmp), dry_run=True, progress=False)
            self.assertEqual(len(records), len(AUDIT_CHECKS))
            self.assertTrue(summary['dry_run'])
            self.assertEqual(summary['network_calls'], 0)
            self.assertEqual(summary['requests_sent'], 12)
            self.assertEqual(summary['retries'], 0)
            self.assertEqual(summary['contract_matched'], len(AUDIT_CHECKS))
            self.assertAlmostEqual(summary['expected_ok_rate'], 1.0)
            self.assertGreater(summary['cost']['total_yuan'], 0.0)

            for name in ('results.json', 'summary.json', 'report.md', 'ocr_sample.png'):
                self.assertTrue((Path(tmp) / name).is_file(), name)
            payload = json.loads((Path(tmp) / 'results.json').read_text(encoding='utf-8'))
            self.assertEqual(payload['executed_checks'], len(AUDIT_CHECKS))
            self.assertEqual(len(payload['checks']), len(AUDIT_CHECKS))
            self.assertEqual(payload['schema'], summary['schema'])
            report = (Path(tmp) / 'report.md').read_text(encoding='utf-8')
            self.assertIn('固定假数据', report)
            self.assertNotIn('Bearer', report)

    def test_limit_only_runs_prefix_and_skips_ocr_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            records, summary = run_audit(out=Path(tmp), dry_run=True, limit=2,
                                         progress=False)
            self.assertEqual(len(records), 2)
            self.assertEqual([record['id'] for record in records],
                             ['search_basic', 'search_count_1'])
            self.assertEqual(summary['executed_checks'], 2)
            self.assertEqual(summary['planned_checks'], len(AUDIT_CHECKS))
            self.assertTrue(summary['limited'])
            self.assertEqual(summary['network_calls'], 0)
            self.assertFalse((Path(tmp) / 'ocr_sample.png').exists())


if __name__ == '__main__':
    unittest.main()
