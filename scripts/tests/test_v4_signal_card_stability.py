"""Temporal signal-card stability workflow tests."""
from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from scripts.tests.test_v4_signal_card import observation
from scripts.v4_signal_card_stability import REQUIRED_MECHANICAL_CHECK_IDS, compare_and_refresh


class SignalCardStabilityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='v4-signal-stability-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.previous = self.root / 'previous'
        self.current = self.root / 'current'
        self.previous.mkdir()
        self.current.mkdir()
        self.frozen = self.root / 'frozen.json'
        self.development = self.root / 'development.json'
        self.development.write_text(json.dumps({'events': [{'event_id': 'dev',
                                                            'url': 'https://example.com/dev'}]}),
                                    encoding='utf-8')
        self.old_holdout = self.root / 'old-holdout.json'
        self.old_holdout.write_text(json.dumps({'events': [{'event_id': 'old',
                                                            'url': 'https://example.com/old'}]}),
                                    encoding='utf-8')
        self.frozen.write_text(json.dumps({
            'events': [observation()['event']],
            'excluded_manifests': [str(self.development), str(self.old_holdout)],
        }), encoding='utf-8')

    def _report(self, *, event_id: str = 'short_dev_post', drifted: bool = False,
                previous: bool = False) -> dict:
        report = observation(event_id=event_id)
        report['delivered'] = True
        report['baseline_ready'] = True
        report['mechanical_checks'] = [{'id': check_id, 'passed': True}
                                       for check_id in sorted(REQUIRED_MECHANICAL_CHECK_IDS)]
        report['article']['fetched_at'] = ('2026-11-25T11:00:00+08:00' if previous
                                          else '2026-11-26T12:00:00+08:00')
        report['runs']['article_legacy'] = {
            'egress': [{'host': 'www.taptap.cn', 'decision': 'allowed'}],
            'trace': {'status': 'succeeded', 'cost': {'units': 11}},
        }
        report['exclusion_checks'] = [
            {'path': str(self.development), 'checked': True,
             'sha256': hashlib.sha256(self.development.read_bytes()).hexdigest(),
             'id_overlap': [], 'url_overlap': []},
            {'path': str(self.old_holdout), 'checked': True,
             'sha256': hashlib.sha256(self.old_holdout.read_bytes()).hexdigest(),
             'id_overlap': [], 'url_overlap': []},
        ]
        if drifted:
            version = 'sha256:' + 'b' * 64
            report['article']['body'] = '作者原话\n11/2 次播放'
            report['article']['page_version'] = version
            report['article_captures'][0]['page_version'] = version
            trace = report['runs']['article_adaptive']['trace']
            trace['page_versions'] = [version]
            trace['evidence'][0]['page_version'] = version
            trace['evidence'][0]['text'] = report['article']['body']
        return report

    def _write(self, folder: Path, report: dict) -> None:
        (folder / f"{report['event']['event_id']}-observation.json").write_text(
            json.dumps(report, ensure_ascii=False), encoding='utf-8')

    def test_content_drift_refreshes_local_card_without_approval(self):
        self._write(self.previous, self._report(previous=True))
        self._write(self.current, self._report(drifted=True))
        delivery_root = self.root / 'deliveries'
        result = compare_and_refresh(
            self.previous, self.current, self.root / 'out',
            frozen_events=self.frozen, development_events=self.development,
            delivery_root=delivery_root)
        self.assertEqual(result['status'], 'completed_with_drift')
        self.assertEqual(result['content_drift_events'], 1)
        self.assertEqual(result['quote_changed_events'], 0)
        self.assertEqual(result['local_cards_refreshed'], 1)
        package_path = delivery_root / 'signal_short_dev_post' / 'delivery.json'
        package = json.loads(package_path.read_text(encoding='utf-8'))
        self.assertEqual(package['review']['status'], 'needs_review')
        self.assertEqual(package['signal_card']['quote'], '作者原话')
        self.assertEqual(package['signal_card']['page_version'], 'sha256:' + 'b' * 64)

    def test_stable_card_is_not_rewritten_when_another_event_drifts(self):
        stable_old = self._report(event_id='stable_post', previous=True)
        drift_old = self._report(event_id='drift_post', previous=True)
        stable_new = self._report(event_id='stable_post')
        drift_new = self._report(event_id='drift_post', drifted=True)
        self.frozen.write_text(json.dumps({
            'events': [stable_old['event'], drift_old['event']],
            'excluded_manifests': [str(self.development), str(self.old_holdout)],
        }), encoding='utf-8')
        for report in (stable_old, drift_old):
            self._write(self.previous, report)
        for report in (stable_new, drift_new):
            self._write(self.current, report)
        delivery_root = self.root / 'deliveries'
        stable_path = delivery_root / 'signal_stable_post' / 'delivery.json'
        stable_path.parent.mkdir(parents=True)
        sentinel = '{"review":{"status":"needs_review"},"signal_card":{"page_version":"sentinel"}}'
        stable_path.write_text(sentinel, encoding='utf-8')
        result = compare_and_refresh(
            self.previous, self.current, self.root / 'out',
            frozen_events=self.frozen, development_events=self.development,
            delivery_root=delivery_root)
        self.assertEqual(result['stable_events'], 1)
        self.assertEqual(result['content_drift_events'], 1)
        self.assertEqual(result['local_cards_refreshed'], 1)
        self.assertEqual(stable_path.read_text(encoding='utf-8'), sentinel)
        self.assertTrue((delivery_root / 'signal_drift_post' / 'delivery.json').is_file())

    def test_failed_recheck_does_not_refresh_local_card(self):
        self._write(self.previous, self._report(previous=True))
        failed = self._report(drifted=True)
        failed['errors'] = ['article_adaptive: failed']
        self._write(self.current, failed)
        delivery_root = self.root / 'deliveries'
        result = compare_and_refresh(
            self.previous, self.current, self.root / 'out',
            frozen_events=self.frozen, development_events=self.development,
            delivery_root=delivery_root)
        self.assertEqual(result['status'], 'failed_inactive')
        self.assertEqual(result['local_cards_refreshed'], 0)
        self.assertFalse((delivery_root / 'signal_short_dev_post').exists())
        self.assertEqual(result['signal_cards_built'], 1)
        self.assertEqual(result['failures'], [])

    def test_contradictory_delivered_status_blocks_refresh(self):
        self._write(self.previous, self._report(previous=True))
        current = self._report(drifted=True)
        current['delivered'] = False
        self._write(self.current, current)
        delivery_root = self.root / 'deliveries'
        result = compare_and_refresh(
            self.previous, self.current, self.root / 'out',
            frozen_events=self.frozen, development_events=self.development,
            delivery_root=delivery_root)
        self.assertEqual(result['status'], 'failed_inactive')
        self.assertEqual(result['failed_events'], 1)
        self.assertEqual(result['local_cards_refreshed'], 0)
        self.assertEqual(result['events'][0]['current_status_contradictions'],
                         ['delivered_not_true'])
        self.assertFalse((delivery_root / 'signal_short_dev_post').exists())

    def test_failed_mechanical_check_blocks_refresh(self):
        self._write(self.previous, self._report(previous=True))
        current = self._report(drifted=True)
        current['mechanical_checks'][0]['passed'] = False
        self._write(self.current, current)
        result = compare_and_refresh(
            self.previous, self.current, self.root / 'out',
            frozen_events=self.frozen, development_events=self.development,
            delivery_root=self.root / 'deliveries')
        self.assertEqual(result['status'], 'failed_inactive')
        self.assertEqual(result['local_cards_refreshed'], 0)
        self.assertIn('mechanical_checks_failed',
                      result['events'][0]['current_status_contradictions'])

    def test_incomplete_mechanical_checks_and_verified_legacy_evidence_block(self):
        self._write(self.previous, self._report(previous=True))
        current = self._report(drifted=True)
        current['mechanical_checks'] = [{'id': 'synthetic', 'passed': True}]
        current['runs']['article_legacy']['trace']['evidence'] = [{'verified': True}]
        self._write(self.current, current)
        result = compare_and_refresh(
            self.previous, self.current, self.root / 'out',
            frozen_events=self.frozen, development_events=self.development,
            delivery_root=self.root / 'deliveries')
        self.assertEqual(result['status'], 'failed_inactive')
        self.assertEqual(result['local_cards_refreshed'], 0)
        self.assertIn('mechanical_checks_failed',
                      result['events'][0]['current_status_contradictions'])

    def test_inverted_observation_time_blocks_refresh(self):
        self._write(self.previous, self._report(previous=True))
        current = self._report(drifted=True)
        current['article']['fetched_at'] = '2020-01-01T00:00:00+08:00'
        self._write(self.current, current)
        result = compare_and_refresh(
            self.previous, self.current, self.root / 'out',
            frozen_events=self.frozen, development_events=self.development,
            delivery_root=self.root / 'deliveries')
        self.assertEqual(result['status'], 'failed_inactive')
        self.assertEqual(result['local_cards_refreshed'], 0)
        self.assertIn('observed_at_not_after_previous',
                      result['events'][0]['current_status_contradictions'])

    def test_missing_cost_is_not_silently_zero(self):
        self._write(self.previous, self._report(previous=True))
        current = self._report(drifted=True)
        current['runs']['article_adaptive']['trace']['cost']['units'] = None
        self._write(self.current, current)
        result = compare_and_refresh(
            self.previous, self.current, self.root / 'out',
            frozen_events=self.frozen, development_events=self.development,
            delivery_root=self.root / 'deliveries')
        self.assertEqual(result['status'], 'failed_inactive')
        self.assertFalse(result['current_cost_complete'])
        self.assertIsNone(result['events'][0]['current_adaptive_units'])
        self.assertEqual(result['local_cards_refreshed'], 0)

    def test_long_body_diff_is_marked_as_truncated(self):
        self._write(self.previous, self._report(previous=True))
        current = self._report(drifted=True)
        current['article']['body'] = '作者原话\n' + '\n'.join(f'new-{i}' for i in range(100))
        current['runs']['article_adaptive']['trace']['evidence'][0]['text'] = current['article']['body']
        self._write(self.current, current)
        result = compare_and_refresh(
            self.previous, self.current, self.root / 'out',
            frozen_events=self.frozen, development_events=self.development)
        self.assertTrue(result['events'][0]['body_diff_truncated'])
        self.assertIn('diff truncated', result['events'][0]['body_diff'][-1])

    def test_stability_output_does_not_overwrite_acquisition_summary(self):
        self._write(self.previous, self._report(previous=True))
        self._write(self.current, self._report())
        sentinel = '{"schema":"acquisition-summary","events":[]}'
        (self.current / 'summary.json').write_text(sentinel, encoding='utf-8')
        out = self.root / 'out'
        compare_and_refresh(self.previous, self.current, out,
                            frozen_events=self.frozen,
                            development_events=self.development)
        self.assertEqual((self.current / 'summary.json').read_text(encoding='utf-8'), sentinel)
        self.assertTrue((out / 'stability-summary.json').is_file())

    def test_recorded_exclusion_hash_mismatch_is_rejected(self):
        self._write(self.previous, self._report(previous=True))
        current = self._report()
        current['exclusion_checks'][0]['sha256'] = '0' * 64
        self._write(self.current, current)
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            compare_and_refresh(self.previous, self.current, self.root / 'out',
                                frozen_events=self.frozen,
                                development_events=self.development)

    def test_fabricated_exclusion_result_is_rejected(self):
        self._write(self.previous, self._report(previous=True))
        current = self._report()
        current['exclusion_checks'][0]['checked'] = False
        current['exclusion_checks'][0]['id_overlap'] = ['fabricated']
        self._write(self.current, current)
        with self.assertRaisesRegex(ValueError, '检查结果无效'):
            compare_and_refresh(self.previous, self.current, self.root / 'out',
                                frozen_events=self.frozen,
                                development_events=self.development)

    def test_failed_trace_is_retained_without_refresh(self):
        self._write(self.previous, self._report(previous=True))
        failed = self._report(drifted=True)
        failed['runs']['article_adaptive']['trace']['status'] = 'failed'
        self._write(self.current, failed)
        delivery_root = self.root / 'deliveries'
        result = compare_and_refresh(
            self.previous, self.current, self.root / 'out',
            frozen_events=self.frozen, development_events=self.development,
            delivery_root=delivery_root)
        self.assertEqual(result['status'], 'failed_inactive')
        self.assertEqual(result['local_cards_refreshed'], 0)
        self.assertEqual(result['failed_events'], 1)
        self.assertFalse((delivery_root / 'signal_short_dev_post').exists())
        self.assertTrue(result['failures'])


if __name__ == '__main__':
    unittest.main()
