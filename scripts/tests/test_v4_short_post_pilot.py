"""Offline contracts for separate short-post article/comment evidence."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from acquisition import model
from scripts.v4_live_business_pilot import BusinessEvent
from scripts.v4_short_post_pilot import _payloads_separate, run_short_pilot
from scripts.verify_v4_short_post_candidate import evaluate_directory

VERSION = 'sha256:' + 'c' * 64
ARTICLE = '帖子太短，但仍是独立主帖。'
COMMENTS = '玩家评论甲：不同意。\n玩家评论乙：只是个例。'


class FakeConnection:
    host = 'www.taptap.cn'
    port = 443
    resolved_ips = ('93.184.216.34',)
    decision = 'allowed'
    reason = 'allowed'
    bytes_in = 2048
    bytes_out = 512
    at = '2026-11-25T19:10:00+08:00'


class FakeDriver:
    backend = 'playwright'

    def __init__(self, *, event, artifact_dir, comments=True, article_includes_comments=False):
        self.event = event
        self.artifact_dir = Path(artifact_dir)
        self.egress_records = (FakeConnection(),)
        self.launch_info = {'browser': 'FakeBrowser/1.0', 'fixture_mode': False}
        self.call_counts = {'open': 0, 'extract_dom': 0}
        self.goals = []
        article_text = ARTICLE + '\n' + COMMENTS if article_includes_comments else ARTICLE
        regions = [model.Region('article', 'article_body', (0, 100, 1200, 100), text=article_text)]
        if comments:
            regions.append(model.Region('comments', 'comments', (0, 400, 1200, 300), text=COMMENTS))
        self.view = model.PageView(
            page_version=VERSION, url=event.url, title=event.title,
            viewport=(1440, 1000), scroll_height=1000,
            dom_text=article_text + '\n' + COMMENTS, regions=tuple(regions))

    def open(self, goal):
        self.goals.append(goal)
        self.call_counts['open'] += 1
        return self.view

    def inspect(self, view):
        return model.Observation(action='inspect', page_version=view.page_version,
                                 cost=model.action_cost('inspect'), view=view)

    def locate(self, view, goal):
        return model.Observation(action='locate', page_version=view.page_version,
                                 cost=model.action_cost('locate'),
                                 candidates=tuple(item.region_id for item in view.regions), view=view)

    def extract(self, view, region, method):
        self.call_counts['extract_dom'] += 1
        text = region.text or (ARTICLE if region.role == 'article_body' else COMMENTS)
        return model.Observation(
            action='extract', page_version=view.page_version, region_id=region.region_id,
            role=region.role, extraction=method, text=text,
            capture_id='capture_' + region.region_id.encode('utf-8').hex()[:24].ljust(24, '0'),
            bbox=region.bbox, cost=model.action_cost('extract', method), view=view,
            note='合成证据，未核验')

    def interact(self, view, region):
        return model.Observation(action='interact', page_version=view.page_version,
                                 region_id=region.region_id, role=region.role,
                                 cost=model.action_cost('interact'), view=view)

    def close(self):
        pass


def make_event() -> BusinessEvent:
    return BusinessEvent(
        event_id='short_dev_post', url='https://www.taptap.cn/moment/874419296049039531',
        title='短帖开发样本', source='TapTap 公开帖子',
        published_at='2026-11-25T18:00:00+08:00',
        objective='提取短帖主帖与公开评论，保持角色分离',
        allowed_hosts=('www.taptap.cn',))


def factory(*, comments=True, article_includes_comments=False):
    def create(*, event, artifact_dir):
        return FakeDriver(event=event, artifact_dir=artifact_dir, comments=comments,
                          article_includes_comments=article_includes_comments)
    return create


class ShortPostPilotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='v4-short-post-')
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / 'out'

    def test_separate_short_article_and_comments_are_delivered(self):
        result = run_short_pilot([make_event()], self.out, driver_factory=factory())
        self.assertEqual(result['delivered'], 1)
        report = json.loads((self.out / 'short_dev_post-observation.json').read_text(encoding='utf-8'))
        self.assertEqual(report['article']['body'], ARTICLE)
        self.assertEqual(report['comments']['body'], COMMENTS)
        self.assertNotIn(COMMENTS, report['article']['body'])
        self.assertEqual(report['article']['page_version'], report['comments']['page_version'])
        self.assertTrue(all(item['passed'] for item in report['mechanical_checks']))
        self.assertFalse((self.out / 'short_dev_post' / 'evidence.json').exists())
        summary = json.loads((self.out / 'summary.json').read_text(encoding='utf-8'))
        self.assertEqual(summary['events'][0]['article_adaptive']['cost']['units'], 2)

    def test_short_shared_line_and_partial_clause_are_rejected(self):
        self.assertFalse(_payloads_separate(
            {'body': '主帖内容\n赞同\n其他'}, {'body': '赞同\n这是一条很长的独立评论'}))
        self.assertFalse(_payloads_separate(
            {'body': '主帖内容\n我不同意这个结论'}, {'body': '玩家甲：我不同意这个结论'}))

    def test_partial_comment_overlap_blocks_delivery(self):
        result = run_short_pilot([make_event()], self.out,
                                 driver_factory=factory(article_includes_comments=True))
        self.assertEqual(result['delivered'], 0)
        report = json.loads((self.out / 'short_dev_post-observation.json').read_text(encoding='utf-8'))
        check = next(item for item in report['mechanical_checks'] if item['id'] == 'roles_not_merged')
        self.assertFalse(check['passed'])
        self.assertEqual(check['actual'], 'overlap_or_missing')

    def test_markdown_reports_real_character_counts(self):
        run_short_pilot([make_event()], self.out, driver_factory=factory())
        markdown = (self.out / 'short_dev_post-observation.md').read_text(encoding='utf-8')
        self.assertIn(f'主帖字符：{len(ARTICLE)}', markdown)
        self.assertIn(f'评论字符：{len(COMMENTS)}', markdown)

    def test_runner_enforces_holdout_disjointness(self):
        self.out.mkdir(parents=True, exist_ok=True)
        holdout = self.out / 'holdout.json'
        holdout.write_text(json.dumps({'events': [{'event_id': 'short_dev_post'}]}), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '重叠'):
            run_short_pilot([make_event()], self.out, driver_factory=factory(),
                            holdout_events=holdout)
        holdout.write_text(json.dumps({'events': [{'event_id': 'other_event'}]}), encoding='utf-8')
        run_short_pilot([make_event()], self.out, driver_factory=factory(),
                        holdout_events=holdout)
        report = json.loads((self.out / 'short_dev_post-observation.json').read_text(encoding='utf-8'))
        self.assertTrue(report['holdout_check']['checked'])

    def test_evaluation_rebuild_checks_holdout_disjointness(self):
        run_short_pilot([make_event()], self.out, driver_factory=factory())
        holdout = self.out / 'holdout.json'
        holdout.write_text(json.dumps({'events': [{'event_id': 'other_event'}]}), encoding='utf-8')
        result = evaluate_directory(self.out, holdout_events=holdout)
        self.assertEqual(result['baseline_business_qualified'], 0)
        self.assertEqual(result['candidate_observations_delivered'], 1)
        self.assertEqual(result['cost_units']['article_adaptive'], 2)
        holdout.write_text(json.dumps({'events': [{'event_id': 'short_dev_post'}]}), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '重叠'):
            evaluate_directory(self.out, holdout_events=holdout)
        holdout.write_text(json.dumps({'events': [{'event_id': 'other_event',
                                                   'url': make_event().url}]}), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'urls='):
            evaluate_directory(self.out, holdout_events=holdout)
        unchecked = evaluate_directory(self.out)
        self.assertIsNone(unchecked['holdout_events_used'])
        self.assertFalse(unchecked['holdout_check']['checked'])

    def test_missing_comments_is_failure_not_article_backfill(self):
        result = run_short_pilot([make_event()], self.out,
                                 driver_factory=factory(comments=False))
        self.assertEqual(result['delivered'], 0)
        report = json.loads((self.out / 'short_dev_post-observation.json').read_text(encoding='utf-8'))
        self.assertIsNone(report['comments'])
        self.assertTrue(any('comments' in error for error in report['errors']))
        self.assertFalse(report['delivered'])
