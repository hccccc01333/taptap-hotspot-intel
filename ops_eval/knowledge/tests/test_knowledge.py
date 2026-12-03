# -*- coding: utf-8 -*-
"""Offline unit tests: local fixtures only, no network, no credentials, no model key."""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from dataclasses import replace

from ops_eval.schemas import EvidenceRef
from ops_eval.store import OpsEvalStore

from ops_eval.knowledge import (
    ActivityCrawler,
    CaseLibrary,
    EvidenceVerifier,
    HistoricalCase,
    KnowledgeGraph,
    NetworkDisabledError,
    OfficialCrawler,
    OFFICIAL_HANDBOOK_PATHS,
    OFFICIAL_HANDBOOK_URLS,
    RuleExtractor,
    SCOPE_DISCLAIMER,
    CommunityCrawler,
    VersionManager,
    build_knowledge_record,
    sha256_text,
)

FIXTURE_BODY = (
    "# TapTap 开发者手册（公开页面 · 测试夹具）\n"
    "预约页面说明：开发者可配置预约入口与预约奖励。\n"
    "活动仅在游戏内发生，TapTap 没有实际承接，因此不符合该资源申请条件。\n"
    "社区内容需遵守社区规范，违规内容会被处理。\n"
    "本页最后更新：2026-01-15。\n"
)
FIXTURE_URL = 'https://developer.taptap.cn/docs/events/events-handbook'
FIXTURE_DATE = '2026-11-27T00:00:00+00:00'


def local_fetcher(mapping: dict[str, str]):
    """A deterministic, offline fetch function (the explicit network opt-in)."""
    def _fetch(url: str) -> str:
        if url not in mapping:
            raise KeyError(f'fixture url not found: {url}')
        return mapping[url]
    return _fetch


def make_evidence(body: str = FIXTURE_BODY, **overrides) -> EvidenceRef:
    base = dict(
        source_type='official_document',
        source_url=FIXTURE_URL,
        quote='活动仅在游戏内发生，TapTap 没有实际承接',
        scope=SCOPE_DISCLAIMER,
        valid_from='2026-01-01',
        valid_until='2026-12-31',
        evidence_status='unverified',
        content_sha256=sha256_text(body),
        captured_at=FIXTURE_DATE,
    )
    base.update(overrides)
    return EvidenceRef(**base)


class OfflineCrawlerTests(unittest.TestCase):
    def test_all_crawlers_offline_by_default(self):
        for crawler, url in (
            (OfficialCrawler(), FIXTURE_URL),
            (ActivityCrawler(), 'https://example.test/activity'),
            (CommunityCrawler(), 'https://example.test/thread'),
        ):
            with self.subTest(crawler=type(crawler).__name__):
                self.assertFalse(crawler.online)
                with self.assertRaises(NetworkDisabledError):
                    crawler.collect(url)

    def test_four_official_handbook_urls_registered(self):
        self.assertEqual(len(OFFICIAL_HANDBOOK_PATHS), 4)
        self.assertEqual(len(OFFICIAL_HANDBOOK_URLS), 4)
        joined = ' '.join(OFFICIAL_HANDBOOK_URLS)
        for fragment in (
            'teaser/reserve-handbook', 'events/events-handbook',
            'long-term/long-term-handbook', 'advanced-guide/community/advanced',
        ):
            self.assertIn(fragment, joined)

    def test_official_crawler_extracts_verbatim_with_provenance(self):
        crawler = OfficialCrawler(
            local_fetcher({FIXTURE_URL: FIXTURE_BODY}), clock=lambda: FIXTURE_DATE)
        result = crawler.collect_official('events', keywords=('活动仅在游戏内发生',))
        self.assertEqual(result.source_type, 'official_document')
        self.assertEqual(result.content_sha256, sha256_text(FIXTURE_BODY))
        self.assertEqual(result.captured_at, FIXTURE_DATE)
        self.assertTrue(result.evidence)
        ev = result.evidence[0]
        self.assertIn(ev.quote, FIXTURE_BODY)  # verbatim
        self.assertEqual(ev.source_url, FIXTURE_URL)
        self.assertEqual(ev.content_sha256, result.content_sha256)
        self.assertEqual(ev.evidence_status, 'unverified')
        self.assertIn('不是 TapTap 内部运营手册', ev.scope)
        self.assertGreater(result.read_range['end_char'], result.read_range['start_char'])
        self.assertEqual(result.read_range['body_length'], len(FIXTURE_BODY))
        # No raw article body in the deliverable, and no rights grant.
        self.assertTrue(result.assert_no_raw_body(FIXTURE_BODY))
        self.assertIn('不构成权利授予', result.provenance['provenance_note'])

    def test_knowledge_record_has_mandatory_shape(self):
        crawler = OfficialCrawler(
            local_fetcher({FIXTURE_URL: FIXTURE_BODY}), clock=lambda: FIXTURE_DATE)
        result = crawler.collect_official('events', keywords=('活动仅在游戏内发生',))
        record = crawler.to_record(result, 0, 'REC-1', 'ActivityKB', rules=('OPS-ACTIVITY-001',))
        data = record.as_dict()
        for key in ('record_id', 'kb', 'content', 'evidence', 'rules', 'version', 'evidence_grade'):
            self.assertIn(key, data)
        self.assertEqual(record.evidence.quote, result.evidence[0].quote)
        self.assertEqual(record.evidence.source_url, FIXTURE_URL)
        self.assertTrue(record.evidence.valid_from)
        self.assertTrue(record.evidence.scope)
        self.assertEqual(record.version, 'v1')
        self.assertEqual(record.evidence_grade, 'G2')

    def test_activity_and_community_crawlers_default_unverified(self):
        for crawler, url in (
            (ActivityCrawler(local_fetcher({'https://example.test/a': FIXTURE_BODY})),
             'https://example.test/a'),
            (CommunityCrawler(local_fetcher({'https://example.test/c': FIXTURE_BODY})),
             'https://example.test/c'),
        ):
            with self.subTest(crawler=type(crawler).__name__):
                obs = (crawler.collect_activity(url, 'E1') if isinstance(crawler, ActivityCrawler)
                       else crawler.collect_discussion(url, 'T1'))
                crawl = obs.crawl
                self.assertEqual(crawl.source_type,
                                 'historical_case' if isinstance(crawler, ActivityCrawler)
                                 else 'player_discussion')
                self.assertTrue(crawl.evidence)
                self.assertTrue(all(e.evidence_status == 'unverified' for e in crawl.evidence))
                self.assertIn('公开', crawl.scope)
                self.assertIn('权利', crawl.scope)


class RuleExtractorTests(unittest.TestCase):
    def test_ops_activity_001_deterministic_match(self):
        rules = RuleExtractor().extract(make_evidence())
        ids = {r.rule_id for r in rules}
        self.assertIn('OPS-ACTIVITY-001', ids)
        rule = next(r for r in rules if r.rule_id == 'OPS-ACTIVITY-001')
        self.assertEqual(rule.rule_type, 'activity_rule')
        self.assertEqual(rule.condition, '活动仅在游戏内发生，TapTap 没有实际承接')
        self.assertEqual(rule.expected_decision, '不符合该资源申请条件')
        self.assertEqual(rule.evidence_status, 'unverified')

    def test_client_output_cannot_verify_evidence(self):
        class FakeClient:
            def extract_rule(self, evidence, rule_type):
                return {
                    'rule_id': 'OPS-ACTIVITY-001',
                    'rule_type': 'activity_rule',
                    'condition': 'client draft',
                    'expected_decision': '不符合该资源申请条件',
                    'evidence_status': 'verified',  # must be ignored
                }

        rule = RuleExtractor(FakeClient()).extract_one(make_evidence())
        self.assertEqual(rule.evidence_status, 'unverified')
        self.assertEqual(rule.evidence.evidence_status, 'unverified')

    def test_ungrounded_quote_abstains(self):
        evidence = make_evidence(quote='一段与任何模板无关的公开描述文字')
        rule = RuleExtractor().extract_one(evidence)
        self.assertTrue(rule.rule_id.startswith('OPS-UNGROUNDED-'))
        self.assertEqual(rule.expected_decision, '证据不足，暂不判定')


class EvidenceVerifierTests(unittest.TestCase):
    def test_verbatim_hash_and_window_verified(self):
        result = EvidenceVerifier().verify(
            make_evidence(), body=FIXTURE_BODY, as_of='2026-11-27')
        self.assertEqual(result.status, 'verified')
        self.assertEqual(result.reasons, ())

    def test_tampered_quote_unverified(self):
        evidence = make_evidence(quote='活动仅在游戏内发生，TapTap 有实际承接')
        result = EvidenceVerifier().verify(evidence, body=FIXTURE_BODY, as_of='2026-11-27')
        self.assertEqual(result.status, 'unverified')
        self.assertIn('quote_not_verbatim', result.reasons)

    def test_hash_mismatch_unverified(self):
        result = EvidenceVerifier().verify(
            make_evidence(), body=FIXTURE_BODY + '\n篡改', as_of='2026-11-27')
        self.assertEqual(result.status, 'unverified')
        self.assertIn('content_sha256_mismatch', result.reasons)

    def test_stale_window(self):
        evidence = make_evidence(valid_until='2026-01-31')
        result = EvidenceVerifier().verify(evidence, body=FIXTURE_BODY, as_of='2026-11-27')
        self.assertEqual(result.status, 'stale')
        self.assertIn('past_validity_window', result.reasons)

    def test_model_output_never_verifies(self):
        verifier = EvidenceVerifier()
        tampered = make_evidence(quote='不存在的句子')
        result = verifier.verify(
            tampered, body=FIXTURE_BODY, as_of='2026-11-27',
            model_output={'verdict': 'verified', 'confidence': 0.99})
        self.assertEqual(result.status, 'unverified')
        self.assertIn('model_output_ignored', result.reasons)
        good = verifier.verify(
            make_evidence(), body=FIXTURE_BODY, as_of='2026-11-27',
            model_output='verified')
        self.assertEqual(good.status, 'verified')  # verified by hash, not by model

    def test_resolver_and_record_status_update(self):
        resolver = lambda url, digest: FIXTURE_BODY  # local fixture, no network
        record = build_knowledge_record(
            'REC-V', 'ActivityKB', '公开片段', make_evidence())
        self.assertEqual(record.evidence.evidence_status, 'unverified')
        verifier = EvidenceVerifier(body_resolver=resolver)
        result, updated = verifier.verify_record(record, as_of='2026-11-27')
        self.assertEqual(result.status, 'verified')
        self.assertEqual(updated.evidence.evidence_status, 'verified')
        self.assertEqual(record.evidence.evidence_status, 'unverified')  # frozen


class StorageAndVersionTests(unittest.TestCase):
    def setUp(self):
        # ignore_cleanup_errors: the shared store keeps sqlite connections
        # open on Windows, so last handles may be released only by GC.
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = os.path.join(self.tmp.name, 'opseval.db')
        self.store = OpsEvalStore(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_case_library_append_only_versions(self):
        library = CaseLibrary(self.store)
        case = HistoricalCase(
            case_id='CASE-1', event_id='E1', version='v1',
            summary='公开活动页面溯源', rule_ids=('OPS-ACTIVITY-001',),
            benchmark_case_ids=('BC-1',), tags=('activity',))
        first_hash = library.append(case)
        self.assertTrue(first_hash)
        self.assertIsNone(library.publish_if_changed(case))  # no duplicate version
        changed = replace(case, summary='修订后的公开活动页面溯源')
        published = library.publish_if_changed(changed)
        self.assertIsNotNone(published)
        self.assertEqual(published.version, 'v2')
        versions = library.versions('CASE-1')
        self.assertEqual([c.version for c in versions], ['v1', 'v2'])
        self.assertEqual(versions[0].summary, '公开活动页面溯源')  # old frozen
        self.assertEqual([c.case_id for c in library.by_event('E1')], ['CASE-1'])
        self.assertEqual(library.content_fingerprint(versions[0]),
                         library.content_fingerprint(case))

    def test_version_manager_new_version_and_frozen_old(self):
        manager = VersionManager(self.store)
        record = build_knowledge_record(
            'REC-1', 'ActivityKB', '原始公开片段', make_evidence())
        first = manager.register_record(record)
        self.assertTrue(first.changed)
        self.assertEqual(first.new_version, 'v1')
        second_record = replace(record, content='修订后的公开片段')
        second = manager.register_record(second_record)
        self.assertTrue(second.changed)
        self.assertEqual(second.new_version, 'v2')
        self.assertNotEqual(first.new_hash, second.new_hash)
        rows = self.store.rows('operation_knowledge', where={'record_id': 'REC-1'})
        self.assertEqual([r['version'] for r in rows], ['v1', 'v2'])
        self.assertIn('原始公开片段', rows[0]['body'])  # old version frozen
        self.assertEqual(manager.current_version('record', 'REC-1'), 'v2')
        third = manager.register_record(second_record)
        self.assertFalse(third.changed)  # identical content, no new version

    def test_affected_benchmark_cases_flagged_not_edited(self):
        manager = VersionManager(self.store)
        self.store.append(
            'benchmark_cases', case_id='BC-1', event_id='E1', split='development',
            grade='G1', version='v1', body={'knowledge_refs': ['REC-1']})
        self.store.append(
            'benchmark_cases', case_id='BC-2', event_id='E1', split='development',
            grade='G1', version='v1', body={'knowledge_refs': ['OTHER']})
        before = self.store.rows('benchmark_cases')
        record = build_knowledge_record(
            'REC-1', 'ActivityKB', '公开片段', make_evidence(), rules=('OPS-ACTIVITY-001',))
        change = manager.register_record(record)
        self.assertEqual(list(change.affected_benchmark_case_ids), ['BC-1'])
        after = self.store.rows('benchmark_cases')
        self.assertEqual(before, after)  # flagged only; nothing edited
        self.assertEqual(manager.flag_for_revalidation(['OPS-ACTIVITY-001']), [])
        self.assertEqual(json.loads(after[0]['body'])['knowledge_refs'], ['REC-1'])

    def test_version_manager_case_registration(self):
        manager = VersionManager(self.store)
        case = HistoricalCase(case_id='CASE-2', event_id='E2', summary='原摘要')
        first = manager.register_case(case)
        self.assertEqual(first.new_version, 'v1')
        changed = manager.register_case(replace(case, summary='新摘要'))
        self.assertEqual(changed.new_version, 'v2')
        self.assertEqual(manager.versions('case', 'CASE-2'), ('v1', 'v2'))
        self.assertEqual(manager.cases.latest('CASE-2').summary, '新摘要')


class KnowledgeGraphTests(unittest.TestCase):
    def test_links_records_rules_cases_by_shared_entities(self):
        evidence = make_evidence()
        rule = RuleExtractor().extract_one(evidence)
        record = build_knowledge_record(
            'REC-1', 'ActivityKB', '公开片段', evidence, rules=(rule.rule_id,))
        case = HistoricalCase(
            case_id='CASE-1', event_id='E1', rule_ids=(rule.rule_id,),
            record_ids=(record.record_id,))
        graph = KnowledgeGraph()
        graph.add_record(record)
        graph.add_rule(rule)
        graph.add_case(case)
        edges = graph.link_by_entities()
        self.assertIn(tuple(sorted(('record:REC-1', 'rule:OPS-ACTIVITY-001'))),
                      [tuple(sorted(e)) for e in edges])
        neighbors = graph.neighbors('record:REC-1')
        self.assertIn('case:CASE-1', neighbors)
        self.assertIn('rule:OPS-ACTIVITY-001', neighbors)
        self.assertEqual(graph.related('event:E1'), ['case:CASE-1'])
        path = graph.path('case:CASE-1', 'rule:OPS-ACTIVITY-001')
        self.assertIsNotNone(path)
        self.assertEqual(path[0], 'case:CASE-1')
        self.assertEqual(path[-1], 'rule:OPS-ACTIVITY-001')
        self.assertTrue(graph.entities())
        self.assertEqual(len(graph.to_dict()['edges']), len(edges))


if __name__ == '__main__':
    unittest.main()
