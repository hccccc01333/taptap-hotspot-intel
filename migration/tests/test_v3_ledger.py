"""V3 继承台账测试：继承/视频排除/重复/pending/坏 URL/空库/坏 state/计数/JSON。

全部离线：临时 SQLite 库 + 临时 state 文件，不联网、不碰真实 ``data/v3``。
"""
from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import migration.v3_ledger as ledger_mod
from migration.v3_ledger import (
    STATUS_EXCLUDED_DUPLICATE,
    STATUS_EXCLUDED_UNSUPPORTED,
    STATUS_INHERITED,
    STATUS_PENDING,
    STATUSES,
    LedgerError,
    build_ledger,
    event_id_for,
    pool_ids,
    read_pool_file,
    video_reason,
)

STATE_SCHEMA = 'v4.31-v3-takeover-state-v0.1'


def make_v3_db(path: Path) -> sqlite3.Connection:
    """最小 V3 表结构：只建台账会读的列。"""
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE topic (
            topic_id TEXT, title TEXT, first_seen_at TEXT, last_seen_at TEXT,
            event_id TEXT);
        CREATE TABLE evidence (
            evidence_id TEXT, platform TEXT, kind TEXT, title TEXT, url TEXT,
            published_at TEXT, first_seen_at TEXT, body TEXT);
        CREATE TABLE topic_member (topic_id TEXT, evidence_id TEXT, active INTEGER);
    """)
    return conn


def add_topic(conn: sqlite3.Connection, *, topic_id: str, topic_title: str = '',
              url: str = 'https://www.taptap.cn/moment/1', evidence_id: str = '',
              evidence_title: str = '', platform: str = 'taptap',
              kind: str = 'content', published_at: str = '', body: str = '',
              first_seen: str = '2026-10-20T02:00:00+00:00',
              last_seen: str = '2026-10-27T02:00:00+00:00',
              active: int = 1) -> None:
    eid = evidence_id or f'evidence_{topic_id}'
    conn.execute('INSERT INTO topic VALUES (?,?,?,?,?)',
                 (topic_id, topic_title, first_seen, last_seen, None))
    conn.execute('INSERT INTO evidence VALUES (?,?,?,?,?,?,?,?)',
                 (eid, platform, kind, evidence_title, url, published_at,
                  first_seen, body))
    conn.execute('INSERT INTO topic_member VALUES (?,?,?)', (topic_id, eid, active))
    conn.commit()


def state_entry(*, topic_id: str, status: str = 'ok', url: str = '',
                at: str = '2026-12-04T20:00:00+08:00') -> dict:
    return {
        'event_id': event_id_for(topic_id),
        'title': '',
        'url': url,
        'source': '',
        'v3_topic_id': topic_id,
        'v3_evidence_id': f'evidence_{topic_id}',
        'status': status,
        'at': at,
        'attempts': 1,
        'result': {'facts': '2/2', 'delivery': 'needs_review'},
        'error': '',
    }


def write_state(path: Path, entries: dict, *, schema: str = STATE_SCHEMA) -> Path:
    path.write_text(json.dumps({'schema': schema, 'updated_at': '',
                                'database': '', 'out_dir': '',
                                'entries': entries}, ensure_ascii=False),
                    encoding='utf-8')
    return path


class LedgerTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / 'agent.sqlite3'
        self.conn = make_v3_db(self.db)

    def tearDown(self) -> None:
        self.conn.close()
        self._tmp.cleanup()


class StatusTests(LedgerTestCase):
    def test_inherited_when_state_ok(self) -> None:
        add_topic(self.conn, topic_id='topic_a', topic_title='影之刃零',
                  url='https://www.gamersky.com/news/1.shtml', platform='gamemedia',
                  kind='news')
        state = write_state(self.tmp / 'state.json', {
            'v3_topic_a': state_entry(topic_id='topic_a', status='ok',
                                      url='https://www.gamersky.com/news/1.shtml')})
        ledger = build_ledger(self.db, [state], pool=['topic_a'])
        row = ledger.rows[0]
        self.assertEqual(row.status, STATUS_INHERITED)
        self.assertEqual(row.evidence['reason'], 'state_ok')
        self.assertEqual(row.evidence['state_facts'], '2/2')
        self.assertEqual(row.evidence['state_path'], str(state))
        self.assertEqual(row.event_id, 'v3_topic_a')

    def test_failed_state_is_pending_not_inherited(self) -> None:
        add_topic(self.conn, topic_id='topic_a', topic_title='标题',
                  url='https://example.com/a')
        state = write_state(self.tmp / 'state.json', {
            'v3_topic_a': state_entry(topic_id='topic_a', status='timeout',
                                      url='https://example.com/a')})
        ledger = build_ledger(self.db, [state], pool=['topic_a'])
        row = ledger.rows[0]
        self.assertEqual(row.status, STATUS_PENDING)
        self.assertEqual(row.evidence['reason'], 'state_timeout')

    def test_bilibili_video_is_unsupported(self) -> None:
        add_topic(self.conn, topic_id='topic_v', topic_title='【明日方舟】攻略',
                  url='https://www.bilibili.com/video/BV1abcDEF', platform='bilibili',
                  kind='content')
        ledger = build_ledger(self.db, [], pool=['topic_v'])
        row = ledger.rows[0]
        self.assertEqual(row.status, STATUS_EXCLUDED_UNSUPPORTED)
        self.assertEqual(row.evidence['reason'], 'video_url')
        self.assertIn('bilibili.com/video', row.evidence['detail'])
        self.assertIn('BV1abcDEF', row.evidence['detail'])  # 原大小写保留

    def test_tieba_video_kind_is_unsupported(self) -> None:
        add_topic(self.conn, topic_id='topic_t', topic_title='贴吧视频帖',
                  url='https://tieba.baidu.com/p/123456', platform='tieba',
                  kind='video')
        ledger = build_ledger(self.db, [], pool=['topic_t'])
        self.assertEqual(ledger.rows[0].status, STATUS_EXCLUDED_UNSUPPORTED)
        self.assertEqual(ledger.rows[0].evidence['reason'], 'video_url')

    def test_plain_candidate_is_pending(self) -> None:
        add_topic(self.conn, topic_id='topic_p', topic_title='GTA6 预购',
                  url='https://www.gamersky.com/news/2.shtml', platform='gamemedia',
                  kind='news')
        ledger = build_ledger(self.db, [], pool=['topic_p'])
        row = ledger.rows[0]
        self.assertEqual(row.status, STATUS_PENDING)
        self.assertEqual(row.evidence['reason'], 'no_takeover_state')
        self.assertEqual([item.topic_id for item in ledger.pending()], ['topic_p'])

    def test_duplicate_of_inherited_url_is_excluded(self) -> None:
        add_topic(self.conn, topic_id='topic_a', topic_title='原文',
                  url='https://example.com/story/?from=list',
                  platform='gamemedia', kind='news')
        add_topic(self.conn, topic_id='topic_b', topic_title='转载',
                  url='https://EXAMPLE.com/story?from=list#comments',
                  platform='gamemedia', kind='news')
        state = write_state(self.tmp / 'state.json', {
            'v3_topic_a': state_entry(topic_id='topic_a', status='ok',
                                      url='https://example.com/story/?from=list')})
        ledger = build_ledger(self.db, [state], pool=['topic_a', 'topic_b'])
        statuses = {row.topic_id: row.status for row in ledger.rows}
        self.assertEqual(statuses['topic_a'], STATUS_INHERITED)
        self.assertEqual(statuses['topic_b'], STATUS_EXCLUDED_DUPLICATE)
        duplicate = ledger.by_status(STATUS_EXCLUDED_DUPLICATE)[0]
        self.assertIn('topic_a', duplicate.evidence['detail'])

    def test_duplicate_inside_pool_is_excluded(self) -> None:
        add_topic(self.conn, topic_id='topic_a', topic_title='A',
                  url='https://example.com/story', platform='gamemedia')
        add_topic(self.conn, topic_id='topic_b', topic_title='B',
                  url='https://example.com/story/', platform='gamemedia')
        ledger = build_ledger(self.db, [], pool=['topic_a', 'topic_b'])
        statuses = {row.topic_id: row.status for row in ledger.rows}
        self.assertEqual(statuses['topic_a'], STATUS_PENDING)
        self.assertEqual(statuses['topic_b'], STATUS_EXCLUDED_DUPLICATE)
        self.assertEqual(ledger.rows[1].evidence['reason'], 'duplicate_in_pool')

    def test_video_wins_over_duplicate(self) -> None:
        add_topic(self.conn, topic_id='topic_a', topic_title='原文',
                  url='https://example.com/watch', platform='gamemedia', kind='news')
        # 这条视频的 URL 与已继承的 topic_a 相同：视频判定先于重复判定。
        add_topic(self.conn, topic_id='topic_v', topic_title='视频',
                  url='https://example.com/watch', platform='bilibili', kind='video')
        state = write_state(self.tmp / 'state.json', {
            'v3_topic_a': state_entry(topic_id='topic_a', status='ok',
                                      url='https://example.com/watch')})
        ledger = build_ledger(self.db, [state], pool=['topic_a', 'topic_v'])
        statuses = {row.topic_id: row.status for row in ledger.rows}
        self.assertEqual(statuses['topic_a'], STATUS_INHERITED)
        self.assertEqual(statuses['topic_v'], STATUS_EXCLUDED_UNSUPPORTED)

    def test_missing_url_and_invalid_url_are_pending(self) -> None:
        add_topic(self.conn, topic_id='topic_nourl', topic_title='没有 URL',
                  url='', platform='gamemedia')
        add_topic(self.conn, topic_id='topic_bad', topic_title='坏 URL',
                  url='not a url', platform='gamemedia')
        add_topic(self.conn, topic_id='topic_js', topic_title='脚本 URL',
                  url='javascript:alert(1)', platform='gamemedia')
        ledger = build_ledger(self.db, [], pool=['topic_nourl', 'topic_bad', 'topic_js'])
        reasons = {row.topic_id: row.evidence['reason'] for row in ledger.rows}
        self.assertEqual(reasons['topic_nourl'], 'missing_url')
        self.assertEqual(reasons['topic_bad'], 'invalid_url')
        self.assertEqual(reasons['topic_js'], 'invalid_url')
        self.assertEqual({row.status for row in ledger.rows}, {STATUS_PENDING})


class RobustnessTests(LedgerTestCase):
    def test_empty_database_yields_empty_ledger(self) -> None:
        ledger = build_ledger(self.db, [])
        self.assertEqual(ledger.rows, [])
        self.assertEqual(ledger.counts()['total'], 0)
        self.assertEqual(ledger.as_dict()['schema'], ledger_mod.LEDGER_SCHEMA)

    def test_missing_database_raises_ledger_error(self) -> None:
        with self.assertRaises(LedgerError):
            build_ledger(self.tmp / 'nope.sqlite3', [])

    def test_bad_state_file_is_recorded_and_others_used(self) -> None:
        add_topic(self.conn, topic_id='topic_a', topic_title='A',
                  url='https://example.com/a', platform='gamemedia')
        add_topic(self.conn, topic_id='topic_b', topic_title='B',
                  url='https://example.com/b', platform='gamemedia')
        broken = self.tmp / 'broken.json'
        broken.write_text('{not json', encoding='utf-8')
        good = write_state(self.tmp / 'good.json', {
            'v3_topic_b': state_entry(topic_id='topic_b', status='ok',
                                      url='https://example.com/b')})
        ledger = build_ledger(self.db, [broken, good], pool=['topic_a', 'topic_b'])
        statuses = {row.topic_id: row.status for row in ledger.rows}
        self.assertEqual(statuses['topic_b'], STATUS_INHERITED)
        self.assertEqual(statuses['topic_a'], STATUS_PENDING)
        kinds = [item['kind'] for item in ledger.errors]
        self.assertIn('bad_state', kinds)
        self.assertTrue(any(item.get('error') for item in ledger.states))

    def test_unknown_state_schema_is_recorded(self) -> None:
        add_topic(self.conn, topic_id='topic_a', topic_title='A',
                  url='https://example.com/a', platform='gamemedia')
        wrong = write_state(self.tmp / 'wrong.json',
                            {'v3_topic_a': state_entry(topic_id='topic_a')},
                            schema='other-schema')
        ledger = build_ledger(self.db, [wrong], pool=['topic_a'])
        self.assertEqual(ledger.rows[0].status, STATUS_PENDING)
        self.assertEqual(ledger.errors[0]['kind'], 'bad_state')
        self.assertIn('schema', ledger.errors[0]['detail'])

    def test_topic_missing_from_db_is_pending_with_error(self) -> None:
        ledger = build_ledger(self.db, [], pool=['topic_ghost'])
        self.assertEqual(ledger.rows[0].status, STATUS_PENDING)
        self.assertEqual(ledger.rows[0].evidence['reason'], 'topic_missing')
        self.assertEqual(ledger.errors[0]['kind'], 'topic_missing')

    def test_duplicate_state_entry_prefers_ok(self) -> None:
        add_topic(self.conn, topic_id='topic_a', topic_title='A',
                  url='https://example.com/a', platform='gamemedia')
        first = write_state(self.tmp / 'first.json', {
            'v3_topic_a': state_entry(topic_id='topic_a', status='failed')})
        second = write_state(self.tmp / 'second.json', {
            'v3_topic_a': state_entry(topic_id='topic_a', status='ok',
                                      url='https://example.com/a')})
        ledger = build_ledger(self.db, [first, second], pool=['topic_a'])
        self.assertEqual(ledger.rows[0].status, STATUS_INHERITED)
        self.assertIn('state_conflict', [item['kind'] for item in ledger.errors])

    def test_inactive_member_is_not_a_topic(self) -> None:
        add_topic(self.conn, topic_id='topic_a', topic_title='A',
                  url='https://example.com/a', platform='gamemedia', active=0)
        ledger = build_ledger(self.db, [], pool=['topic_a'])
        self.assertEqual(ledger.rows[0].status, STATUS_PENDING)
        self.assertEqual(ledger.rows[0].evidence['reason'], 'topic_missing')


class ReadTests(LedgerTestCase):
    def test_representative_evidence_prefers_published(self) -> None:
        add_topic(self.conn, topic_id='topic_a', topic_title='A',
                  url='https://example.com/no-date', evidence_id='evidence_1',
                  platform='gamemedia')
        self.conn.execute(
            'INSERT INTO topic_member VALUES (?,?,?)',
            ('topic_a', 'evidence_2', 1))
        self.conn.execute(
            'INSERT INTO evidence VALUES (?,?,?,?,?,?,?,?)',
            ('evidence_2', 'gamemedia', 'news', '', 'https://example.com/dated',
             '2026-10-20T00:00:00+00:00', '2026-10-20T00:00:00+00:00', '正文'))
        self.conn.commit()
        ledger = build_ledger(self.db, [], pool=['topic_a'])
        self.assertEqual(ledger.rows[0].url, 'https://example.com/dated')
        self.assertEqual(ledger.rows[0].evidence['body_len'], 2)

    def test_game_only_filters_non_game_platforms(self) -> None:
        add_topic(self.conn, topic_id='topic_game', topic_title='游戏',
                  url='https://example.com/g', platform='gamemedia')
        add_topic(self.conn, topic_id='topic_news', topic_title='社会新闻',
                  url='https://example.com/n', platform='chinanews', kind='news')
        game = build_ledger(self.db, [])
        every = build_ledger(self.db, [], game_only=False)
        self.assertEqual([row.topic_id for row in game.rows], ['topic_game'])
        self.assertEqual(len(every.rows), 2)

    def test_pool_accepts_dicts_and_prefixed_ids(self) -> None:
        add_topic(self.conn, topic_id='topic_a', topic_title='A',
                  url='https://example.com/a', platform='gamemedia')
        ledger = build_ledger(self.db, [], pool=[{'event_id': 'v3_topic_a'}])
        self.assertEqual([row.topic_id for row in ledger.rows], ['topic_a'])

    def test_states_accept_inline_payload_and_entries(self) -> None:
        add_topic(self.conn, topic_id='topic_a', topic_title='A',
                  url='https://example.com/a', platform='gamemedia')
        entry = state_entry(topic_id='topic_a', status='ok',
                            url='https://example.com/a')
        payload = {'schema': STATE_SCHEMA, 'entries': {'v3_topic_a': entry}}
        inline = build_ledger(self.db, [payload], pool=['topic_a'])
        flat = build_ledger(self.db, {'v3_topic_a': entry}, pool=['topic_a'])
        self.assertEqual(inline.rows[0].status, STATUS_INHERITED)
        self.assertEqual(flat.rows[0].status, STATUS_INHERITED)
        self.assertEqual(flat.rows[0].evidence['state_path'], '<inline-entries>')


class VideoRuleTests(unittest.TestCase):
    def test_video_reason_detects_common_video_pages(self) -> None:
        cases = {
            'https://www.bilibili.com/video/BV1xx': True,
            'https://m.bilibili.com/video/BV1xx': True,
            'https://b23.tv/abcd': True,
            'https://www.youtube.com/watch?v=x': True,
            'https://youtu.be/x': True,
            'https://www.douyin.com/video/123': True,
            'https://www.bilibili.com/read/cv123': False,
            'https://www.gamersky.com/news/1.shtml': False,
            'https://tieba.baidu.com/p/1': False,
            '': False,
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(bool(video_reason(url)), expected)

    def test_video_reason_uses_kind_for_tieba(self) -> None:
        self.assertTrue(video_reason('https://tieba.baidu.com/p/1', platform='tieba',
                                     kind='video'))
        self.assertFalse(video_reason('https://tieba.baidu.com/p/1', platform='tieba',
                                      kind='content'))

    def test_event_id_and_pool_ids(self) -> None:
        self.assertEqual(event_id_for('topic_x'), 'v3_topic_x')
        self.assertEqual(pool_ids([['topic_a', '标题', 'u'], {'topic_id': 'topic_b'},
                                   'v3_topic_c', 'topic_a', '']),
                         ['topic_a', 'topic_b', 'topic_c'])


class OutputTests(LedgerTestCase):
    def test_counts_cover_all_statuses(self) -> None:
        add_topic(self.conn, topic_id='topic_a', topic_title='A',
                  url='https://example.com/a', platform='gamemedia')
        add_topic(self.conn, topic_id='topic_v', topic_title='V',
                  url='https://www.bilibili.com/video/BV1', platform='bilibili')
        add_topic(self.conn, topic_id='topic_b', topic_title='B',
                  url='https://example.com/b', platform='gamemedia')
        add_topic(self.conn, topic_id='topic_dup', topic_title='Dup',
                  url='https://example.com/b/', platform='gamemedia')
        state = write_state(self.tmp / 'state.json', {
            'v3_topic_a': state_entry(topic_id='topic_a', status='ok',
                                      url='https://example.com/a')})
        ledger = build_ledger(self.db, [state], pool=['topic_a', 'topic_v',
                                                      'topic_b', 'topic_dup'])
        counts = ledger.counts()
        for status in STATUSES:
            self.assertIn(status, counts)
        self.assertEqual(counts[STATUS_INHERITED], 1)
        self.assertEqual(counts[STATUS_EXCLUDED_UNSUPPORTED], 1)
        self.assertEqual(counts[STATUS_EXCLUDED_DUPLICATE], 1)
        self.assertEqual(counts[STATUS_PENDING], 1)
        self.assertEqual(counts['total'], 4)
        self.assertEqual(sum(counts[status] for status in STATUSES), counts['total'])

    def test_as_dict_is_json_serializable(self) -> None:
        add_topic(self.conn, topic_id='topic_a', topic_title='标题',
                  url='https://example.com/a', platform='gamemedia')
        ledger = build_ledger(self.db, [], pool=['topic_a'])
        payload = ledger.as_dict()
        text = json.dumps(payload, ensure_ascii=False)
        self.assertIn('v4.36-v3-ledger', text)
        row = payload['rows'][0]
        self.assertEqual(set(row), {'topic_id', 'title', 'url', 'status',
                                    'event_id', 'platform', 'kind', 'evidence'})
        self.assertEqual(payload['counts']['total'], 1)
        self.assertEqual(json.loads(ledger.as_json())['rows'][0]['status'],
                         STATUS_PENDING)

    def test_read_pool_file_roundtrip(self) -> None:
        pool = self.tmp / 'pool.json'
        pool.write_text(json.dumps([['topic_a', '标题', 'https://x']],
                                   ensure_ascii=False), encoding='utf-8')
        self.assertEqual(read_pool_file(pool), ['topic_a'])
        with self.assertRaises(LedgerError):
            read_pool_file(self.tmp / 'missing-pool.json')


if __name__ == '__main__':
    unittest.main()
