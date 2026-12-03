"""Signal-card candidate tests: exact quotes, local-only review, no fact pack."""
from __future__ import annotations

import copy
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from context.delivery import render_html
from context.delivery_review import _content_hash, record_review
from scripts.v4_signal_card import (
    _frozen_set_check, _merge_local_cards, build_signal_card, evaluate_directory, main,
)


def observation(event_id: str = 'short_dev_post') -> dict:
    url = f'https://www.taptap.cn/moment/{event_id}'
    version = 'sha256:' + 'a' * 64
    return {
        'schema': 'v4-short-post-observation-v0.1',
        'event': {'event_id': event_id, 'url': url, 'title': '合成短帖',
                  'source': 'TapTap 公开社区帖子', 'published_at': '2026-11-25T10:00:00+08:00',
                  'allowed_hosts': ['www.taptap.cn']},
        'article': {'url': url, 'title': '合成短帖', 'body': '作者原话\n页面元数据',
                    'fetched_at': '2026-11-25T11:00:00+08:00', 'page_version': version},
        'comments': None,
        'article_captures': [{'capture_id': 'capture_a', 'page_version': version,
                              'source_url': url, 'verified': False,
                              'at': '2026-11-25T11:00:00+08:00'}],
        'runs': {'article_adaptive': {
            'executed': True,
            'egress': [{'host': 'www.taptap.cn', 'decision': 'allowed'}],
            'trace': {'status': 'succeeded', 'policy': 'adaptive',
                      'page_versions': [version], 'cost': {'units': 2},
                      'steps': 1, 'stop_reason': 'objectives_covered', 'gap': None,
                      'evidence': [{'capture_id': 'capture_a', 'page_version': version,
                                    'source_url': url, 'text': '作者原话\n页面元数据',
                                    'verified': False}]},
        }},
    }


class SignalCardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='v4-signal-card-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.holdout = self.root / 'holdout.json'
        self.holdout.write_text(json.dumps({'events': [{'event_id': 'other',
                                                        'url': 'https://example.com/other'}]}),
                                encoding='utf-8')
        self.old_holdout = self.root / 'old-holdout.json'
        self.old_holdout.write_text(json.dumps({'events': [{'event_id': 'older',
                                                            'url': 'https://example.com/older'}]}),
                                    encoding='utf-8')
        self.frozen_holdout = self.root / 'frozen-holdout.json'
        self.frozen_holdout.write_text(json.dumps({
            'events': [observation()['event']],
            'excluded_manifests': [str(self.holdout), str(self.old_holdout)],
        }), encoding='utf-8')

    def test_frozen_check_rejects_swapped_urls_and_changed_allowlist(self):
        first, second = observation('first'), observation('second')
        frozen = self.root / 'swapped.json'
        frozen.write_text(json.dumps({'events': [
            {'event_id': 'first', 'url': second['event']['url']},
            {'event_id': 'second', 'url': first['event']['url']},
        ]}), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'url'):
            _frozen_set_check([first, second], frozen, required=True)
        frozen.write_text(json.dumps({'events': [
            {'event_id': 'first', 'url': first['event']['url'],
             'allowed_hosts': ['evil.example']},
            {'event_id': 'second', 'url': second['event']['url']},
        ]}), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'allowed_hosts'):
            _frozen_set_check([first, second], frozen, required=True)

    def test_multi_card_merge_rolls_back_on_write_failure(self):
        cards = [build_signal_card(observation(event_id), holdout_events=self.holdout)
                 for event_id in ('one', 'two', 'three')]
        delivery_root = self.root / 'deliveries'
        self.assertEqual(_merge_local_cards(cards, delivery_root), 3)
        paths = [delivery_root / 'index.json']
        for event_id in ('one', 'two', 'three'):
            paths.extend([delivery_root / f'signal_{event_id}' / 'delivery.json',
                          delivery_root / f'signal_{event_id}' / 'preview.html'])
        before = {path: path.read_bytes() for path in paths}
        updated = copy.deepcopy(cards)
        for card in updated:
            card['signal_card']['page_version'] = 'sha256:' + 'b' * 64
        import scripts.v4_signal_card as module
        original = module.atomic_write_json
        calls = {'count': 0}

        def fail_third(path, value):
            calls['count'] += 1
            if calls['count'] == 3:
                raise OSError('synthetic disk failure')
            return original(path, value)

        with patch('scripts.v4_signal_card.atomic_write_json', side_effect=fail_third):
            with self.assertRaisesRegex(OSError, 'synthetic disk failure'):
                _merge_local_cards(updated, delivery_root)
        self.assertEqual({path: path.read_bytes() for path in paths}, before)

    def test_builds_exact_quote_without_fact_pack(self):
        card = build_signal_card(observation(), holdout_events=self.holdout)
        self.assertEqual(card['delivery_kind'], 'signal_card')
        self.assertEqual(card['signal_card']['quote'], '作者原话')
        self.assertEqual(card['event']['title'], '作者原话')
        self.assertIsNone(card['intelligence'])
        self.assertIsNone(card['material'])
        self.assertIsNone(card['growth_creative'])
        self.assertTrue(card['checks']['passed'])
        self.assertEqual(card['review']['status'], 'needs_review')
        self.assertEqual(card['checks']['unsupported_numeric_count'], 0)

    def test_comments_or_verified_capture_block_card(self):
        report = observation()
        report['comments'] = {'body': '评论'}
        with self.assertRaisesRegex(ValueError, 'comments_not_used'):
            build_signal_card(report, holdout_events=self.holdout)
        report = observation()
        report['article_captures'][0]['verified'] = True
        with self.assertRaisesRegex(ValueError, 'evidence_unverified'):
            build_signal_card(report, holdout_events=self.holdout)

    def test_quote_must_match_bound_trace_evidence(self):
        report = observation()
        report['article']['body'] = '伪造原话\n页面元数据'
        with self.assertRaisesRegex(ValueError, 'trace_evidence_bound'):
            build_signal_card(report, holdout_events=self.holdout)
        report = observation()
        report['article']['body'] = ' 作者原话\n页面元数据'
        with self.assertRaisesRegex(ValueError, 'trace_evidence_bound'):
            build_signal_card(report, holdout_events=self.holdout)
        report = observation()
        report['article']['body'] = '   \n页面元数据'
        report['runs']['article_adaptive']['trace']['evidence'][0]['text'] = report['article']['body']
        with self.assertRaisesRegex(ValueError, 'quote_has_visible_text'):
            build_signal_card(report, holdout_events=self.holdout)

    def test_unsafe_source_or_missing_capture_id_block_card(self):
        report = observation()
        report['event']['url'] = 'http://www.taptap.cn/moment/short_dev_post'
        report['article']['url'] = report['event']['url']
        report['article_captures'][0]['source_url'] = report['event']['url']
        with self.assertRaisesRegex(ValueError, 'public_https_source'):
            build_signal_card(report, holdout_events=self.holdout)
        report = observation()
        report['article_captures'][0]['capture_id'] = ''
        with self.assertRaisesRegex(ValueError, 'capture_id_present'):
            build_signal_card(report, holdout_events=self.holdout)

    def test_holdout_id_and_url_overlap_are_rejected(self):
        for item in ({'event_id': 'short_dev_post'},
                     {'event_id': 'other', 'url': observation()['event']['url']},
                     {'event_id': 'other',
                      'url': 'https://WWW.TAPTAP.CN:443/moment/short_dev_post/#fragment'}):
            self.holdout.write_text(json.dumps({'events': [item]}), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '重叠'):
                build_signal_card(observation(), holdout_events=self.holdout)

    def test_observed_timestamp_does_not_change_review_hash(self):
        card = build_signal_card(observation(), holdout_events=self.holdout)
        changed = copy.deepcopy(card)
        changed['signal_card']['observed_at'] = '2026-11-26T11:00:00+08:00'
        changed['evidence']['fetched_at'] = '2026-11-26T11:00:00+08:00'
        changed['evidence']['acquisition']['evidence'][0]['at'] = '2026-11-26T11:00:00+08:00'
        self.assertEqual(_content_hash(card), _content_hash(changed))
        changed['signal_card']['quote'] = '改写原话'
        self.assertNotEqual(_content_hash(card), _content_hash(changed))
        changed = copy.deepcopy(card)
        changed['delivery_kind'] = 'three_type'
        self.assertNotEqual(_content_hash(card), _content_hash(changed))

    def test_evaluate_and_merge_local_cards(self):
        source = self.root / 'observations'
        source.mkdir()
        (source / 'short_dev_post-observation.json').write_text(
            json.dumps(observation(), ensure_ascii=False), encoding='utf-8')
        out = self.root / 'evaluation'
        delivery_root = self.root / 'deliveries'
        result = evaluate_directory(source, out, holdout_events=self.holdout,
                                    delivery_root=delivery_root)
        self.assertEqual(result['status'], 'passed_local_review_only')
        self.assertEqual(result['signal_cards_merged_local'], 1)
        self.assertEqual(result['business_fact_packs'], 0)
        package = json.loads((delivery_root / 'signal_short_dev_post' / 'delivery.json')
                             .read_text(encoding='utf-8'))
        self.assertEqual(package['review']['status'], 'needs_review')
        index = json.loads((delivery_root / 'index.json').read_text(encoding='utf-8'))
        self.assertEqual(index['deliveries'][0]['kind'], 'signal_card')

    def test_failed_holdout_counts_all_quotes_and_stays_inactive(self):
        source = self.root / 'observations'
        source.mkdir()
        report = observation()
        report['runs']['article_adaptive']['trace']['status'] = 'failed'
        report['runs']['article_adaptive']['trace']['cost'] = {'units': 3}
        report['runs']['article_legacy'] = {
            'trace': {'status': 'failed', 'cost': {'units': 5}}}
        report['exclusion_checks'] = [
            {'path': str(self.holdout), 'checked': True,
             'sha256': hashlib.sha256(self.holdout.read_bytes()).hexdigest(),
             'id_overlap': [], 'url_overlap': []},
            {'path': str(self.old_holdout), 'checked': True,
             'sha256': hashlib.sha256(self.old_holdout.read_bytes()).hexdigest(),
             'id_overlap': [], 'url_overlap': []},
        ]
        (source / 'short_dev_post-observation.json').write_text(
            json.dumps(report, ensure_ascii=False), encoding='utf-8')
        evaluation = self.root / 'evaluation'
        evaluation.mkdir()
        (evaluation / 'summary.json').write_text('{"acquisition":"kept"}', encoding='utf-8')
        result = evaluate_directory(source, evaluation,
                                    holdout_events=self.holdout, dataset_role='holdout',
                                    frozen_events=self.frozen_holdout)
        self.assertEqual(json.loads((evaluation / 'summary.json').read_text(encoding='utf-8')),
                         {'acquisition': 'kept'})
        self.assertEqual(result['dataset_role'], 'holdout')
        self.assertEqual(result['frozen_holdout_events'], 1)
        self.assertEqual(result['quote_total'], 1)
        self.assertEqual(result['quote_supported'], 0)
        self.assertEqual(result['article_adaptive_units'], 3)
        self.assertEqual(result['article_legacy_units'], 5)
        self.assertEqual(result['baseline_failures'], ['short_dev_post'])
        self.assertTrue(result['frozen_set_check']['checked'])
        self.assertEqual(len(result['frozen_set_check']['sha256']), 64)
        self.assertEqual(result['acceptance_thresholds']['signal_cards_built_rate'], 1.0)
        self.assertEqual(result['status'], 'failed_inactive')

    def test_holdout_legacy_failure_blocks_pass_even_with_valid_card(self):
        source = self.root / 'observations'
        source.mkdir()
        report = observation()
        report['runs']['article_legacy'] = {
            'trace': {'status': 'failed', 'cost': {'units': 11}}}
        report['exclusion_checks'] = [
            {'path': str(self.holdout), 'checked': True,
             'sha256': hashlib.sha256(self.holdout.read_bytes()).hexdigest(),
             'id_overlap': [], 'url_overlap': []},
            {'path': str(self.old_holdout), 'checked': True,
             'sha256': hashlib.sha256(self.old_holdout.read_bytes()).hexdigest(),
             'id_overlap': [], 'url_overlap': []},
        ]
        (source / 'short_dev_post-observation.json').write_text(
            json.dumps(report, ensure_ascii=False), encoding='utf-8')
        result = evaluate_directory(source, self.root / 'evaluation',
                                    holdout_events=self.holdout, dataset_role='holdout',
                                    frozen_events=self.frozen_holdout)
        self.assertEqual(result['signal_cards_built'], 1)
        self.assertEqual(result['baseline_failures'], ['short_dev_post'])
        self.assertEqual(result['status'], 'failed_inactive')

    def test_holdout_rejects_contradictory_baseline_ready(self):
        source = self.root / 'observations'
        source.mkdir()
        report = observation()
        report['runs']['article_legacy'] = {
            'trace': {'status': 'failed', 'cost': {'units': 11}}}
        report['baseline_ready'] = True
        report['exclusion_checks'] = [
            {'path': str(self.holdout), 'checked': True,
             'sha256': hashlib.sha256(self.holdout.read_bytes()).hexdigest(),
             'id_overlap': [], 'url_overlap': []},
            {'path': str(self.old_holdout), 'checked': True,
             'sha256': hashlib.sha256(self.old_holdout.read_bytes()).hexdigest(),
             'id_overlap': [], 'url_overlap': []},
        ]
        (source / 'short_dev_post-observation.json').write_text(
            json.dumps(report, ensure_ascii=False), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'baseline_ready'):
            evaluate_directory(source, self.root / 'evaluation',
                               holdout_events=self.holdout, dataset_role='holdout',
                               frozen_events=self.frozen_holdout)

    def test_holdout_rejects_inconsistent_exclusion_checks(self):
        source = self.root / 'observations'
        source.mkdir()
        first = observation()
        first['exclusion_checks'] = [
            {'path': str(self.holdout), 'checked': True,
             'sha256': hashlib.sha256(self.holdout.read_bytes()).hexdigest(),
             'id_overlap': [], 'url_overlap': []},
            {'path': str(self.old_holdout), 'checked': True,
             'sha256': hashlib.sha256(self.old_holdout.read_bytes()).hexdigest(),
             'id_overlap': [], 'url_overlap': []},
        ]
        (source / 'first-observation.json').write_text(
            json.dumps(first, ensure_ascii=False), encoding='utf-8')
        (source / 'second-observation.json').write_text(
            json.dumps(observation('short_dev_post2'), ensure_ascii=False), encoding='utf-8')
        frozen = self.root / 'frozen-two.json'
        frozen.write_text(json.dumps({
            'events': [first['event'], observation('short_dev_post2')['event']],
            'excluded_manifests': [str(self.holdout), str(self.old_holdout)],
        }), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, '不一致'):
            evaluate_directory(source, self.root / 'evaluation',
                               holdout_events=self.holdout, dataset_role='holdout',
                               frozen_events=frozen)

    def test_holdout_success_cli_exit_uses_frozen_events(self):
        result = {'signal_cards_built': 1, 'frozen_events': 1, 'baseline_ok': True,
                  'baseline_required_ok': True}
        with patch('scripts.v4_signal_card.evaluate_directory', return_value=result):
            code = main(['--observations', 'unused', '--out', 'unused',
                         '--dataset-role', 'holdout'])
        self.assertEqual(code, 0)

    def test_development_success_cli_allows_missing_legacy_baseline(self):
        result = {'signal_cards_built': 1, 'frozen_events': 1, 'baseline_ok': False,
                  'baseline_required_ok': True}
        with patch('scripts.v4_signal_card.evaluate_directory', return_value=result):
            code = main(['--observations', 'unused', '--out', 'unused'])
        self.assertEqual(code, 0)

    def test_unindexed_existing_delivery_path_is_not_overwritten(self):
        source = self.root / 'observations'
        source.mkdir()
        (source / 'short_dev_post-observation.json').write_text(
            json.dumps(observation(), ensure_ascii=False), encoding='utf-8')
        delivery_root = self.root / 'deliveries'
        blocked = delivery_root / 'signal_short_dev_post'
        blocked.mkdir(parents=True)
        (blocked / 'delivery.json').write_text(json.dumps({
            'delivery_kind': 'three_type', 'event': {'event_id': 'signal_short_dev_post'},
        }), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'delivery id collision'):
            evaluate_directory(source, self.root / 'evaluation',
                               holdout_events=self.holdout, delivery_root=delivery_root)
        self.assertEqual(json.loads((blocked / 'delivery.json').read_text(encoding='utf-8'))
                         ['delivery_kind'], 'three_type')

    def test_rerun_preserves_and_reports_existing_human_approval(self):
        source = self.root / 'observations'
        source.mkdir()
        (source / 'short_dev_post-observation.json').write_text(
            json.dumps(observation(), ensure_ascii=False), encoding='utf-8')
        out = self.root / 'evaluation'
        delivery_root = self.root / 'deliveries'
        evaluate_directory(source, out, holdout_events=self.holdout,
                           delivery_root=delivery_root)
        package_path = delivery_root / 'signal_short_dev_post' / 'delivery.json'
        value = json.loads(package_path.read_text(encoding='utf-8'))
        record_review(delivery_root, 'signal_short_dev_post', 'approved', 'reviewer',
                      '已核对原文', expected_hash=value['review']['content_hash'])
        result = evaluate_directory(source, out, holdout_events=self.holdout,
                                    delivery_root=delivery_root)
        self.assertEqual(result['human_approvals'], 1)
        self.assertEqual(result['events'][0]['review_status'], 'approved')
        evaluated_card = json.loads((out / 'cards' / 'signal_short_dev_post' / 'delivery.json')
                                    .read_text(encoding='utf-8'))
        self.assertEqual(evaluated_card['review']['status'], 'approved')

    def test_html_escapes_quote_and_states_boundary(self):
        report = observation()
        report['article']['body'] = '<script>alert(1)</script>\n元数据'
        report['runs']['article_adaptive']['trace']['evidence'][0]['text'] = report['article']['body']
        card = build_signal_card(report, holdout_events=self.holdout)
        page = render_html(card)
        self.assertIn('&lt;script&gt;', page)
        self.assertNotIn('<script>alert(1)</script>', page)
        self.assertIn('不是事件事实包', page)
        self.assertIn('未发布', page)


if __name__ == '__main__':
    unittest.main()
