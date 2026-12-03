"""Review integrity tests for the V4 delivery contract."""
from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from context.delivery_review import (
    ReviewContentChanged, _content_hash, _legacy_content_hash, is_safe_event_id,
    record_review, review_package,
)


def package() -> dict:
    return {
        'event': {'event_id': 'event_ok', 'title': '合成事件'},
        'intelligence': {'facts': [{'text': '事实', 'quote': '引文'}]},
        'material': {'draft': '素材'},
        'growth_creative': {'copy_draft': '创意', 'quality': {'score': 1}, 'usage': {'count': 1}},
        'evidence': {
            'source_url': 'https://example.com/e', 'fetched_at': '2026-11-25T10:00:00Z',
            'acquisition': {'policy': 'adaptive', 'page_version': 'sha256:' + 'a' * 64,
                            'captures': [{'capture_id': 'capture_a', 'verified': False,
                                          'at': '2026-11-25T10:00:00Z'}]},
        },
        'checks': {'passed': True, 'checks': {'quote_support': True}},
    }


class DeliveryReviewTests(unittest.TestCase):
    def test_legacy_hash_migrates_only_when_content_still_matches(self):
        value = review_package(package())
        previous = copy.deepcopy(value)
        previous['status'] = 'approved'
        previous['review']['status'] = 'approved'
        previous['review']['content_hash'] = _legacy_content_hash(previous)
        migrated = review_package(value, previous)
        self.assertEqual(migrated['status'], 'approved')
        self.assertEqual(migrated['review']['content_hash'], _content_hash(migrated))

        previous['review']['content_hash'] = '0' * 64
        invalidated = review_package(package(), previous)
        self.assertEqual(invalidated['status'], 'needs_review')

    def test_capture_timestamp_does_not_invalidate_content_hash(self):
        first = package()
        second = copy.deepcopy(first)
        second['evidence']['fetched_at'] = '2026-11-26T10:00:00Z'
        second['evidence']['acquisition']['captures'][0]['at'] = '2026-11-26T10:00:00Z'
        second['growth_creative']['quality'] = {'score': 9}
        second['growth_creative']['usage'] = {'count': 20}
        self.assertEqual(_content_hash(first), _content_hash(second))
        second['evidence']['acquisition']['captures'][0]['verified'] = True
        self.assertNotEqual(_content_hash(first), _content_hash(second))

    def test_dot_path_segments_are_not_safe_event_ids(self):
        self.assertTrue(is_safe_event_id('event_1'))
        for value in ('.', '..', '../escape', '-leading', 'event_ok.', 'con', ''):
            self.assertFalse(is_safe_event_id(value))

    def test_record_review_requires_matching_expected_hash_when_supplied(self):
        with tempfile.TemporaryDirectory(prefix='v4-review-hash-') as tmp:
            root = Path(tmp)
            folder = root / 'event_ok'
            folder.mkdir()
            value = review_package(package())
            (folder / 'delivery.json').write_text(
                json.dumps(value, ensure_ascii=False), encoding='utf-8')
            (root / 'index.json').write_text(
                json.dumps({'deliveries': [{'event_id': 'event_ok'}]}), encoding='utf-8')
            with self.assertRaises(ReviewContentChanged):
                record_review(root, 'event_ok', 'approved', 'reviewer', 'note',
                              expected_hash='0' * 64)
            review = record_review(root, 'event_ok', 'approved', 'reviewer', 'note',
                                   expected_hash=value['review']['content_hash'])
            self.assertEqual(review['status'], 'approved')

    def test_record_review_rejects_parent_path(self):
        with tempfile.TemporaryDirectory(prefix='v4-review-id-') as tmp:
            root = Path(tmp) / 'deliveries'
            root.mkdir()
            # A traversal-shaped id must be rejected before any filesystem access.
            with self.assertRaises(ValueError):
                record_review(root, '..', 'needs_review', 'reviewer', 'note')


if __name__ == '__main__':
    unittest.main()
