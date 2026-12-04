"""research.cross_platform 测试：观察契约、时间线排序/去重、阶段启发式。

全部离线：不访问网络、不调用模型、不读写仓库数据目录。
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from research.cross_platform import (
    LIMITATIONS,
    MAX_TITLE_CHARS,
    PEAK_MIN_COUNT,
    PLATFORMS,
    SCHEMA,
    SIGNAL_TYPES,
    STAGES,
    CrossPlatformError,
    StageGroup,
    TimelineObservation,
    assign_stages,
    build_timeline,
    check_observations,
    content_digest,
    infer_signal_type,
    normalize_platform,
    normalize_signal_type,
    platform_of_url,
    render_markdown,
    url_key,
    validate_digest,
    validate_published_at,
    validate_url,
    write_outputs,
)

OBSERVED = '2026-12-04T11:40:00+08:00'


def make(url: str, *, platform: str = 'media', title: str = '标题',
         published: str | None = None, observed: str = OBSERVED,
         signal_type: str = 'news', note: str = '', digest: str | None = None,
         ) -> TimelineObservation:
    return TimelineObservation(platform=platform, url=url, title=title,
                               observed_at=observed, published_at=published,
                               signal_type=signal_type,
                               digest=digest if digest is not None else content_digest(url),
                               note=note)


class ContractTests(unittest.TestCase):
    def test_valid_observation_normalises_fields(self) -> None:
        item = make('https://www.bilibili.com/video/BV1xx411c7mD', platform='B站',
                    title='  明日方舟   制作组通讯70期 ', published='2026-10-17',
                    signal_type='creator_content')
        self.assertEqual(item.platform, 'bilibili')
        self.assertEqual(item.platform_label, 'B站')
        self.assertEqual(item.signal_type, 'creator_content')
        self.assertEqual(item.signal_label, '创作者内容')
        self.assertEqual(item.title, '明日方舟 制作组通讯70期')
        self.assertEqual(item.published_at, '2026-10-17')
        self.assertEqual(item.published_at_precision, 'date')
        self.assertEqual(item.effective_basis, 'published_at')
        self.assertEqual(item.effective_at, '2026-10-17T00:00:00+08:00')

    def test_observed_at_canonicalised_to_seconds(self) -> None:
        item = make('https://example.com/a', observed='2026-12-04T11:40+08:00')
        self.assertEqual(item.observed_at, '2026-12-04T11:40:00+08:00')

    def test_observed_at_requires_timezone(self) -> None:
        with self.assertRaises(CrossPlatformError):
            make('https://example.com/a', observed='2026-12-04T11:40:00')
        with self.assertRaises(CrossPlatformError):
            make('https://example.com/a', observed='2026-12-04')

    def test_url_must_be_https(self) -> None:
        for url in ('http://example.com/a', 'ftp://example.com/a', 'example.com/a'):
            with self.assertRaises(CrossPlatformError):
                validate_url(url)
        self.assertEqual(validate_url('https://example.com/a'), 'https://example.com/a')

    def test_url_canonicalises_fragment_and_tracking(self) -> None:
        self.assertEqual(validate_url('https://example.com/a#top'),
                         'https://example.com/a')
        self.assertEqual(validate_url('https://example.com/a?from=1&utm_source=x'),
                         'https://example.com/a')
        self.assertEqual(
            validate_url('https://bbs.nga.cn/read.php?tid=47736807&rand=88'),
            'https://bbs.nga.cn/read.php?tid=47736807')
        self.assertEqual(validate_url('https://example.com/a?b=2&a=1'),
                         'https://example.com/a?a=1&b=2')

    def test_url_key_keeps_identity_params(self) -> None:
        first = url_key('https://bbs.nga.cn/read.php?tid=1&rand=1')
        same = url_key('https://www.bbs.nga.cn/read.php?tid=1#top')
        other = url_key('https://bbs.nga.cn/read.php?tid=2')
        self.assertEqual(first, same)
        self.assertNotEqual(first, other)

    def test_url_rejects_credentials_and_whitespace(self) -> None:
        with self.assertRaises(CrossPlatformError):
            validate_url('https://user:pw@example.com/a')
        with self.assertRaises(CrossPlatformError):
            validate_url('https://example.com/a b')

    def test_platform_enum_and_aliases(self) -> None:
        self.assertEqual(normalize_platform('B站'), 'bilibili')
        self.assertEqual(normalize_platform('b站'), 'bilibili')
        self.assertEqual(normalize_platform('TapTap'), 'taptap')
        self.assertEqual(normalize_platform('小红书'), 'xiaohongshu')
        self.assertEqual(normalize_platform('抖音'), 'douyin')
        self.assertEqual(normalize_platform('媒体'), 'media')
        for value in ('weibo', '', '   '):
            with self.assertRaises(CrossPlatformError):
                normalize_platform(value)
        with self.assertRaises(CrossPlatformError):
            make('https://example.com/a', platform='weibo')

    def test_signal_type_enum(self) -> None:
        for value in SIGNAL_TYPES:
            self.assertEqual(normalize_signal_type(value.upper()), value)
        self.assertEqual(normalize_signal_type(' News '), 'news')
        for value in ('rumor', '', '   '):
            with self.assertRaises(CrossPlatformError):
                normalize_signal_type(value)
        with self.assertRaises(CrossPlatformError):
            make('https://example.com/a', signal_type='rumor')

    def test_published_at_null_and_blank_are_equivalent(self) -> None:
        for value in (None, '', '   '):
            item = make('https://example.com/a', published=value)
            self.assertIsNone(item.published_at)
            self.assertEqual(item.effective_basis, 'observed_at')
            self.assertEqual(item.published_at_precision, 'none')
            self.assertEqual(item.effective_at, item.observed_at)

    def test_published_at_format_validation(self) -> None:
        for value in ('2026/10/17', '昨天', '2026-13-01', '2026-10-17T99:00:00+08:00'):
            with self.assertRaises(CrossPlatformError):
                validate_published_at(value)
        self.assertEqual(validate_published_at('2026-10-17T17:00:00+08:00'),
                         '2026-10-17T17:00:00+08:00')
        with self.assertRaises(CrossPlatformError):
            validate_published_at('   ')

    def test_digest_is_required_and_well_formed(self) -> None:
        with self.assertRaises(CrossPlatformError):
            validate_digest('')
        with self.assertRaises(CrossPlatformError):
            validate_digest('md5:abc')
        with self.assertRaises(CrossPlatformError):
            validate_digest('sha256:' + 'A' * 64)
        with self.assertRaises(CrossPlatformError):
            make('https://example.com/a', digest='')
        with self.assertRaises(CrossPlatformError):
            make('https://example.com/a', digest='md5:abc')

    def test_content_digest_normalises_line_endings(self) -> None:
        self.assertEqual(content_digest('a\r\nb'), content_digest('a\nb'))
        self.assertEqual(content_digest(' 正文 '), content_digest('正文'))
        self.assertNotEqual(content_digest('正文'), content_digest('另一个正文'))
        self.assertTrue(content_digest('正文').startswith('sha256:'))
        with self.assertRaises(CrossPlatformError):
            content_digest('   ')

    def test_title_and_note_types(self) -> None:
        with self.assertRaises(CrossPlatformError):
            make('https://example.com/a', title='x' * (MAX_TITLE_CHARS + 1))
        with self.assertRaises(CrossPlatformError):
            make('https://example.com/a', note=123)  # type: ignore[arg-type]

    def test_as_dict_exposes_derived_fields(self) -> None:
        payload = make('https://example.com/a', platform='tapTap',
                       published='2026-10-17').as_dict()
        self.assertEqual(payload['platform'], 'taptap')
        self.assertEqual(payload['platform_label'], 'TapTap')
        self.assertEqual(payload['effective_basis'], 'published_at')
        self.assertEqual(payload['signal_type'], 'news')
        self.assertIn('digest', payload)
        self.assertIn('note', payload)


class UrlTests(unittest.TestCase):
    def test_url_key_normalises_same_page(self) -> None:
        keys = {
            url_key('https://www.example.com/a/'),
            url_key('https://example.com/a'),
            url_key('https://EXAMPLE.com:443/a'),
        }
        self.assertEqual(len(keys), 1)
        self.assertEqual(url_key('https://example.com/a'), 'https://example.com/a')
        self.assertNotEqual(url_key('https://example.com/a'), url_key('https://example.com/b'))
        self.assertNotEqual(url_key('https://sub.example.com/a'),
                            url_key('https://sub.example.com/b'))

    def test_url_key_rejects_invalid(self) -> None:
        with self.assertRaises(CrossPlatformError):
            url_key('http://example.com/a')

    def test_platform_of_url(self) -> None:
        self.assertEqual(platform_of_url('https://www.taptap.cn/review/1'), 'taptap')
        self.assertEqual(platform_of_url('https://t.taptap.cn/x'), 'taptap')
        self.assertEqual(platform_of_url('https://www.bilibili.com/video/BV1'), 'bilibili')
        self.assertEqual(platform_of_url('https://b23.tv/abc'), 'bilibili')
        self.assertEqual(platform_of_url('https://www.xiaohongshu.com/explore/1'),
                         'xiaohongshu')
        self.assertEqual(platform_of_url('https://v.douyin.com/abc'), 'douyin')
        self.assertEqual(platform_of_url('https://ak.hypergryph.com/news/0799'), 'media')
        self.assertEqual(platform_of_url(''), 'media')

    def test_infer_signal_type(self) -> None:
        self.assertEqual(infer_signal_type('https://ak.hypergryph.com/news/0799', '制作组通讯#70期'),
                         'announcement')
        self.assertEqual(infer_signal_type('https://example.com/a', '明日方舟新手攻略'), 'guide')
        self.assertEqual(infer_signal_type('https://www.bilibili.com/video/BV1', '通讯解读'),
                         'creator_content')
        self.assertEqual(infer_signal_type('https://www.taptap.cn/review/1', '随便说两句'),
                         'discussion')
        self.assertEqual(infer_signal_type('https://gameinns.com/watch/1', '通讯奖励一览'),
                         'guide')
        self.assertEqual(infer_signal_type('https://gameinns.com/watch/2', '某站报道'),
                         'news')
        self.assertEqual(infer_signal_type('https://v.douyin.com/abc', '现场视频'),
                         'creator_content')


class TimelineTests(unittest.TestCase):
    def test_sorts_out_of_order_input(self) -> None:
        items = [
            make('https://example.com/3', published='2026-10-03T00:00:00+08:00'),
            make('https://example.com/2', published='2026-10-02T00:00:00+08:00'),
            make('https://example.com/1', published='2026-10-01T00:00:00+08:00'),
        ]
        timeline = build_timeline(items, event='demo')
        self.assertEqual([item.url for item in timeline.observations],
                         ['https://example.com/1', 'https://example.com/2',
                          'https://example.com/3'])
        self.assertEqual(timeline.anomalies['input_out_of_order_pairs'], 2)
        self.assertFalse(timeline.anomalies['input_was_sorted'])

    def test_missing_published_at_uses_observed_time(self) -> None:
        items = [
            make('https://example.com/published', published='2026-10-01T00:00:00+08:00'),
            make('https://example.com/missing', observed='2026-10-02T00:00:00+08:00'),
            make('https://example.com/earlier', observed='2026-09-30T00:00:00+08:00'),
        ]
        timeline = build_timeline(items)
        self.assertEqual([item.url for item in timeline.observations],
                         ['https://example.com/earlier', 'https://example.com/published',
                          'https://example.com/missing'])
        self.assertEqual(timeline.coverage['without_published_at'], 2)
        self.assertEqual(timeline.coverage['with_published_at'], 1)
        self.assertEqual(timeline.observations[0].effective_basis, 'observed_at')
        # 阶段只用有发布时间的条目；缺时间的单独列出
        self.assertEqual([item.url for item in timeline.untimed],
                         ['https://example.com/earlier', 'https://example.com/missing'])
        self.assertEqual(sum(group.count for group in timeline.stages), 1)

    def test_untimed_cluster_never_becomes_peak(self) -> None:
        items = [make(f'https://example.com/p{i}', published='2026-10-01T00:00:00+08:00')
                 for i in range(2)]
        items += [make(f'https://example.com/u{i}', observed='2026-12-04T11:40:00+08:00')
                  for i in range(8)]
        timeline = build_timeline(items)
        self.assertEqual(len(timeline.untimed), 8)
        self.assertNotIn('peak', [group.stage for group in timeline.stages])
        self.assertEqual(sum(group.count for group in timeline.stages), 2)

    def test_dedupe_same_url_keeps_first(self) -> None:
        items = [
            make('https://www.example.com/a/', platform='bilibili', title='第一次'),
            make('https://example.com/a', platform='taptap', title='第二次'),
        ]
        timeline = build_timeline(items)
        self.assertEqual(len(timeline.observations), 1)
        self.assertEqual(timeline.observations[0].title, '第一次')
        self.assertEqual(timeline.coverage['duplicate_url_count'], 1)
        self.assertEqual(timeline.coverage['duplicates'][0]['count'], 2)
        self.assertEqual(timeline.coverage['duplicates'][0]['platforms'], ['taptap', 'bilibili'])

    def test_platform_counts_cover_all_platforms(self) -> None:
        timeline = build_timeline([
            make('https://example.com/a', platform='bilibili'),
            make('https://example.com/b', platform='bilibili'),
            make('https://example.com/c', platform='douyin'),
        ])
        counts = timeline.coverage['platform_counts']
        self.assertEqual(list(counts), list(PLATFORMS))
        self.assertEqual(counts['bilibili'], 2)
        self.assertEqual(counts['douyin'], 1)
        self.assertEqual(counts['taptap'], 0)

    def test_span_hours(self) -> None:
        timeline = build_timeline([
            make('https://example.com/a', published='2026-10-01T00:00:00+08:00'),
            make('https://example.com/b', published='2026-10-02T00:00:00+08:00'),
        ])
        self.assertEqual(timeline.coverage['span_hours'], 24.0)

    def test_published_after_observed_is_flagged(self) -> None:
        timeline = build_timeline([
            make('https://example.com/a', published='2027-01-01T00:00:00+08:00',
                 observed='2026-12-04T11:40:00+08:00'),
        ])
        self.assertEqual(timeline.anomalies['published_after_observed'],
                         ['https://example.com/a'])

    def test_same_input_same_output(self) -> None:
        items = [make('https://example.com/a', published='2026-10-01'),
                 make('https://example.com/b', platform='taptap')]
        self.assertEqual(build_timeline(items, event='e').as_dict(),
                         build_timeline(items, event='e').as_dict())

    def test_rejects_non_observation(self) -> None:
        with self.assertRaises(TypeError):
            build_timeline([{'url': 'https://example.com/a'}])  # type: ignore[list-item]
        with self.assertRaises(TypeError):
            check_observations([object()])  # type: ignore[list-item]

    def test_check_observations_counts(self) -> None:
        audit = check_observations([
            make('https://example.com/a', published='2026-10-01'),
            make('https://example.com/a', published='2026-10-02'),
            make('https://example.com/b', platform='taptap'),
        ])
        self.assertEqual(audit['input_count'], 3)
        self.assertEqual(audit['observation_count'], 2)
        self.assertEqual(audit['duplicate_url_count'], 1)
        self.assertEqual(audit['platform_counts']['taptap'], 1)
        self.assertEqual(audit['with_published_at'], 1)
        self.assertEqual(audit['without_published_at'], 1)


class StageTests(unittest.TestCase):
    def test_single_observation_is_first_only(self) -> None:
        groups = assign_stages([make('https://example.com/a', published='2026-10-01')])
        self.assertEqual([group.stage for group in groups], ['first'])
        self.assertEqual(groups[0].count, 1)
        self.assertTrue(groups[0].reason)

    def test_earliest_tie_all_first(self) -> None:
        groups = assign_stages([
            make('https://example.com/a', published='2026-10-01T10:00:00+08:00'),
            make('https://example.com/b', published='2026-10-01T10:00:00+08:00'),
            make('https://example.com/c', published='2026-10-05T10:00:00+08:00'),
        ])
        self.assertEqual([group.stage for group in groups], ['first', 'spread'])
        self.assertEqual(groups[0].count, 2)
        self.assertEqual(groups[1].count, 1)

    def test_single_remaining_burst_is_peak_with_caveat(self) -> None:
        groups = assign_stages([
            make('https://example.com/first', published='2026-10-01T17:00:00+08:00'),
            make('https://example.com/a', published='2026-10-02T09:00:00+08:00'),
            make('https://example.com/b', published='2026-10-02T18:00:00+08:00'),
            make('https://example.com/c', published='2026-10-03T09:00:00+08:00'),
        ])
        self.assertEqual([group.stage for group in groups], ['first', 'peak'])
        self.assertEqual(groups[1].count, 3)
        self.assertIn('无法与其他窗口比较', groups[1].reason)

    def test_full_lifecycle(self) -> None:
        groups = assign_stages([
            make('https://example.com/first', published='2026-10-01T12:00:00+08:00'),
            make('https://example.com/s1', published='2026-10-03T09:00:00+08:00'),
            make('https://example.com/s2', published='2026-10-03T20:00:00+08:00'),
            make('https://example.com/p1', published='2026-10-06T09:00:00+08:00'),
            make('https://example.com/p2', published='2026-10-06T12:00:00+08:00'),
            make('https://example.com/p3', published='2026-10-07T09:00:00+08:00'),
            make('https://example.com/p4', published='2026-10-07T18:00:00+08:00'),
            make('https://example.com/d1', published='2026-10-20T09:00:00+08:00'),
        ])
        self.assertEqual([group.stage for group in groups],
                         ['first', 'spread', 'peak', 'decay'])
        self.assertEqual([group.count for group in groups], [1, 2, 4, 1])
        peak = groups[2]
        self.assertIn('检索召回最集中', peak.reason)
        self.assertIn('不代表讨论量', peak.reason)
        decay = groups[3]
        self.assertIn('不代表热度确实下降', decay.reason)

    def test_no_peak_when_all_bursts_are_singletons(self) -> None:
        groups = assign_stages([
            make('https://example.com/first', published='2026-10-01T00:00:00+08:00'),
            make('https://example.com/a', published='2026-10-04T00:00:00+08:00'),
            make('https://example.com/b', published='2026-10-10T00:00:00+08:00'),
            make('https://example.com/c', published='2026-10-20T00:00:00+08:00'),
        ])
        self.assertEqual([group.stage for group in groups], ['first', 'spread'])
        self.assertEqual(groups[1].count, 3)
        self.assertIn('识别不到峰值', groups[1].reason)

    def test_gap_threshold_cuts_bursts(self) -> None:
        groups = assign_stages([
            make('https://example.com/first', published='2026-10-01T00:00:00+08:00'),
            make('https://example.com/a', published='2026-10-02T00:00:00+08:00'),
            make('https://example.com/b', published='2026-10-04T00:00:00+08:00'),
            make('https://example.com/c', published='2026-10-06T01:00:00+08:00'),
        ])
        self.assertEqual([group.stage for group in groups], ['first', 'peak', 'decay'])
        self.assertEqual(groups[1].count, 2)
        self.assertEqual(groups[2].count, 1)

    def test_stage_urls_cover_every_observation(self) -> None:
        items = [make(f'https://example.com/{index}',
                      published=f'2026-10-0{index + 1}T00:00:00+08:00')
                 for index in range(4)]
        groups = assign_stages(items)
        covered = [url for group in groups for url in group.observation_urls]
        self.assertEqual(sorted(covered), sorted(item.url for item in items))
        self.assertEqual(sum(group.count for group in groups), len(items))

    def test_stage_group_validation(self) -> None:
        with self.assertRaises(CrossPlatformError):
            StageGroup(stage='rumor', start_at='', end_at='', count=0,
                       platforms=(), observation_urls=(), reason='原因')
        with self.assertRaises(CrossPlatformError):
            StageGroup(stage='first', start_at='', end_at='', count=0,
                       platforms=(), observation_urls=(), reason='   ')

    def test_invalid_gap_hours(self) -> None:
        with self.assertRaises(CrossPlatformError):
            assign_stages([], gap_hours=0)

    def test_stage_order_is_monotone_in_time(self) -> None:
        groups = assign_stages([
            make('https://example.com/first', published='2026-10-01T00:00:00+08:00'),
            make('https://example.com/a', published='2026-10-03T00:00:00+08:00'),
            make('https://example.com/b', published='2026-10-03T06:00:00+08:00'),
            make('https://example.com/c', published='2026-10-20T00:00:00+08:00'),
        ])
        starts = [group.start_at for group in groups]
        self.assertEqual(starts, sorted(starts))
        self.assertEqual([group.stage for group in groups], ['first', 'peak', 'decay'])


class RenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.timeline = build_timeline([
            make('https://ak.hypergryph.com/news/0799', title='制作组通讯#70期',
                 signal_type='announcement', published='2026-10-17T17:00:00+08:00',
                 note='已抓取正文'),
            make('https://www.bilibili.com/video/BV1', platform='bilibili',
                 title='通讯解读', signal_type='creator_content',
                 published='2026-10-18T09:00:00+08:00', note='未见正文，仅标题与摘要'),
            make('https://www.taptap.cn/review/1', platform='taptap',
                 title='玩家讨论', signal_type='discussion', published='2026-10-19T09:00:00+08:00'),
        ], event='明日方舟 制作组通讯70期', generated_at='2026-12-04T11:40:00+08:00')

    def test_render_contains_core_sections(self) -> None:
        text = render_markdown(self.timeline)
        self.assertIn('# 跨平台事件时间线（候选）：明日方舟 制作组通讯70期', text)
        self.assertIn('## 阶段（启发式候选）', text)
        self.assertIn('## 时间线明细', text)
        self.assertIn('## 局限', text)
        self.assertIn('B站', text)
        self.assertIn('https://www.bilibili.com/video/BV1', text)
        self.assertIn('未见正文，仅标题与摘要', text)
        for limitation in LIMITATIONS:
            self.assertIn(limitation, text)

    def test_render_empty_timeline(self) -> None:
        text = render_markdown(build_timeline([], event='空事件'))
        self.assertIn('本次检索没有召回', text)
        self.assertIn('| — | — | 0 | — | 没有观察，无法分组 |', text)

    def test_render_separates_untimed(self) -> None:
        timeline = build_timeline([
            make('https://example.com/a', published='2026-10-01T00:00:00+08:00'),
            make('https://example.com/b', observed='2026-12-04T11:40:00+08:00'),
        ], event='混合事件')
        text = render_markdown(timeline)
        self.assertIn('## 未参与阶段的条目（无发布时间）', text)
        self.assertIn('共 1 条', text)
        payload = timeline.as_dict()
        self.assertEqual(len(payload['untimed']), 1)
        self.assertEqual(payload['untimed'][0]['url'], 'https://example.com/b')

    def test_write_outputs_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            json_path, markdown_path = write_outputs(self.timeline, directory)
            self.assertTrue(json_path.is_file())
            self.assertTrue(markdown_path.is_file())
            payload = json.loads(Path(json_path).read_text(encoding='utf-8'))
            self.assertEqual(payload['schema'], SCHEMA)
            self.assertEqual(payload['event'], '明日方舟 制作组通讯70期')
            self.assertEqual(len(payload['observations']), 3)
            self.assertEqual([item['stage'] for item in payload['stages']][0], 'first')
            self.assertTrue(all(item['stage'] in STAGES for item in payload['stages']))
            self.assertEqual(payload['coverage']['platform_counts']['taptap'], 1)
            self.assertEqual(payload['boundary'],
                             '跨平台时间线是检索召回与人工整理的候选集合：条数是召回条数而不是讨论量，'
                             '阶段是「相邻时间差 + 簇内条数」的启发式分组，不判断首发归属、真假、因果与转化。')
            text = Path(markdown_path).read_text(encoding='utf-8')
            self.assertIn('明日方舟 制作组通讯70期', text)

    def test_write_outputs_rejects_wrong_type(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(TypeError):
                write_outputs({'schema': SCHEMA}, directory)  # type: ignore[arg-type]

    def test_peak_count_matches_rule_constant(self) -> None:
        self.assertEqual(PEAK_MIN_COUNT, 2)
        self.assertEqual(STAGES, ('first', 'spread', 'peak', 'decay'))


if __name__ == '__main__':
    unittest.main()
