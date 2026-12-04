"""V3 资产桥测试：只读、去重、坏数据、since/limit、状态文件。

全部离线：临时 SQLite 库，不访问网络，不触碰真实 ``data/v3``。
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

import migration.v3_bridge as bridge
from context.delivery_review import is_safe_event_id


def make_v3_db(path: Path) -> sqlite3.Connection:
    """最小 V3 表结构：只建本桥会读的列，防止测试偷偷依赖别的字段。"""
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE topic (
            topic_id TEXT, title TEXT, first_seen_at TEXT, last_seen_at TEXT,
            event_id TEXT);
        CREATE TABLE evidence (
            evidence_id TEXT, platform TEXT, kind TEXT, title TEXT, url TEXT,
            published_at TEXT, first_seen_at TEXT);
        CREATE TABLE topic_member (topic_id TEXT, evidence_id TEXT, active INTEGER);
    """)
    return conn


def add_topic(conn: sqlite3.Connection, *, topic_id: str, topic_title: str = '',
              url: str = 'https://www.taptap.cn/moment/1', evidence_id: str = '',
              evidence_title: str = '', platform: str = 'taptap',
              kind: str = 'content', published_at: str = '',
              last_seen: str = '2026-10-27T02:00:00+00:00',
              first_seen: str = '2026-10-20T02:00:00+00:00',
              active: int = 1, event_id: str | None = None) -> None:
    eid = evidence_id or f'evidence_{topic_id}'
    conn.execute('INSERT INTO topic VALUES (?,?,?,?,?)',
                 (topic_id, topic_title, first_seen, last_seen, event_id))
    conn.execute('INSERT INTO evidence VALUES (?,?,?,?,?,?,?)',
                 (eid, platform, kind, evidence_title, url, published_at, first_seen))
    conn.execute('INSERT INTO topic_member VALUES (?,?,?)', (topic_id, eid, active))
    conn.commit()


class BridgeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / 'agent.sqlite3'
        self.conn = make_v3_db(self.db)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()


class CandidateScanTests(BridgeTestCase):
    def test_maps_topic_evidence_to_candidate(self) -> None:
        add_topic(self.conn, topic_id='topic_ak70', topic_title='《明日方舟》制作组通讯#70期',
                  url='https://ak.hypergryph.com/news/0799', evidence_id='evidence_0799',
                  evidence_title='制作组通讯#70期', platform='gamemedia', kind='news',
                  published_at='2026-10-17T00:00:00+00:00')
        scan = bridge.scan_candidates(self.db, limit=5)
        self.assertEqual(len(scan.candidates), 1)
        candidate = scan.candidates[0]
        self.assertEqual(candidate.event_id, 'v3_topic_ak70')
        self.assertTrue(is_safe_event_id(candidate.event_id))
        self.assertEqual(candidate.title, '《明日方舟》制作组通讯#70期')
        self.assertEqual(candidate.url, 'https://ak.hypergryph.com/news/0799')
        self.assertEqual(candidate.published_at, '2026-10-17T00:00:00+00:00')
        self.assertEqual(candidate.source, 'gamemedia')
        self.assertEqual(candidate.topic_id, 'topic_ak70')
        self.assertEqual(candidate.evidence_id, 'evidence_0799')
        self.assertEqual(candidate.evidence_kind, 'news')
        self.assertEqual(scan.skipped_total, 0)
        self.assertEqual(scan.scanned, 1)

    def test_carries_v3_event_id_and_falls_back_to_evidence_title(self) -> None:
        add_topic(self.conn, topic_id='topic_evt', topic_title='',
                  evidence_title='证据标题兜底', event_id='event_b380f809fddf4ade9bd2f387c45b915c')
        candidate = bridge.list_candidates(self.db, limit=5)[0]
        self.assertEqual(candidate.title, '证据标题兜底')
        self.assertEqual(candidate.v3_event_id,
                         'event_b380f809fddf4ade9bd2f387c45b915c')

    def test_limit_caps_candidates(self) -> None:
        for index in range(5):
            add_topic(self.conn, topic_id=f'topic_{index}',
                      topic_title=f'标题 {index}',
                      url=f'https://example.com/p/{index}')
        self.assertEqual(len(bridge.list_candidates(self.db, limit=2)), 2)
        self.assertEqual(len(bridge.list_candidates(self.db, limit=10)), 5)

    def test_limit_zero_returns_empty(self) -> None:
        add_topic(self.conn, topic_id='topic_one', topic_title='标题',
                  url='https://example.com/a')
        scan = bridge.scan_candidates(self.db, limit=0)
        self.assertEqual(scan.candidates, [])
        self.assertEqual(scan.scanned, 0)

    def test_negative_limit_raises(self) -> None:
        with self.assertRaises(ValueError):
            bridge.scan_candidates(self.db, limit=-1)

    def test_dedupes_normalized_urls_across_topics(self) -> None:
        add_topic(self.conn, topic_id='topic_a', topic_title='A',
                  url='https://Example.com/story/?from=list#comments')
        add_topic(self.conn, topic_id='topic_b', topic_title='B',
                  url='https://example.com/story?from=list')
        scan = bridge.scan_candidates(self.db, limit=10)
        self.assertEqual(len(scan.candidates), 1)
        self.assertEqual(scan.candidates[0].topic_id, 'topic_a')
        self.assertEqual(scan.skipped_total, 1)
        self.assertEqual(scan.skip_counts().get(bridge.SKIP_DUPLICATE_URL), 1)
        self.assertIn('v3_topic_a', scan.skipped[0].detail)

    def test_skips_bad_rows_with_reasons(self) -> None:
        add_topic(self.conn, topic_id='topic_good', topic_title='好数据',
                  url='https://example.com/good')
        add_topic(self.conn, topic_id='topic_no_title', topic_title='',
                  evidence_title='', url='https://example.com/no-title')
        add_topic(self.conn, topic_id='topic_no_url', topic_title='没 URL',
                  url='')
        add_topic(self.conn, topic_id='topic_ftp', topic_title='坏协议',
                  url='ftp://example.com/file')
        add_topic(self.conn, topic_id='topic_中文', topic_title='不安全 id',
                  url='https://example.com/cjk')
        add_topic(self.conn, topic_id='topic_inactive', topic_title='已失效成员',
                  url='https://example.com/inactive', active=0)
        scan = bridge.scan_candidates(self.db, limit=10)
        self.assertEqual([item.event_id for item in scan.candidates],
                         ['v3_topic_good'])
        reasons = scan.skip_counts()
        self.assertEqual(reasons.get(bridge.SKIP_MISSING_TITLE), 1)
        self.assertEqual(reasons.get(bridge.SKIP_MISSING_URL), 1)
        self.assertEqual(reasons.get(bridge.SKIP_INVALID_URL), 1)
        self.assertEqual(reasons.get(bridge.SKIP_UNSAFE_EVENT_ID), 1)
        # active=0 的成员不算当前证据，因此这个话题不会进入候选也不计入坏数据。
        self.assertEqual(scan.skipped_total, 4)
        self.assertEqual(len(scan.skipped), 4)

    def test_skips_comma_url_as_unsupported(self) -> None:
        add_topic(self.conn, topic_id='topic_comma', topic_title='逗号 URL',
                  url='https://example.com/a,b')
        scan = bridge.scan_candidates(self.db, limit=5)
        self.assertEqual(scan.candidates, [])
        self.assertEqual(scan.skip_counts().get(bridge.SKIP_UNSUPPORTED_URL), 1)
        self.assertIn('--urls', scan.skipped[0].detail)

    def test_title_whitespace_is_normalized(self) -> None:
        add_topic(self.conn, topic_id='topic_ws', topic_title='  明日方舟\n版本   更新  ',
                  url='https://example.com/ws')
        candidate = bridge.list_candidates(self.db, limit=5)[0]
        self.assertEqual(candidate.title, '明日方舟 版本 更新')

    def test_since_excludes_older_topics(self) -> None:
        add_topic(self.conn, topic_id='topic_old', topic_title='旧线索',
                  url='https://example.com/old',
                  last_seen='2026-10-01T00:00:00+00:00')
        add_topic(self.conn, topic_id='topic_new', topic_title='新线索',
                  url='https://example.com/new',
                  last_seen='2026-10-27T00:00:00+00:00')
        scan = bridge.scan_candidates(self.db, limit=10, since='2026-10-15')
        self.assertEqual([item.event_id for item in scan.candidates],
                         ['v3_topic_new'])
        self.assertEqual(scan.outside_since, 1)

    def test_since_accepts_date_only_and_rejects_garbage(self) -> None:
        self.assertEqual(bridge.coerce_since('2026-10-15'),
                         datetime(2026, 10, 15, tzinfo=timezone.utc))
        with self.assertRaises(ValueError):
            bridge.scan_candidates(self.db, limit=5, since='昨天')

    def test_missing_database_raises(self) -> None:
        with self.assertRaises(bridge.BridgeError):
            bridge.scan_candidates(self.tmp / 'missing.sqlite3', limit=5)

    def test_non_sqlite_file_raises(self) -> None:
        broken = self.tmp / 'broken.sqlite3'
        broken.write_bytes(b'not a sqlite database')
        with self.assertRaises(bridge.BridgeError):
            bridge.scan_candidates(broken, limit=5)

    def test_empty_database_returns_nothing(self) -> None:
        scan = bridge.scan_candidates(self.db, limit=5)
        self.assertEqual(scan.candidates, [])
        self.assertEqual(scan.scanned, 0)

    def test_readonly_connection_refuses_writes(self) -> None:
        add_topic(self.conn, topic_id='topic_ro', topic_title='只读',
                  url='https://example.com/ro')
        conn = bridge.open_readonly(self.db)
        try:
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute('DELETE FROM topic')
        finally:
            conn.close()

    def test_scan_does_not_modify_database_bytes(self) -> None:
        add_topic(self.conn, topic_id='topic_bytes', topic_title='字节不变',
                  url='https://example.com/bytes')
        before = self.db.read_bytes()
        bridge.scan_candidates(self.db, limit=5)
        bridge.list_candidates(self.db, limit=5)
        self.assertEqual(self.db.read_bytes(), before)


class NormalizeTests(unittest.TestCase):
    def test_normalizes_scheme_host_port_slash_and_fragment(self) -> None:
        self.assertEqual(
            bridge.normalize_url('HTTPS://Example.COM:443/a/b/?Q=1#frag'),
            'https://example.com/a/b?Q=1')
        self.assertEqual(bridge.normalize_url('http://example.com:80/x/'),
                         'http://example.com/x')
        self.assertEqual(bridge.normalize_url('https://example.com'),
                         'https://example.com/')

    def test_rejects_non_http(self) -> None:
        for value in ('ftp://example.com/a', 'javascript:alert(1)', '/relative'):
            with self.subTest(value=value), self.assertRaises(ValueError):
                bridge.normalize_url(value)

    def test_parse_iso_handles_z_naive_and_garbage(self) -> None:
        self.assertEqual(bridge.parse_iso('2026-10-17T00:00:00Z'),
                         datetime(2026, 10, 17, tzinfo=timezone.utc))
        self.assertEqual(bridge.parse_iso('2026-10-17T08:00:00'),
                         datetime(2026, 10, 17, 8, tzinfo=timezone.utc))
        self.assertIsNone(bridge.parse_iso('not-a-time'))
        self.assertIsNone(bridge.parse_iso(None))


class StateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.state_path = self.tmp / 'takeover-state.json'
        self.candidate = bridge.Candidate(
            event_id='v3_topic_ak', title='标题', url='https://example.com/a',
            published_at='2026-10-17T00:00:00+00:00', source='taptap',
            topic_id='topic_ak', evidence_id='evidence_ak')

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_missing_state_file_is_empty(self) -> None:
        state = bridge.load_state(self.state_path)
        self.assertEqual(state['schema'], bridge.STATE_SCHEMA)
        self.assertEqual(state['entries'], {})
        self.assertEqual(bridge.load_done(self.state_path), set())

    def test_save_and_load_roundtrip(self) -> None:
        entries: dict = {}
        bridge.record_entry(entries, self.candidate, status='ok', cost_cny=0.0123,
                            result={'facts': '2/2', 'delivery': 'needs_review'})
        bridge.save_state(self.state_path, entries, database='data/v3/agent.sqlite3',
                          out_dir='data/v4/takeover/x')
        loaded = bridge.load_state(self.state_path)
        self.assertEqual(loaded['schema'], bridge.STATE_SCHEMA)
        self.assertEqual(loaded['database'], 'data/v3/agent.sqlite3')
        self.assertEqual(loaded['out_dir'], 'data/v4/takeover/x')
        self.assertTrue(loaded['updated_at'])
        self.assertEqual(bridge.load_done(self.state_path), {'v3_topic_ak'})
        entry = loaded['entries']['v3_topic_ak']
        self.assertEqual(entry['status'], 'ok')
        self.assertEqual(entry['url'], 'https://example.com/a')
        self.assertEqual(entry['v3_topic_id'], 'topic_ak')
        self.assertEqual(entry['result'], {'facts': '2/2', 'delivery': 'needs_review'})
        self.assertEqual(entry['cost_cny'], 0.0123)
        self.assertEqual(entry['attempts'], 1)

    def test_failed_is_not_done_and_attempts_increment(self) -> None:
        entries: dict = {}
        bridge.record_entry(entries, self.candidate, status='failed', error='timeout')
        self.assertEqual(bridge.load_done(self.state_path), set())
        bridge.record_entry(entries, self.candidate, status='ok')
        self.assertEqual(entries['v3_topic_ak']['attempts'], 2)
        bridge.save_state(self.state_path, entries)
        self.assertEqual(bridge.load_done(self.state_path), {'v3_topic_ak'})

    def test_corrupt_state_raises(self) -> None:
        self.state_path.write_text('{not json', encoding='utf-8')
        with self.assertRaises(bridge.StateError):
            bridge.load_state(self.state_path)

    def test_unknown_schema_raises(self) -> None:
        self.state_path.write_text(json.dumps({'schema': 'other', 'entries': {}}),
                                   encoding='utf-8')
        with self.assertRaises(bridge.StateError):
            bridge.load_done(self.state_path)

    def test_entries_must_be_object(self) -> None:
        self.state_path.write_text(json.dumps({'schema': bridge.STATE_SCHEMA,
                                               'entries': []}), encoding='utf-8')
        with self.assertRaises(bridge.StateError):
            bridge.load_state(self.state_path)

    def test_record_entry_rejects_unknown_status(self) -> None:
        with self.assertRaises(ValueError):
            bridge.record_entry({}, self.candidate, status='mystery')


if __name__ == '__main__':
    unittest.main()
