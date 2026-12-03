"""Offline tests for the real-business acquisition pilot runner.

The fake driver never accesses the network. It verifies runner contracts:
semantic article evidence is required, failures are retained, egress decisions
are audited, and the emitted research pack is replayable by the content layer.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from dataclasses import dataclass
from pathlib import Path

from acquisition import model
from scripts.v4_live_business_pilot import (
    BusinessEvent,
    MIN_ARTICLE_CHARS,
    PilotError,
    _article_body,
    load_events,
    run_pilot,
)

BODY = ('这是合成公开帖子正文，用于验证动态取证到研究包的链路。' * 12)
VERSION = 'sha256:' + 'a' * 64


@dataclass(frozen=True)
class FakeConnection:
    host: str
    port: int = 443
    resolved_ips: tuple[str, ...] = ('93.184.216.34',)
    decision: str = 'allowed'
    reason: str = 'allowed'
    bytes_in: int = 2048
    bytes_out: int = 512
    at: str = '2026-11-25T13:00:00+08:00'


class FakeDriver:
    backend = 'playwright'

    def __init__(self, *, event, artifact_dir, article_body=True, egress=None):
        self.event = event
        self.artifact_dir = Path(artifact_dir)
        self.article_body = article_body
        self.egress_records = tuple(egress or (FakeConnection('www.taptap.cn'),))
        self.launch_info = {'browser': 'FakeBrowser/1.0', 'fixture_mode': False,
                            'allow_url_mode': True, 'proxy_server': 'http://127.0.0.1:9'}
        self.call_counts = {'open': 0, 'extract_dom': 0}
        self.closed = False
        role = 'article_body' if article_body else 'section'
        self.view = model.PageView(
            page_version=VERSION,
            url=event.url,
            title=event.title,
            viewport=(1440, 1000),
            scroll_height=1800,
            dom_text=BODY,
            regions=(model.Region('dom_0', role, (0, 200, 1200, 900), text=BODY),),
        )

    def open(self, goal):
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
        text = BODY if region.region_id in ('dom:body', 'dom_0') else ''
        return model.Observation(
            action='extract', page_version=view.page_version, region_id=region.region_id,
            role=region.role, extraction=method, text=text,
            capture_id='capture_' + ('a' * 24), bbox=region.bbox,
            cost=model.action_cost('extract', method), view=view,
            note='合成证据，未核验',
        )

    def interact(self, view, region):
        return model.Observation(action='interact', page_version=view.page_version,
                                 region_id=region.region_id, role=region.role,
                                 cost=model.action_cost('interact'), view=view)

    def close(self):
        self.closed = True


def make_event(event_id='yanyun_pilot') -> BusinessEvent:
    return BusinessEvent(
        event_id=event_id,
        url='https://www.taptap.cn/moment/873700920897045722',
        title='燕云近期流水，新外观没氪爆',
        source='TapTap 公开帖子',
        published_at='2026-11-22T22:55:32+08:00',
        objective='读取公开帖子正文',
        allowed_hosts=('www.taptap.cn',),
    )


def factory(*, article_body=True, egress=None):
    def create(*, event, artifact_dir):
        return FakeDriver(event=event, artifact_dir=artifact_dir,
                          article_body=article_body, egress=egress)
    return create


class InputTests(unittest.TestCase):
    def test_load_events_and_reject_duplicate_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'events.json'
            path.write_text(json.dumps({'events': [make_event().as_dict()]}), encoding='utf-8')
            self.assertEqual(load_events(path)[0].event_id, 'yanyun_pilot')
            path.write_text(json.dumps({'events': [make_event().as_dict(),
                                                   make_event().as_dict()]}), encoding='utf-8')
            with self.assertRaises(ValueError):
                load_events(path)

    def test_url_host_must_be_allowlisted(self):
        raw = make_event().as_dict()
        raw['allowed_hosts'] = ['example.com']
        with self.assertRaises(ValueError):
            BusinessEvent.from_dict(raw)

    def test_event_id_must_be_a_safe_single_directory(self):
        base = make_event()
        with self.assertRaises(ValueError):
            BusinessEvent(event_id='..', url=base.url, title=base.title, source=base.source,
                          published_at=base.published_at, objective=base.objective,
                          allowed_hosts=base.allowed_hosts)
        for event_id in ('..', 'event.', 'con', '../escape'):
            raw = make_event().as_dict()
            raw['event_id'] = event_id
            with self.assertRaises(ValueError):
                BusinessEvent.from_dict(raw)


class ArticleBodyTests(unittest.TestCase):
    def test_requires_semantic_article_body(self):
        event = make_event()
        run = {'trace': {'evidence': [{'region': 'dom_0', 'text': BODY,
                                       'page_version': VERSION}]},
               'page': {'regions': [{'region_id': 'dom_0', 'role': 'section'}],
                        'title': event.title}}
        with self.assertRaises(PilotError):
            _article_body(event, run)

    def test_rejects_short_article(self):
        event = make_event()
        run = {'trace': {'evidence': [{'region': 'dom_0', 'text': '太短',
                                       'page_version': VERSION}]},
               'page': {'regions': [{'region_id': 'dom_0', 'role': 'article_body'}],
                        'title': event.title}}
        with self.assertRaises(PilotError):
            _article_body(event, run)

    def test_rejects_invalid_page_version(self):
        event = make_event()
        run = {'trace': {'evidence': [{'region': 'dom_0', 'text': BODY,
                                       'page_version': 'sha256:short'}]},
               'page': {'regions': [{'region_id': 'dom_0', 'role': 'article_body'}],
                        'title': event.title}}
        with self.assertRaises(PilotError):
            _article_body(event, run)

    def test_rejects_evidence_mixed_across_page_versions(self):
        event = make_event()
        run = {'trace': {'evidence': [
            {'region': 'dom_0', 'text': BODY, 'page_version': VERSION},
            {'region': 'dom_1', 'text': BODY + '第二段', 'page_version': 'sha256:' + 'b' * 64},
        ]}, 'page': {'regions': [
            {'region_id': 'dom_0', 'role': 'article_body'},
            {'region_id': 'dom_1', 'role': 'article_body'},
        ], 'title': event.title}}
        with self.assertRaises(PilotError):
            _article_body(event, run)


class RunPilotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='v4-live-business-pilot-')
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / 'out'

    def test_success_writes_replayable_evidence_and_baseline(self):
        result = run_pilot([make_event()], self.out, driver_factory=factory())
        self.assertTrue(result['checks_passed'])
        report = json.loads((self.out / 'yanyun_pilot-pilot.json').read_text(encoding='utf-8'))
        self.assertEqual(set(report['runs']), {'adaptive', 'legacy_v3'})
        self.assertTrue(all(item['passed'] for item in report['mechanical_checks']))
        evidence = json.loads((self.out / 'yanyun_pilot' / 'evidence.json').read_text(
            encoding='utf-8'))
        self.assertGreaterEqual(len(evidence['article']['body']), MIN_ARTICLE_CHARS)
        self.assertEqual(evidence['acquisition']['policy'], 'adaptive')
        self.assertEqual(evidence['acquisition']['page_version'], VERSION)
        self.assertEqual(evidence['acquisition']['body_sha256'],
                         hashlib.sha256(evidence['article']['body'].encode('utf-8')).hexdigest())
        self.assertFalse(evidence['verification']['independent_fact_check'])
        self.assertTrue(all(item['verified'] is False
                            for item in evidence['acquisition']['captures']))
        summary = json.loads((self.out / 'summary.json').read_text(encoding='utf-8'))
        self.assertTrue(summary['events'][0]['delivered'])

    def test_missing_article_body_is_failure_not_success(self):
        result = run_pilot([make_event()], self.out,
                           driver_factory=factory(article_body=False))
        self.assertFalse(result['checks_passed'])
        self.assertFalse((self.out / 'yanyun_pilot' / 'evidence.json').exists())
        self.assertTrue(any('article_body' in item['detail'] for item in result['failures']))
        summary = json.loads((self.out / 'summary.json').read_text(encoding='utf-8'))
        self.assertFalse(summary['events'][0]['delivered'])

    def test_egress_allowlist_violation_fails_checks(self):
        result = run_pilot([make_event()], self.out, driver_factory=factory(
            egress=(FakeConnection('evil.example', decision='allowed'),)))
        self.assertFalse(result['checks_passed'])
        report = result['reports'][0]
        check = next(item for item in report['mechanical_checks']
                     if item['id'] == 'egress_allowlist_respected')
        self.assertFalse(check['passed'])
        self.assertFalse((self.out / 'yanyun_pilot' / 'evidence.json').exists())
        summary = json.loads((self.out / 'summary.json').read_text(encoding='utf-8'))
        self.assertFalse(summary['events'][0]['delivered'])

    def test_baseline_egress_violation_blocks_delivery(self):
        def create(*, event, artifact_dir):
            records = ((FakeConnection('www.taptap.cn'),) if '__adaptive' in Path(artifact_dir).name
                       else (FakeConnection('evil.example', decision='allowed'),))
            return FakeDriver(event=event, artifact_dir=artifact_dir, egress=records)
        result = run_pilot([make_event()], self.out, driver_factory=create)
        self.assertFalse(result['checks_passed'])
        check = next(item for item in result['reports'][0]['mechanical_checks']
                     if item['id'] == 'legacy_v3_egress_allowlist_respected')
        self.assertFalse(check['passed'])
        self.assertFalse((self.out / 'yanyun_pilot' / 'evidence.json').exists())

    def test_baseline_open_failure_blocks_delivery(self):
        def create(*, event, artifact_dir):
            driver = FakeDriver(event=event, artifact_dir=artifact_dir)
            if '__legacy_v3' in Path(artifact_dir).name:
                def fail_open(_goal):
                    raise RuntimeError('synthetic baseline open failure')
                driver.open = fail_open
            return driver
        result = run_pilot([make_event()], self.out, driver_factory=create)
        self.assertFalse(result['checks_passed'])
        baseline = next(item for item in result['reports'][0]['mechanical_checks']
                        if item['id'] == 'legacy_v3_baseline_succeeded')
        self.assertFalse(baseline['passed'])
        self.assertFalse((self.out / 'yanyun_pilot' / 'evidence.json').exists())

    def test_failed_rerun_removes_stale_success_evidence(self):
        self.assertTrue(run_pilot([make_event()], self.out,
                                  driver_factory=factory())['checks_passed'])
        evidence = self.out / 'yanyun_pilot' / 'evidence.json'
        self.assertTrue(evidence.is_file())
        result = run_pilot([make_event()], self.out,
                           driver_factory=factory(article_body=False))
        self.assertFalse(result['checks_passed'])
        self.assertFalse(evidence.exists())


if __name__ == '__main__':
    unittest.main()
