"""V4 human-review API tests: real review module, temporary delivery root."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
# Put the repository root ahead of legacy memory/ paths even when discovery has
# already appended it; otherwise memory/context.py shadows the V4 package.
sys.path.insert(0, str(ROOT))
# Legacy webapp tests put memory/ on sys.path, where context.py can shadow the
# V4 context package during discovery. Restore the package before importing it.
if 'context' in sys.modules and not hasattr(sys.modules['context'], '__path__'):
    del sys.modules['context']

from fastapi.testclient import TestClient

from context.delivery_review import review_package
from webapp.main import app, current_user


def signal_package(event_id: str) -> dict:
    reviewed = review_package({
        'schema': 'v4-delivery-v0.1', 'delivery_kind': 'signal_card',
        'event': {'event_id': event_id, 'title': '合成信号卡',
                  'url': 'https://www.taptap.cn/moment/1', 'published_at': '2026-11-25'},
        'signal_card': {'schema': 'v4-signal-card-v0.1',
                        'status': 'signal_only_not_fact_pack', 'quote': '作者原话',
                        'source_url': 'https://www.taptap.cn/moment/1',
                        'published_at': '2026-11-25', 'observed_at': '2026-11-25T12:00:00Z',
                        'page_version': 'sha256:' + 'a' * 64, 'capture_id': 'capture_a',
                        'unknowns': ['未独立核验']},
        'intelligence': None, 'material': None, 'growth_creative': None,
        'evidence': {'source_url': 'https://www.taptap.cn/moment/1'},
        'checks': {'passed': True, 'checks': {'quote_exact': True}},
        'review': {'risks': ['signal_only_not_fact_pack', 'publication_not_authorized']},
    })
    reviewed['review']['risks'] = ['signal_only_not_fact_pack', 'publication_not_authorized']
    return reviewed


def package(event_id: str, *, passed: bool = True) -> dict:
    value = {
        'schema': 'v4-delivery-v0.1',
        'event': {'event_id': event_id, 'title': '合成交付', 'url': 'https://example.com/a',
                  'source': '合成来源', 'published_at': '2026-11-25T10:00:00+08:00'},
        'intelligence': {'headline': '标题', 'one_line': '一句话', 'summary': '摘要',
                         'why_taptap': '判断', 'facts': [{'text': '事实', 'quote': '引文'}],
                         'unknowns': ['未知']},
        'material': {'title': '素材', 'channel': '社区动态', 'draft': '文案',
                     'usage_boundary': '不得补写'},
        'growth_creative': {'title': '创意', 'hook': '钩子', 'proposed_action': '动作',
                            'copy_draft': '草案', 'status': 'draft'},
        'evidence': {'source_url': 'https://example.com/a', 'article_title': '合成页',
                     'fetched_at': '2026-11-25T10:00:00+08:00'},
        'checks': {'passed': passed, 'checks': {'quote_support': passed}},
        'status': 'draft',
    }
    return review_package(value)


class V4ReviewApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='v4-review-api-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'deliveries'
        self.root.mkdir()
        for event_id, passed in (('event_ok', True), ('event_failed', False)):
            folder = self.root / event_id
            folder.mkdir()
            (folder / 'delivery.json').write_text(
                json.dumps(package(event_id, passed=passed), ensure_ascii=False), encoding='utf-8')
        signal_folder = self.root / 'event_signal'
        signal_folder.mkdir()
        (signal_folder / 'delivery.json').write_text(
            json.dumps(signal_package('event_signal'), ensure_ascii=False), encoding='utf-8')
        (self.root / 'index.json').write_text(json.dumps({
            'schema': 'v4-delivery-index-v0.1',
            'deliveries': [{'event_id': 'event_ok', 'status': 'needs_review',
                            'review_status': 'needs_review', 'checks_passed': True},
                            {'event_id': 'event_signal', 'kind': 'signal_card',
                             'status': 'needs_review', 'review_status': 'needs_review',
                             'checks_passed': True}],
        }, ensure_ascii=False), encoding='utf-8')
        self.env = mock.patch.dict(os.environ, {'V4_DELIVERY_DIR': str(self.root)})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client = TestClient(app)
        self.addCleanup(app.dependency_overrides.clear)

    def use_user(self, role: str):
        app.dependency_overrides[current_user] = lambda: {'actor': '审核员测试', 'role': role}

    def payload(self, event_id: str, status: str, note: str, expected_hash: str | None = None):
        path = self.root / event_id / 'delivery.json'
        value = json.loads(path.read_text(encoding='utf-8'))
        return {'status': status, 'note': note,
                'expected_hash': expected_hash or value['review']['content_hash']}

    def test_requires_authentication(self):
        app.dependency_overrides.pop(current_user, None)
        response = self.client.post('/api/v4/deliveries/event_ok/review',
                                    json=self.payload('event_ok', 'approved', '已核对'))
        self.assertEqual(response.status_code, 401)

    def test_viewer_cannot_review(self):
        self.use_user('viewer')
        response = self.client.post('/api/v4/deliveries/event_ok/review',
                                    json=self.payload('event_ok', 'approved', '已核对'))
        self.assertEqual(response.status_code, 403)

    def test_reviewer_can_approve_and_index_is_updated(self):
        self.use_user('reviewer')
        response = self.client.post('/api/v4/deliveries/event_ok/review',
                                    json=self.payload('event_ok', 'approved', '已核对引文与边界'))
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['review']['reviewer'], '审核员测试')
        self.assertEqual(body['delivery']['status'], 'approved')
        index = json.loads((self.root / 'index.json').read_text(encoding='utf-8'))
        self.assertEqual(index['deliveries'][0]['review_status'], 'approved')

    def test_operator_cannot_decide(self):
        self.use_user('operator')
        response = self.client.post('/api/v4/deliveries/event_ok/review',
                                    json=self.payload('event_ok', 'approved', '已核对'))
        self.assertEqual(response.status_code, 403)

    def test_failed_checks_block_approval(self):
        self.use_user('admin')
        response = self.client.post('/api/v4/deliveries/event_failed/review',
                                    json=self.payload('event_failed', 'approved', '已核对'))
        self.assertEqual(response.status_code, 400)
        self.assertIn('failed automatic checks', response.text)

    def test_invalid_event_id_is_rejected(self):
        self.use_user('admin')
        response = self.client.post('/api/v4/deliveries/bad%20id/review',
                                    json={'status': 'needs_review', 'note': '退回',
                                          'expected_hash': '0' * 64})
        self.assertEqual(response.status_code, 400)

    def test_invalid_status_or_empty_note_is_rejected(self):
        self.use_user('reviewer')
        invalid_status = self.client.post('/api/v4/deliveries/event_ok/review',
                                          json=self.payload('event_ok', 'published', '说明'))
        self.assertEqual(invalid_status.status_code, 400)
        empty_note = self.client.post('/api/v4/deliveries/event_ok/review',
                                      json=self.payload('event_ok', 'needs_review', '   '))
        self.assertEqual(empty_note.status_code, 400)
        stale = self.client.post('/api/v4/deliveries/event_ok/review',
                                 json=self.payload('event_ok', 'approved', '旧指纹',
                                                   expected_hash='0' * 64))
        self.assertEqual(stale.status_code, 409)
        too_long = self.client.post('/api/v4/deliveries/event_ok/review',
                                    json=self.payload('event_ok', 'needs_review', '长' * 2001))
        self.assertEqual(too_long.status_code, 400)

    def test_signal_card_get_and_review_preserve_non_fact_boundary(self):
        self.use_user('reviewer')
        response = self.client.get('/api/v4/deliveries/event_signal')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['delivery_kind'], 'signal_card')
        self.assertIsNone(response.json()['intelligence'])
        reviewed = self.client.post('/api/v4/deliveries/event_signal/review',
                                    json=self.payload('event_signal', 'approved', '仅核对原文摘录'))
        self.assertEqual(reviewed.status_code, 200)
        value = reviewed.json()['delivery']
        self.assertEqual(value['status'], 'approved')
        self.assertEqual(value['signal_card']['status'], 'signal_only_not_fact_pack')
        self.assertIn('publication_not_authorized', value['review']['risks'])
        self.assertIsNone(value['material'])
        self.assertIsNone(value['growth_creative'])

    def test_get_and_review_reject_parent_and_windows_alias_ids(self):
        self.use_user('admin')
        parent = self.client.get('/api/v4/deliveries/%2e%2e')
        trailing_dot = self.client.get('/api/v4/deliveries/event_ok.')
        self.assertEqual(parent.status_code, 400)
        self.assertEqual(trailing_dot.status_code, 400)
        payload = {'status': 'needs_review', 'note': '退回', 'expected_hash': '0' * 64}
        for event_id in ('event_ok.', 'con'):
            response = self.client.post(f'/api/v4/deliveries/{event_id}/review', json=payload)
            self.assertEqual(response.status_code, 400)


if __name__ == '__main__':
    unittest.main()
