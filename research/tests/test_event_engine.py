"""research.event_engine 测试：实体、消歧、同事件三档、冲突候选与确定性。

所有用例只使用构造数据或临时文件，不联网、不调用模型。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from research.event_engine import (
    CONFLICT_NOTE,
    DEFAULT_THRESHOLDS,
    Entity,
    EventEngineError,
    Thresholds,
    analyze_observations,
    extract_entities,
    normalize_game_key,
    normalize_game_name,
    parse_observations,
    parse_published_at,
    read_observations_file,
    render_report,
    title_similarity,
    write_outputs,
)

TZ = timezone(timedelta(hours=8))
BASE_TIME = datetime(2026, 10, 17, 10, 0, 0, tzinfo=TZ)


def at(hours: float = 0.0) -> str:
    return (BASE_TIME + timedelta(hours=hours)).isoformat(timespec='seconds')


def obs(observation_id: str = 'a', **overrides) -> dict:
    record = {
        'observation_id': observation_id,
        'url': f'https://example.com/{observation_id}',
        'title': '《明日方舟》制作组通讯#70期',
        'body': '《明日方舟》制作组通讯#70期将于2026年10月24日19:30进行直播。',
        'published_at': at(),
        'platform': 'media',
    }
    record.update(overrides)
    return record


def relation_of(result, left: str, right: str):
    for relation in result.relations:
        if relation.left_id == left and relation.right_id == right:
            return relation
    raise AssertionError(f'未找到关系 {left}->{right}')


class EntityExtractionTests(unittest.TestCase):
    def test_quoted_unknown_game_has_span_and_is_not_guessed(self) -> None:
        text = '《磕磕绊绊圆舞曲》将于12月3日登陆PC、NS2与PS5'
        entities = extract_entities(text, field='title')
        games = [item for item in entities if item.kind == 'game']
        self.assertEqual(len(games), 1)
        game = games[0]
        self.assertEqual(game.canonical, '磕磕绊绊圆舞曲')
        self.assertFalse(game.known)
        self.assertEqual(text[game.start:game.end], game.text)
        platforms = {item.canonical for item in entities if item.kind == 'platform'}
        self.assertEqual(platforms, {'PC', 'Switch 2', 'PS5'})

    def test_known_aliases_normalize_to_canonical_game(self) -> None:
        entities = extract_entities('Arknights 与 少前2 联动', field='body')
        games = {item.canonical for item in entities if item.kind == 'game'}
        self.assertEqual(games, {'明日方舟', '少女前线2'})

    def test_fullwidth_space_quoted_and_alias_keys_match(self) -> None:
        self.assertEqual(normalize_game_key('《明日方舟 ： 终末地》'),
                         normalize_game_key('明日方舟:终末地'))
        self.assertEqual(normalize_game_name('arknights'), '明日方舟')
        self.assertEqual(normalize_game_name('少前2'), '少女前线2')
        self.assertEqual(normalize_game_name('未知游戏'), '未知游戏')

    def test_different_games_have_different_keys_and_do_not_merge(self) -> None:
        main_key = normalize_game_key('明日方舟')
        endfield_key = normalize_game_key('明日方舟：终末地')
        self.assertNotEqual(main_key, endfield_key)
        result = analyze_observations([
            obs('a', title='《明日方舟》制作组通讯#70期'),
            obs('b', title='《明日方舟：终末地》制作组通讯#70期'),
        ])
        self.assertEqual(relation_of(result, 'a', 'b').relation, 'unrelated')
        self.assertEqual(len(result.groups), 2)

    def test_platform_aliases_and_ascii_boundaries(self) -> None:
        entities = extract_entities(
            'PC、PS5、Nintendo Switch、Switch 2、Steam、iOS、Android、macOS、Xbox、PCX',
            field='body')
        canonical = [item.canonical for item in entities if item.kind == 'platform']
        self.assertEqual(canonical, ['PC', 'PS5', 'Switch', 'Switch 2', 'Steam', 'iOS',
                                     '安卓', 'macOS', 'Xbox'])

    def test_version_forms_are_normalized(self) -> None:
        entities = extract_entities(
            '版本号：2.8.01；3.3版本上线；V4.0 更新；第12赛季', field='body')
        versions = [item.canonical for item in entities if item.kind == 'version']
        self.assertEqual(versions, ['2.8.1', '3.3', '4.0'])

    def test_date_forms_and_invalid_calendar_dates(self) -> None:
        entities = extract_entities(
            '2026年10月24日、2026-10-25、10月26日、2026年13月40日', field='body')
        dates = [(item.canonical, item.precision)
                 for item in entities if item.kind == 'date']
        self.assertEqual(dates, [('2026-10-24', 'day'), ('2026-10-25', 'day'),
                                 ('10-26', 'month_day')])

    def test_unknown_text_returns_no_entities(self) -> None:
        self.assertEqual(extract_entities('今天天气不错，适合散步。'), ())

    def test_entity_as_dict_is_json_serializable(self) -> None:
        entity = extract_entities('《明日方舟》）', field='title')[0]
        self.assertIsInstance(entity, Entity)
        payload = json.dumps(entity.as_dict(), ensure_ascii=False)
        self.assertIn('明日方舟', payload)


class SameEventTests(unittest.TestCase):
    def test_alias_spellings_same_event(self) -> None:
        result = analyze_observations([
            obs('a', title='《明日方舟》制作组通讯#70期'),
            obs('b', title='明日方舟 制作组通讯#70期', url='https://b.example.com/1'),
        ])
        relation = relation_of(result, 'a', 'b')
        self.assertEqual(relation.relation, 'same_event')
        self.assertIn('共同游戏实体', '；'.join(relation.reasons))
        self.assertEqual(len(result.groups), 1)
        self.assertEqual(result.groups[0].observation_ids, ('a', 'b'))

    def test_no_game_identical_titles_same_event(self) -> None:
        result = analyze_observations([
            obs('a', title='某游戏发布会定档', body='发布会定档消息。'),
            obs('b', title='某游戏发布会定档', body='发布会定档消息。',
                url='https://b.example.com/2'),
        ])
        self.assertEqual(relation_of(result, 'a', 'b').relation, 'same_event')

    def test_same_game_different_topic_is_related(self) -> None:
        result = analyze_observations([
            obs('a', title='《明日方舟》制作组通讯#70期'),
            obs('b', title='《明日方舟》2026感谢庆典前瞻直播',
                url='https://b.example.com/3'),
        ])
        relation = relation_of(result, 'a', 'b')
        self.assertEqual(relation.relation, 'related')
        self.assertTrue(relation.reasons[0].startswith('未达 same_event'))

    def test_same_game_but_title_numbers_conflict_downgrades(self) -> None:
        result = analyze_observations([
            obs('a', title='《THE FINALS》第12赛季加入实时点名解说与12人单排锦标赛',
                body='第12赛季计划于10月20日上线。'),
            obs('b', title='《THE FINALS》第13赛季加入实时点名解说与12人单排锦标赛',
                body='第13赛季计划于10月21日上线。', url='https://b.example.com/4'),
        ])
        relation = relation_of(result, 'a', 'b')
        self.assertEqual(relation.relation, 'related')
        self.assertIn('标题第 1 个原子不一致', '；'.join(relation.reasons))

    def test_different_games_never_merge_even_with_similar_title(self) -> None:
        result = analyze_observations([
            obs('a', title='《明日方舟》制作组通讯#70期'),
            obs('b', title='《明日方舟：终末地》制作组通讯#70期',
                url='https://b.example.com/5'),
        ])
        relation = relation_of(result, 'a', 'b')
        self.assertEqual(relation.relation, 'unrelated')
        self.assertIn('不同游戏不合并', '；'.join(relation.reasons))

    def test_time_beyond_related_window_is_unrelated(self) -> None:
        result = analyze_observations([
            obs('a', published_at=at(0)),
            obs('b', published_at=at(400), url='https://b.example.com/6'),
        ])
        relation = relation_of(result, 'a', 'b')
        self.assertEqual(relation.relation, 'unrelated')
        self.assertIn('超过相关时间窗', '；'.join(relation.reasons))

    def test_same_event_window_boundary_inclusive(self) -> None:
        exact = analyze_observations([
            obs('a', published_at=at(0)),
            obs('b', published_at=at(72), url='https://b.example.com/7'),
        ])
        self.assertEqual(relation_of(exact, 'a', 'b').relation, 'same_event')
        over = analyze_observations([
            obs('a', published_at=at(0)),
            obs('b', published_at=at(72 + 1 / 3600), url='https://b.example.com/8'),
        ])
        self.assertEqual(relation_of(over, 'a', 'b').relation, 'related')

    def test_related_window_boundary_inclusive(self) -> None:
        exact = analyze_observations([
            obs('a', published_at=at(0)),
            obs('b', published_at=at(336), url='https://b.example.com/9'),
        ])
        self.assertEqual(relation_of(exact, 'a', 'b').relation, 'related')
        over = analyze_observations([
            obs('a', published_at=at(0)),
            obs('b', published_at=at(336 + 1 / 3600), url='https://b.example.com/10'),
        ])
        self.assertEqual(relation_of(over, 'a', 'b').relation, 'unrelated')

    def test_missing_published_at_with_strong_match_is_same_event(self) -> None:
        result = analyze_observations([
            obs('a', published_at=''),
            obs('b', published_at='', url='https://b.example.com/11'),
        ])
        relation = relation_of(result, 'a', 'b')
        self.assertEqual(relation.relation, 'same_event')
        self.assertIn('发布时间缺失', '；'.join(relation.reasons))

    def test_missing_time_weak_title_is_related_not_same(self) -> None:
        result = analyze_observations([
            obs('a', published_at='', title='《明日方舟》制作组通讯#70期'),
            obs('b', published_at='', title='《明日方舟》2026感谢庆典前瞻直播',
                url='https://b.example.com/12'),
        ])
        self.assertEqual(relation_of(result, 'a', 'b').relation, 'related')

    def test_custom_threshold_boundary(self) -> None:
        left = '《明日方舟》制作组通讯#70期'
        right = '《明日方舟》2026感谢庆典前瞻直播'
        similarity = title_similarity(left, right)
        at_threshold = analyze_observations(
            [obs('a', title=left), obs('b', title=right, url='https://b.example.com/13')],
            thresholds=Thresholds(same_event_title_similarity=similarity),
        )
        self.assertEqual(relation_of(at_threshold, 'a', 'b').relation, 'same_event')
        above = analyze_observations(
            [obs('a', title=left), obs('b', title=right, url='https://b.example.com/14')],
            thresholds=Thresholds(same_event_title_similarity=similarity + 0.01),
        )
        self.assertEqual(relation_of(above, 'a', 'b').relation, 'related')

    def test_transitive_same_event_forms_one_group(self) -> None:
        result = analyze_observations([
            obs('a'),
            obs('b', title='明日方舟 制作组通讯#70期', url='https://b.example.com/15'),
            obs('c', title='《明日方舟》制作组通讯#70期', body='另一段正文。',
                url='https://c.example.com/16'),
        ])
        self.assertEqual(len(result.groups), 1)
        self.assertEqual(result.groups[0].observation_ids, ('a', 'b', 'c'))
        self.assertEqual(result.as_dict()['coverage']['same_event_pairs'], 3)

    def test_all_pairs_reported_with_reasons(self) -> None:
        result = analyze_observations([
            obs('a'),
            obs('b', title='《蔚蓝档案》新学生爆料', url='https://b.example.com/17'),
            obs('c', title='制作组通讯#70期', body='没有游戏名的正文。',
                url='https://c.example.com/18'),
        ])
        self.assertEqual(len(result.relations), 3)
        for relation in result.relations:
            self.assertTrue(relation.reasons)
            self.assertIn(relation.relation, ('same_event', 'related', 'unrelated'))


class ConflictTests(unittest.TestCase):
    def _conflict_pair(self, body_a: str, body_b: str):
        return analyze_observations([
            obs('a', body=body_a),
            obs('b', body=body_b, url='https://b.example.com/conflict'),
        ])

    def test_date_conflict_reports_both_sides(self) -> None:
        result = self._conflict_pair('本次更新将于2026年10月24日上线。',
                                     '本次更新将于2026年10月25日上线。')
        self.assertEqual(len(result.conflicts), 1)
        conflict = result.conflicts[0]
        self.assertEqual(conflict.kind, 'date')
        self.assertIn('本次更新将于#D#上线', conflict.skeleton)
        values = conflict.positions[0]['values']
        self.assertEqual({item['value'] for item in values},
                         {'2026-10-24', '2026-10-25'})
        sides = {side['observation_id']: side for side in conflict.as_dict()['sides']}
        self.assertTrue(any('2026年10月24日' in text
                            for text in sides['a']['sentences']))
        self.assertTrue(any('2026年10月25日' in text
                            for text in sides['b']['sentences']))
        self.assertEqual(conflict.note, CONFLICT_NOTE)

    def test_number_conflict(self) -> None:
        result = self._conflict_pair('本次更新新增角色3名。', '本次更新新增角色5名。')
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(result.conflicts[0].kind, 'number')

    def test_version_conflict(self) -> None:
        result = self._conflict_pair('本次更新版本号：2.8.01。',
                                     '本次更新版本号：2.9.01。')
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(result.conflicts[0].kind, 'version')

    def test_mixed_conflict_and_no_uncertain_duplicate(self) -> None:
        result = self._conflict_pair(
            '本次更新将于2026年10月24日上线，新增角色3名，版本号：2.8.01。',
            '本次更新将于2026年10月25日上线，新增角色5名，版本号：2.9.01。')
        self.assertEqual(len(result.conflicts), 1)
        self.assertEqual(result.conflicts[0].kind, 'mixed')
        self.assertEqual(len(result.uncertain), 0)

    def test_no_conflict_when_values_equal(self) -> None:
        result = self._conflict_pair('本次更新将于2026年10月24日上线。',
                                     '本次更新将于2026-10-24上线。')
        self.assertEqual(len(result.conflicts), 0)
        self.assertEqual(len(result.uncertain), 0)

    def test_date_precision_difference_is_uncertain_not_conflict(self) -> None:
        result = self._conflict_pair('奖励将于10月17日发放。',
                                     '奖励将于2026年10月17日发放。')
        self.assertEqual(len(result.conflicts), 0)
        self.assertEqual(len(result.uncertain), 1)
        self.assertIn('日期精度不同', result.uncertain[0].reason)

    def test_version_prefix_difference_is_uncertain(self) -> None:
        result = self._conflict_pair('本次更新版本号：2.8。', '本次更新版本号：2.8.1。')
        self.assertEqual(len(result.conflicts), 0)
        self.assertEqual(len(result.uncertain), 1)
        self.assertIn('版本号位数不同', result.uncertain[0].reason)

    def test_number_partial_overlap_is_uncertain(self) -> None:
        result = self._conflict_pair('本次活动售价为100元。本次活动售价为200元。',
                                     '本次活动售价为100元。')
        self.assertEqual(len(result.conflicts), 0)
        self.assertEqual(len(result.uncertain), 1)
        self.assertIn('数字集合不完全相同但相交', result.uncertain[0].reason)

    def test_conflicts_only_inside_same_event_group(self) -> None:
        result = analyze_observations([
            obs('a', title='《明日方舟》夏日活动', body='活动奖励100个。'),
            obs('b', title='《明日方舟》冬季版本维护公告', body='活动奖励200个。',
                url='https://b.example.com/related'),
        ])
        self.assertEqual(relation_of(result, 'a', 'b').relation, 'related')
        self.assertEqual(len(result.conflicts), 0)

    def test_related_group_does_not_compare_values(self) -> None:
        result = analyze_observations([
            obs('a', title='《蔚蓝档案》新学生爆料', body='角色数量为3名。'),
            obs('b', title='《蔚蓝档案》周年庆典', body='角色数量为5名。',
                url='https://b.example.com/20'),
        ])
        self.assertEqual(relation_of(result, 'a', 'b').relation, 'related')
        self.assertEqual(len(result.conflicts), 0)


class InputErrorTests(unittest.TestCase):
    def test_empty_input_raises(self) -> None:
        for value in ([], (), None, ''):
            with self.assertRaises(EventEngineError):
                analyze_observations(value)

    def test_non_mapping_record_raises(self) -> None:
        with self.assertRaises(EventEngineError):
            analyze_observations(['not-a-record'])
        with self.assertRaises(EventEngineError):
            analyze_observations([['a', 'b']])

    def test_missing_url_body_and_bad_types_raise(self) -> None:
        with self.assertRaises(EventEngineError):
            analyze_observations([{'title': '标题', 'body': '正文'}])
        with self.assertRaises(EventEngineError):
            analyze_observations([{'url': 'https://example.com/a', 'title': '标题'}])
        with self.assertRaises(EventEngineError):
            analyze_observations([{'url': 'https://example.com/a', 'title': 123,
                                   'body': '正文'}])
        with self.assertRaises(EventEngineError):
            analyze_observations([{'url': 'https://example.com/a', 'title': '标题',
                                   'body': '   '}])

    def test_invalid_url_and_timestamp_raise(self) -> None:
        with self.assertRaises(EventEngineError):
            analyze_observations([obs('a', url='ftp://example.com/a')])
        with self.assertRaises(EventEngineError):
            analyze_observations([obs('a', url='https://exa mple.com/a')])
        with self.assertRaises(EventEngineError):
            analyze_observations([obs('a', published_at='not-a-time')])
        with self.assertRaises(EventEngineError):
            parse_published_at(123)
        self.assertEqual(parse_published_at('2026-10-20'),
                         '2026-10-20T00:00:00+08:00')

    def test_duplicate_observation_id_raises(self) -> None:
        with self.assertRaises(EventEngineError):
            analyze_observations([obs('same'), obs('same', url='https://b.example.com/21')])

    def test_bad_json_file_reports_position(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'bad.json'
            path.write_text('{"observations": [}', encoding='utf-8')
            with self.assertRaises(EventEngineError) as context:
                read_observations_file(path)
            message = str(context.exception)
            self.assertIn('JSON 解析失败', message)
            self.assertIn('line', message)

    def test_file_loader_accepts_pack_and_observation_list(self) -> None:
        pack = {
            'event': {'event_id': 'pack_1', 'url': 'https://example.com/pack',
                      'title': '《明日方舟》制作组通讯#70期',
                      'published_at': '2026-10-17 10:00:00'},
            'article': {'title': '《明日方舟》制作组通讯#70期',
                        'body': '制作组通讯正文。'},
        }
        with tempfile.TemporaryDirectory() as folder:
            pack_path = Path(folder) / 'evidence.json'
            pack_path.write_text(json.dumps(pack, ensure_ascii=False), encoding='utf-8')
            observations = read_observations_file(pack_path)
            self.assertEqual(len(observations), 1)
            self.assertEqual(observations[0].observation_id, 'pack_1')
            self.assertEqual(observations[0].host, 'example.com')
            self.assertEqual(observations[0].published_at, '2026-10-17T10:00:00+08:00')
            list_path = Path(folder) / 'list.json'
            list_path.write_text(json.dumps([obs('list_1')], ensure_ascii=False),
                                 encoding='utf-8')
            self.assertEqual(len(parse_observations(json.loads(
                list_path.read_text(encoding='utf-8')))), 1)

    def test_threshold_validation(self) -> None:
        with self.assertRaises(EventEngineError):
            Thresholds(same_event_window_hours=10, related_window_hours=5)
        with self.assertRaises(EventEngineError):
            Thresholds(same_event_title_similarity=1.5)
        with self.assertRaises(EventEngineError):
            analyze_observations([obs()], thresholds={'same_event_window_hours': 72})


class DeterminismAndOutputTests(unittest.TestCase):
    def _sample(self):
        return analyze_observations([
            obs('a', body='本次更新将于2026年10月24日上线，新增角色3名。'),
            obs('b', body='本次更新将于2026年10月25日上线，新增角色5名。',
                url='https://b.example.com/det'),
            obs('c', title='《蔚蓝档案》新学生爆料', body='另一条完全不同的消息。',
                url='https://c.example.com/det'),
        ])

    def test_same_input_same_output(self) -> None:
        first = json.dumps(self._sample().as_dict(), ensure_ascii=False, sort_keys=True)
        second = json.dumps(self._sample().as_dict(), ensure_ascii=False, sort_keys=True)
        self.assertEqual(first, second)

    def test_as_dict_has_no_timestamp_and_is_json_serializable(self) -> None:
        payload = self._sample().as_dict()
        text = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn('generated_at', text)
        self.assertNotIn('timestamp', payload)
        self.assertEqual(payload['schema'], 'research-event-engine-v0.1')
        self.assertEqual(payload['coverage']['observation_count'], 3)

    def test_write_outputs_creates_engine_report_and_run(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            result = self._sample()
            run = {'schema': 'test', 'inputs': [], 'command': 'test'}
            engine_path, report_path = write_outputs(result, folder, run=run)
            self.assertTrue(engine_path.exists())
            self.assertTrue(report_path.exists())
            self.assertTrue((Path(folder) / 'run.json').exists())
            payload = json.loads(engine_path.read_text(encoding='utf-8'))
            self.assertEqual(payload['schema'], 'research-event-engine-v0.1')
            report = report_path.read_text(encoding='utf-8')
            self.assertIn('待人工核对', report)
            self.assertIn('事件与时间引擎报告', report)

    def test_render_report_without_run_works(self) -> None:
        report = render_report(self._sample())
        self.assertIn('## 5. 两两关系', report)
        self.assertIn('## 6. 冲突候选', report)

    def test_thresholds_as_dict_is_complete(self) -> None:
        payload = DEFAULT_THRESHOLDS.as_dict()
        self.assertEqual(len(payload), 9)
        self.assertGreaterEqual(payload['related_window_hours'],
                                payload['same_event_window_hours'])


if __name__ == '__main__':
    unittest.main()
