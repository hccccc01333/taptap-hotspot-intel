"""Frozen signal-card holdout runner tests."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.v4_live_business_pilot import BusinessEvent
from scripts.v4_signal_card_holdout import (
    check_exclusions, check_manifest_exclusions, run_signal_holdout)


def event(event_id: str = 'holdout_a') -> BusinessEvent:
    return BusinessEvent(event_id, f'https://www.taptap.cn/moment/{event_id}', '标题',
                         'TapTap 公开社区帖子', '2026-11-25T10:00:00+08:00',
                         '提取主帖原话', ('www.taptap.cn',))


def run(policy: str, *, ok: bool = True) -> dict:
    version = 'sha256:' + ('a' if policy == 'adaptive' else 'b') * 64
    evidence = [{'capture_id': f'capture_{policy}', 'page_version': version,
                 'source_url': 'https://www.taptap.cn/moment/holdout_a',
                 'text': '作者原话\n元数据', 'verified': False, 'at': '2026-11-25T11:00:00+08:00'}]
    return {
        'executed': ok, 'error': '' if ok else 'synthetic failure',
        'egress': [{'host': 'www.taptap.cn', 'decision': 'allowed'}],
        'trace': {'status': 'succeeded' if ok else 'failed', 'policy': policy,
                  'page_versions': [version], 'evidence': evidence,
                  'cost': {'units': 2 if policy == 'adaptive' else 11}},
    }


class SignalHoldoutRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='v4-signal-holdout-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.excluded = self.root / 'excluded.json'
        self.excluded.write_text(json.dumps({'events': [{'event_id': 'other',
                                                        'url': 'https://example.com/other'}]}),
                                 encoding='utf-8')
        self.excluded_old = self.root / 'excluded-old.json'
        self.excluded_old.write_text(json.dumps({'events': [{'event_id': 'older',
                                                             'url': 'https://example.com/older'}]}),
                                     encoding='utf-8')
        self.frozen_manifest = self.root / 'frozen-events.json'
        self.frozen_manifest.write_text(json.dumps({
            'events': [event().as_dict()],
            'excluded_manifests': [str(self.excluded), str(self.excluded_old)],
        }), encoding='utf-8')

    def test_exclusions_check_ids_and_urls(self):
        manifest = self.root / 'excluded.json'
        manifest.write_text(json.dumps({'events': [{'event_id': 'other',
                                                    'url': 'https://example.com/other'}]}),
                            encoding='utf-8')
        checks = check_exclusions([event()], [manifest])
        self.assertTrue(checks[0]['checked'])
        for item in ({'event_id': 'holdout_a'}, {'event_id': 'other',
                                                'url': 'https://www.taptap.cn/moment/holdout_a'}):
            manifest.write_text(json.dumps({'events': [item]}), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '重叠'):
                check_exclusions([event()], [manifest])

    def test_cli_exclusions_must_match_frozen_manifest_declaration(self):
        frozen = self.root / 'events.json'
        frozen.write_text(json.dumps({'excluded_manifests': [str(self.excluded),
                                                             str(self.excluded_old)]}),
                          encoding='utf-8')
        check_manifest_exclusions(frozen, [self.excluded, self.excluded_old])
        with self.assertRaisesRegex(ValueError, '不一致'):
            check_manifest_exclusions(frozen, [self.excluded])

    def test_missing_exclusion_manifest_blocks_run(self):
        with self.assertRaisesRegex(ValueError, 'exclude-events'):
            run_signal_holdout([event()], self.root / 'out',
                               frozen_manifest=self.frozen_manifest)

    def test_single_exclusion_manifest_blocks_run(self):
        with self.assertRaisesRegex(ValueError, '不一致'):
            run_signal_holdout([event()], self.root / 'out',
                               frozen_manifest=self.frozen_manifest,
                               exclude_events=[self.excluded])

    def test_success_keeps_article_only_and_cost_baseline(self):
        payload = {'body': '作者原话\n元数据', 'url': event().url,
                   'title': '标题', 'fetched_at': '2026-11-25T11:00:00+08:00',
                   'page_version': 'sha256:' + 'a' * 64}
        captures = [{'capture_id': 'capture_adaptive', 'source_url': event().url,
                     'page_version': payload['page_version'], 'verified': False}]
        with patch('scripts.v4_signal_card_holdout._run_one',
                   side_effect=lambda e, p, **kw: run(p)), \
                patch('scripts.v4_signal_card_holdout._role_evidence',
                      return_value=(payload, captures)):
            result = run_signal_holdout([event()], self.root / 'out',
                                        frozen_manifest=self.frozen_manifest,
                                        exclude_events=[self.excluded, self.excluded_old])
        self.assertEqual(result['delivered'], 1)
        report = json.loads((self.root / 'out' / 'holdout_a-observation.json')
                            .read_text(encoding='utf-8'))
        self.assertIsNone(report['comments'])
        self.assertEqual(report['runs']['article_adaptive']['trace']['cost']['units'], 2)
        self.assertEqual(report['runs']['article_legacy']['trace']['cost']['units'], 11)
        self.assertTrue(report['delivered'])

    def test_legacy_failure_is_exposed_without_hiding_signal_readiness(self):
        payload = {'body': '作者原话', 'url': event().url, 'title': '标题',
                   'page_version': 'sha256:' + 'a' * 64}
        captures = [{'capture_id': 'capture_adaptive', 'source_url': event().url,
                     'page_version': payload['page_version'], 'verified': False}]
        with patch('scripts.v4_signal_card_holdout._run_one',
                   side_effect=lambda e, p, **kw: run(p, ok=p == 'adaptive')), \
                patch('scripts.v4_signal_card_holdout._role_evidence',
                      return_value=(payload, captures)):
            result = run_signal_holdout([event()], self.root / 'out',
                                        frozen_manifest=self.frozen_manifest,
                                        exclude_events=[self.excluded, self.excluded_old])
        report = json.loads((self.root / 'out' / 'holdout_a-observation.json')
                            .read_text(encoding='utf-8'))
        self.assertTrue(report['delivered'])
        self.assertFalse(report['baseline_ready'])
        self.assertEqual(result['baseline_failures'], ['holdout_a'])

    def test_adaptive_failure_is_not_hidden_by_baseline(self):
        def fake_run(e, policy, **kwargs):
            return run(policy, ok=policy == 'legacy_v3')
        with patch('scripts.v4_signal_card_holdout._run_one', side_effect=fake_run), \
                patch('scripts.v4_signal_card_holdout._role_evidence',
                      side_effect=ValueError('no article evidence')):
            result = run_signal_holdout([event()], self.root / 'out',
                                        frozen_manifest=self.frozen_manifest,
                                        exclude_events=[self.excluded, self.excluded_old])
        self.assertEqual(result['delivered'], 0)
        self.assertEqual(result['failures'], ['holdout_a'])
        self.assertEqual(result['baseline_failures'], [])


if __name__ == '__main__':
    unittest.main()
