"""Delivery-layer tests (offline)."""
import json
import os
import tempfile
import unittest
from pathlib import Path

from context import delivery
from context.delivery import load_delivery_index


def final_payload():
    return {
        'parsed': {
            'headline': '合成标题', 'one_line': '一句话结论',
            'facts': [{'text': '10月20日上线', 'quote': '第12赛季计划于10月20日上线'},
                      {'text': '新增12人锦标赛', 'quote': '新模式Solo Showdown是一项12人锦标赛'}],
            'unknowns': ['年份未在正文明确'],
            'intelligence': {'summary': '合成摘要', 'why_taptap': '判断：社区可讨论',
                             'watch_next': ['官方后续']},
            'material': {'title': '素材标题', 'channel': '社区动态', 'draft': '素材正文',
                         'usage_boundary': '不补写未确认信息'},
        },
        'quote_checks': {'facts_supported': 2, 'facts_total': 2},
    }


class DeliveryTests(unittest.TestCase):
    def test_build_delivery_has_three_types_and_checks(self):
        event = {'event_id': 'e1', 'title': '合成事件', 'url': 'https://example.com/e1'}
        evidence = {'article': {'url': event['url'], 'title': '原文', 'fetched_at': '2026-11-23'}}
        package = delivery.build_delivery(event, evidence, final_payload())
        self.assertEqual(package['schema'], delivery.DELIVERY_SCHEMA)
        for section in delivery.DELIVERY_TYPES:
            self.assertTrue(package[section])
        self.assertTrue(package['checks']['passed'])
        self.assertEqual(package['growth_creative']['status'],
                         'draft_needs_operational_confirmation')
        self.assertTrue(package['growth_creative']['preconditions'])
        self.assertTrue(package['growth_creative']['source_facts'])

    def test_browser_acquisition_is_carried_into_delivery_evidence(self):
        event = {'event_id': 'e1', 'title': '合成事件', 'url': 'https://example.com/e1'}
        evidence = {'article': {'url': event['url'], 'title': '原文', 'fetched_at': '2026-11-23'},
                    'acquisition': {'schema': 'v4-business-acquisition-v0.1',
                                    'policy': 'adaptive', 'page_version': 'sha256:' + 'a' * 64,
                                    'captures': [{'capture_id': 'capture_test', 'verified': False}],
                                    'cost': {'units': 2}, 'steps': 3,
                                    'stop_reason': 'objectives_covered'}}
        package = delivery.build_delivery(event, evidence, final_payload())
        self.assertEqual(package['evidence']['acquisition']['policy'], 'adaptive')
        self.assertEqual(package['evidence']['acquisition']['page_version'], 'sha256:' + 'a' * 64)
        self.assertFalse(package['evidence']['acquisition']['captures'][0]['verified'])

    def test_missing_material_fails_check(self):
        payload = final_payload()
        payload['parsed']['material'] = {}
        package = delivery.build_delivery(
            {'event_id': 'e1', 'title': 't'}, {'article': {}}, payload)
        self.assertFalse(package['checks']['checks']['material'])
        self.assertFalse(package['checks']['passed'])

    def test_html_escapes_and_contains_tabs(self):
        package = delivery.build_delivery(
            {'event_id': 'e1', 'title': '<script>alert(1)</script>'},
            {'article': {}}, final_payload())
        page = delivery.render_html(package)
        self.assertIn('&lt;script&gt;', page)
        self.assertNotIn('<script>alert(1)</script>', page)
        for label in ('情报', '素材', '增长创意', '质量检查'):
            self.assertIn(label, page)
        self.assertIn('data-tab="creative"', page)


class DeliveryPackTests(unittest.TestCase):
    def test_build_pack_writes_json_preview_and_index(self):
        from scripts.v4_delivery_pack import build_pack
        with tempfile.TemporaryDirectory(prefix='v4-delivery-') as tmp:
            root = Path(tmp)
            event_id = 'e1'
            folder = root / 'pack' / event_id
            folder.mkdir(parents=True)
            (folder / 'evidence.json').write_text(json.dumps(
                {'event': {'event_id': event_id, 'title': '合成事件',
                           'url': 'https://example.com/e1'},
                 'article': {'body': 'x' * 300, 'url': 'https://example.com/e1'}},
                ensure_ascii=False), encoding='utf-8')
            (folder / 'final.json').write_text(json.dumps(final_payload(), ensure_ascii=False),
                                               encoding='utf-8')
            (root / 'pack' / 'summary.json').write_text(json.dumps(
                {'events': [{'event_id': event_id, 'delivered': True}]},
                ensure_ascii=False), encoding='utf-8')
            result = build_pack(root / 'pack', root / 'out')
            self.assertEqual(len(result['events']), 1)
            self.assertTrue((root / 'out' / event_id / 'delivery.json').is_file())
            self.assertTrue((root / 'out' / event_id / 'preview.html').is_file())
            self.assertTrue((root / 'out' / 'index.html').is_file())
            self.assertIn(event_id, (root / 'out' / 'index.html').read_text(encoding='utf-8'))
            index = load_delivery_index(root / 'out')
            self.assertEqual(index['schema'], 'v4-delivery-index-v0.1')
            self.assertEqual(len(index['deliveries']), 1)
            self.assertEqual(index['deliveries'][0]['event_id'], event_id)
            self.assertTrue(index['deliveries'][0]['checks_passed'])

    def test_newer_accepted_output_wins_over_stale_final(self):
        from scripts.v4_delivery_pack import build_pack
        with tempfile.TemporaryDirectory(prefix='v4-delivery-latest-') as tmp:
            root = Path(tmp); event_id = 'e1'; folder = root / 'pack' / event_id
            folder.mkdir(parents=True)
            (folder / 'evidence.json').write_text(json.dumps(
                {'event': {'event_id': event_id, 'title': '合成事件',
                           'url': 'https://example.com/e1'},
                 'article': {'body': 'x' * 300, 'url': 'https://example.com/e1'}},
                ensure_ascii=False), encoding='utf-8')
            final_path = folder / 'final.json'
            accepted_path = folder / 'accepted.json'
            final_path.write_text(json.dumps(final_payload(), ensure_ascii=False), encoding='utf-8')
            final_path.rename(accepted_path)
            stale = final_payload(); stale['parsed']['facts'] = []
            final_path.write_text(json.dumps(stale, ensure_ascii=False), encoding='utf-8')
            now = accepted_path.stat().st_mtime_ns
            os.utime(final_path, ns=(now - 10_000_000_000, now - 10_000_000_000))
            (root / 'pack' / 'summary.json').write_text(json.dumps(
                {'events': [{'event_id': event_id, 'delivered': True}]}), encoding='utf-8')
            result = build_pack(root / 'pack', root / 'out')
            self.assertTrue(result['events'][0]['checks_passed'])
            package = json.loads((root / 'out' / event_id / 'delivery.json').read_text(encoding='utf-8'))
            self.assertEqual(len(package['intelligence']['facts']), 2)

    def test_failed_source_invalidates_previous_approved_delivery(self):
        from scripts.v4_delivery_pack import build_pack
        with tempfile.TemporaryDirectory(prefix='v4-delivery-invalidate-') as tmp:
            root = Path(tmp); event_id = 'e1'; folder = root / 'pack' / event_id
            folder.mkdir(parents=True)
            (folder / 'evidence.json').write_text(json.dumps(
                {'event': {'event_id': event_id, 'title': '合成事件',
                           'url': 'https://example.com/e1'},
                 'article': {'body': 'x' * 300, 'url': 'https://example.com/e1'}},
                ensure_ascii=False), encoding='utf-8')
            (folder / 'final.json').write_text(json.dumps(final_payload(), ensure_ascii=False),
                                               encoding='utf-8')
            summary_path = root / 'pack' / 'summary.json'
            summary_path.write_text(json.dumps(
                {'events': [{'event_id': event_id, 'delivered': True}]}), encoding='utf-8')
            build_pack(root / 'pack', root / 'out')
            package_path = root / 'out' / event_id / 'delivery.json'
            package = json.loads(package_path.read_text(encoding='utf-8'))
            package['status'] = 'approved'; package['review']['status'] = 'approved'
            package['review_history'] = [{'previous_status': 'needs_review',
                                          'status': 'approved', 'reviewer': 'reviewer',
                                          'note': '已核查'}]
            package_path.write_text(json.dumps(package, ensure_ascii=False), encoding='utf-8')
            summary_path.write_text(json.dumps(
                {'events': [{'event_id': event_id, 'delivered': False,
                             'error': 'synthetic rerun failure'}]}), encoding='utf-8')
            result = build_pack(root / 'pack', root / 'out')
            self.assertEqual(result['events'][0]['status'], 'skipped')
            self.assertFalse(package_path.exists())
            local_index = load_delivery_index(root / 'out')
            self.assertEqual(local_index['deliveries'], [])
            receipt = local_index['invalidations'][0]
            self.assertEqual(receipt['previous_status'], 'approved')
            self.assertEqual(receipt['reason'], 'synthetic rerun failure')
            self.assertEqual(receipt['review_history'][0]['reviewer'], 'reviewer')
            first_invalidated_at = receipt['invalidated_at']
            build_pack(root / 'pack', root / 'out')
            retried = load_delivery_index(root / 'out')['invalidations']
            self.assertEqual(len(retried), 1)
            self.assertEqual(retried[0]['invalidated_at'], first_invalidated_at)

    def test_later_malformed_event_does_not_lose_invalidation_or_index(self):
        from scripts.v4_delivery_pack import build_pack
        with tempfile.TemporaryDirectory(prefix='v4-delivery-partial-failure-') as tmp:
            root = Path(tmp); event_id = 'e1'; folder = root / 'pack' / event_id
            folder.mkdir(parents=True)
            (folder / 'evidence.json').write_text(json.dumps(
                {'event': {'event_id': event_id, 'title': '合成事件',
                           'url': 'https://example.com/e1'},
                 'article': {'body': 'x' * 300, 'url': 'https://example.com/e1'}},
                ensure_ascii=False), encoding='utf-8')
            (folder / 'final.json').write_text(json.dumps(final_payload(), ensure_ascii=False),
                                               encoding='utf-8')
            summary_path = root / 'pack' / 'summary.json'
            summary_path.write_text(json.dumps(
                {'events': [{'event_id': event_id, 'delivered': True}]}), encoding='utf-8')
            build_pack(root / 'pack', root / 'out')
            package_path = root / 'out' / event_id / 'delivery.json'
            malformed = json.loads(package_path.read_text(encoding='utf-8'))
            malformed['review'] = 'not-an-object'
            malformed['review_history'] = 'not-a-list'
            package_path.write_text(json.dumps(malformed, ensure_ascii=False), encoding='utf-8')
            bad_folder = root / 'pack' / 'e2'; bad_folder.mkdir()
            (bad_folder / 'evidence.json').write_text('{not-json', encoding='utf-8')
            summary_path.write_text(json.dumps({'events': [
                {'event_id': event_id, 'delivered': False, 'error': 'rerun failed'},
                {'event_id': 'e2', 'delivered': True},
            ]}), encoding='utf-8')
            result = build_pack(root / 'pack', root / 'out')
            self.assertEqual([item['status'] for item in result['events']],
                             ['skipped', 'skipped'])
            local_index = load_delivery_index(root / 'out')
            self.assertEqual(local_index['deliveries'], [])
            self.assertEqual({item['event_id'] for item in local_index['invalidations']},
                             {'e1', 'e2'})
            e1_receipt = next(item for item in local_index['invalidations']
                              if item['event_id'] == event_id)
            self.assertEqual(e1_receipt['review_history'], [])
            self.assertIsNone(e1_receipt['previous_review_status'])
            self.assertFalse((root / 'out' / event_id / 'delivery.json').exists())

    def test_legacy_hash_migration_preserves_matching_approval(self):
        from context.delivery_review import _content_hash, _legacy_content_hash
        from scripts.v4_delivery_pack import build_pack
        with tempfile.TemporaryDirectory(prefix='v4-delivery-hash-migrate-') as tmp:
            root = Path(tmp); event_id = 'e1'; folder = root / 'pack' / event_id
            folder.mkdir(parents=True)
            (folder / 'evidence.json').write_text(json.dumps(
                {'event': {'event_id': event_id, 'title': '合成事件',
                           'url': 'https://example.com/e1'},
                 'article': {'body': 'x' * 300, 'url': 'https://example.com/e1'}},
                ensure_ascii=False), encoding='utf-8')
            (folder / 'final.json').write_text(json.dumps(final_payload(), ensure_ascii=False),
                                               encoding='utf-8')
            (root / 'pack' / 'summary.json').write_text(json.dumps(
                {'events': [{'event_id': event_id, 'delivered': True}]}), encoding='utf-8')
            build_pack(root / 'pack', root / 'out')
            package_path = root / 'out' / event_id / 'delivery.json'
            package = json.loads(package_path.read_text(encoding='utf-8'))
            package['status'] = 'approved'; package['review']['status'] = 'approved'
            package['review']['content_hash'] = _legacy_content_hash(package)
            package_path.write_text(json.dumps(package, ensure_ascii=False), encoding='utf-8')
            build_pack(root / 'pack', root / 'out')
            migrated = json.loads(package_path.read_text(encoding='utf-8'))
            self.assertEqual(migrated['status'], 'approved')
            self.assertEqual(migrated['review']['content_hash'], _content_hash(migrated))

    def test_cli_returns_nonzero_when_checks_fail(self):
        from scripts.v4_delivery_pack import main
        with tempfile.TemporaryDirectory(prefix='v4-delivery-') as tmp:
            root = Path(tmp); folder = root / 'pack' / 'e1'; folder.mkdir(parents=True)
            (folder / 'evidence.json').write_text(json.dumps({
                'event': {'event_id': 'e1', 'title': '合成事件', 'url': 'https://example.com/e1'},
                'article': {'body': 'x' * 300, 'url': 'https://example.com/e1'}},
                ensure_ascii=False), encoding='utf-8')
            payload = final_payload(); payload['parsed']['material'] = {}
            (folder / 'final.json').write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
            (root / 'pack' / 'summary.json').write_text(json.dumps(
                {'events': [{'event_id': 'e1', 'delivered': True}]},
                ensure_ascii=False), encoding='utf-8')
            self.assertEqual(main(['--pack', str(root / 'pack'), '--out', str(root / 'out')]), 1)

    def test_public_export_does_not_leak_invalidation_receipts(self):
        from unittest.mock import patch
        from scripts import export_v4_deliveries_public as exporter
        with tempfile.TemporaryDirectory(prefix='v4-public-export-') as tmp:
            root = Path(tmp); source = root / 'source'; target = root / 'target'
            source.mkdir()
            (source / 'index.json').write_text(json.dumps({
                'schema': 'v4-delivery-index-v0.1', 'deliveries': [],
                'invalidations': [{'event_id': 'e1', 'previous_status': 'approved',
                                   'review_history': [{'reviewer': 'private'}]}],
            }), encoding='utf-8')
            with patch.object(exporter, 'SOURCE', source), patch.object(exporter, 'TARGET', target):
                self.assertEqual(exporter._export(), 0)
            public_index = json.loads((target / 'index.json').read_text(encoding='utf-8'))
            self.assertNotIn('invalidations', public_index)

    def test_public_export_skips_local_signal_cards(self):
        from unittest.mock import patch
        from scripts import export_v4_deliveries_public as exporter
        with tempfile.TemporaryDirectory(prefix='v4-public-signal-') as tmp:
            root = Path(tmp); source = root / 'source'; target = root / 'target'
            folder = source / 'signal_e1'; folder.mkdir(parents=True)
            (folder / 'delivery.json').write_text(json.dumps({
                'signal_card': {'quote': '原话'},
            }, ensure_ascii=False), encoding='utf-8')
            (source / 'index.json').write_text(json.dumps({
                'schema': 'v4-delivery-index-v0.1',
                'deliveries': [{'event_id': 'signal_e1'}],
            }, ensure_ascii=False), encoding='utf-8')
            with patch.object(exporter, 'SOURCE', source), patch.object(exporter, 'TARGET', target):
                self.assertEqual(exporter._export(), 0)
            public_index = json.loads((target / 'index.json').read_text(encoding='utf-8'))
            self.assertEqual(public_index['deliveries'], [])
            self.assertFalse((target / 'signal_e1').exists())

    def test_missing_index_returns_empty_manifest(self):
        index = load_delivery_index('/path/does/not/exist')
        self.assertEqual(index['deliveries'], [])
        self.assertIn('no delivery index', index['note'])


if __name__ == '__main__':
    unittest.main()
