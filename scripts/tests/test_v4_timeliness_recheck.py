"""主动补查脚本的端到端离线测试（临时目录，不碰正式交付）。"""
import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from context import engine
from scripts.v4_timeliness_recheck import main

EVENT_ID = 'evt_recheck'
URL = 'https://www.taptap.cn/moment/123'
OLD_QUOTE = '活动将于2026年11月5日正式开启，敬请期待后续公告。'
NEW_QUOTE = '新的说明是活动将于2026年11月5日正式开启，详情见后续公告。'
BODY_V1 = '公告正文。' * 45 + '\n' + OLD_QUOTE
BODY_V2 = '公告正文。' * 45 + '\n活动延期。' + NEW_QUOTE


def version_of(body: str) -> str:
    return 'sha256:' + hashlib.sha256(engine.normalize(body).encode('utf-8')).hexdigest()


def build_pack(root: Path, body: str, quote: str) -> Path:
    folder = root / EVENT_ID
    folder.mkdir(parents=True, exist_ok=True)
    event = {'event_id': EVENT_ID, 'url': URL, 'title': '补查测试事件',
             'source': '测试', 'published_at': '2026-11-20T10:00:00+08:00'}
    (folder / 'evidence.json').write_text(json.dumps({
        'event': event,
        'article': {'title': '补查测试', 'body': body, 'url': URL,
                    'fetched_at': '2026-11-20T10:00:00+0800'},
    }, ensure_ascii=False), encoding='utf-8')
    (folder / 'final.json').write_text(json.dumps({'parsed': {
        'facts': [{'text': '活动时间', 'quote': quote}],
        'unknowns': ['未独立核验'],
    }}, ensure_ascii=False), encoding='utf-8')
    (root / 'summary.json').write_text(json.dumps({'events': [
        {'event_id': EVENT_ID, 'title': '补查测试事件', 'url': URL, 'delivered': True}]},
        ensure_ascii=False), encoding='utf-8')
    return root


def write_observation(root: Path) -> Path:
    path = root / 'observation.json'
    path.write_text(json.dumps({
        'schema': 'v4-short-post-observation-v0.1',
        'event': {'event_id': EVENT_ID, 'url': URL, 'title': '补查测试事件'},
        'article': {'body': BODY_V2, 'url': URL, 'page_version': version_of(BODY_V2),
                    'fetched_at': '2026-11-26T18:00:00+0800'},
        'article_captures': [{'capture_id': 'cap_recheck',
                              'page_version': version_of(BODY_V2)}],
        'runs': {'article_adaptive': {'executed': True, 'error': '', 'failure_stage': ''}},
        'facts': [{'text': '延期后的活动时间', 'quote': NEW_QUOTE,
                   'region': 'article_body'}],
    }, ensure_ascii=False), encoding='utf-8')
    return path


def write_delivery(root: Path) -> Path:
    folder = root / EVENT_ID
    folder.mkdir(parents=True, exist_ok=True)
    package = {'schema': 'v4-delivery-v0.1', 'event': {'event_id': EVENT_ID, 'url': URL},
               'checks': {'passed': True, 'checks': {'trace_evidence_bound': True}},
               'status': 'approved',
               'review': {'status': 'approved', 'reviewer': 'tester',
                          'note': '人工逐字核对', 'reviewed_at': '2026-11-25T10:00:00Z',
                          'risks': [], 'content_hash': 'old'},
               'review_history': []}
    (folder / 'delivery.json').write_text(json.dumps(package, ensure_ascii=False),
                                          encoding='utf-8')
    (root / 'index.json').write_text(json.dumps({'deliveries': [{
        'event_id': EVENT_ID, 'review_status': 'approved'}]}, ensure_ascii=False),
        encoding='utf-8')
    return root


class TimelinessRunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix='v4-timeliness-test-')
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / 'context.sqlite3'
        self.pack_v1 = build_pack(self.root / 'pack_v1', BODY_V1, OLD_QUOTE)
        engine.ingest_pack(self.pack_v1, self.db)
        self.pack_v2 = build_pack(self.root / 'pack_v2', BODY_V2, NEW_QUOTE)
        self.observation = write_observation(self.root)
        self.deliveries = write_delivery(self.root / 'deliveries')

    def run_script(self, *extra):
        out = self.root / ('out-' + str(len(list(self.root.glob('out-*')))))
        with contextlib.redirect_stdout(io.StringIO()):
            main(['--observed', str(self.observation), '--store', str(self.db),
                  '--out', str(out), '--pack-dir', str(self.pack_v2),
                  '--delivery-root', str(self.deliveries), *extra])
        return json.loads((out / f'{EVENT_ID}-recheck.json').read_text(encoding='utf-8'))

    def test_dry_run_writes_report_without_touching_store_or_delivery(self):
        report = self.run_script()
        self.assertTrue(report['dry_run'])
        self.assertEqual(report['status'], 'changed_with_replacement_candidates')
        self.assertEqual(report['decision']['action'], 'ingest_and_refresh')
        self.assertEqual(report['applied'], {'skipped': 'dry_run'})
        self.assertEqual(len(engine.event_detail(EVENT_ID, self.db)['versions']), 1)
        package = json.loads((self.deliveries / EVENT_ID / 'delivery.json')
                             .read_text(encoding='utf-8'))
        self.assertEqual(package['review']['status'], 'approved')

    def test_confirm_ingests_new_version_and_invalidates_old_approval(self):
        report = self.run_script('--confirm')
        self.assertFalse(report['dry_run'])
        self.assertTrue(report['applied']['ingested'])
        self.assertEqual(report['applied']['deliveries_invalidated'], [EVENT_ID])
        detail = engine.event_detail(EVENT_ID, self.db)
        self.assertEqual(len(detail['versions']), 2)
        self.assertEqual([f['status'] for f in detail['facts']], ['stale', 'active'])
        package = json.loads((self.deliveries / EVENT_ID / 'delivery.json')
                             .read_text(encoding='utf-8'))
        self.assertEqual(package['review']['status'], 'needs_review')
        self.assertTrue(package['review_history'])
        self.assertIn('主动补查', package['review_history'][-1]['note'])

        again = self.run_script('--confirm')
        self.assertEqual(again['status'], 'no_change')
        self.assertEqual(again['decision']['action'], 'none')
        self.assertEqual(again['applied'], {'ingested': False, 'deliveries_invalidated': [],
                                            'deliveries_refreshed': [],
                                            'deliveries_skipped': [], 'errors': []})
        after = json.loads((self.deliveries / EVENT_ID / 'delivery.json')
                           .read_text(encoding='utf-8'))
        self.assertEqual(len(after['review_history']), len(package['review_history']))

    def test_refresh_content_binds_new_version_and_clears_missing_quote(self):
        path = self.deliveries / EVENT_ID / 'delivery.json'
        package = json.loads(path.read_text(encoding='utf-8'))
        package['delivery_kind'] = 'signal_card'
        package['signal_card'] = {'quote': OLD_QUOTE, 'page_version': version_of(BODY_V1),
                                  'capture_id': 'old_capture', 'source_url': URL}
        path.write_text(json.dumps(package, ensure_ascii=False), encoding='utf-8')

        report = self.run_script('--confirm', '--refresh-content')
        self.assertEqual(len(report['applied']['deliveries_refreshed']), 1)
        refreshed = json.loads(path.read_text(encoding='utf-8'))
        card = refreshed['signal_card']
        self.assertEqual(card['page_version'], version_of(BODY_V2))
        self.assertEqual(card['quote'], '')
        self.assertEqual(card['quote_status'], 'missing_after_recheck')
        self.assertEqual(refreshed['recheck']['status'], 'changed_with_replacement_candidates')
        self.assertEqual(refreshed['review']['status'], 'needs_review')
        self.assertIn('主动补查', refreshed['review_history'][-1]['note'])


if __name__ == '__main__':
    unittest.main()
