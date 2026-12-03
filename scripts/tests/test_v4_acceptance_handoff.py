import json
import tempfile
import unittest
from pathlib import Path

from scripts.v4_acceptance_handoff import (
    _business_delivery_summary, _canonical_url, _first_line, _independent_exclusions,
)


class AcceptanceHandoffTests(unittest.TestCase):
    def test_first_line_preserves_exact_characters(self):
        self.assertEqual(_first_line('\n  作者原话  \n后续内容'), '')
        self.assertEqual(_first_line('  作者原话  \n后续内容'), '  作者原话  ')
        self.assertEqual(_first_line(None), '')

    def test_canonical_url_ignores_query_fragment_and_trailing_slash(self):
        self.assertEqual(_canonical_url('HTTPS://WWW.TAPTAP.CN:443/moment/123/?x=1#top'),
                         'https://www.taptap.cn/moment/123')
        self.assertEqual(_canonical_url('not a url'), '')

    def test_independent_exclusions_detect_ids_and_canonical_urls(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            frozen = root / 'frozen.json'
            excluded = root / 'excluded.json'
            frozen.write_text(json.dumps({'events': [
                {'event_id': 'a', 'url': 'https://www.taptap.cn/moment/1/'},
                {'event_id': 'b', 'url': 'https://www.taptap.cn/moment/2'},
            ]}), encoding='utf-8')
            excluded.write_text(json.dumps({'events': [
                {'event_id': 'b', 'url': 'https://WWW.TAPTAP.CN/moment/2?from=feed#top'},
            ]}), encoding='utf-8')
            rows = _independent_exclusions(frozen, [excluded])
        self.assertEqual(rows[0]['id_overlap'], ['b'])
        self.assertEqual(rows[0]['canonical_url_overlap'], ['https://www.taptap.cn/moment/2'])

    def test_business_summary_counts_only_explicit_approved_and_draft(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for folder in ('complete', 'incomplete', 'draft'):
                (root / folder).mkdir()
                (root / folder / 'delivery.json').write_text(json.dumps({
                    'intelligence': {'facts': []},
                    'material': {'copy': 'x'},
                    'growth_creative': {'idea': 'x'} if folder != 'incomplete' else None,
                }), encoding='utf-8')
            (root / 'index.json').write_text(json.dumps({'deliveries': [
                {'event_id': 'complete', 'delivery': 'complete/delivery.json',
                 'review_status': 'approved'},
                {'event_id': 'incomplete', 'delivery': 'incomplete/delivery.json',
                 'review_status': 'needs_review'},
                {'event_id': 'draft', 'delivery': 'draft/delivery.json',
                 'review_status': 'draft'},
            ]}), encoding='utf-8')
            result = _business_delivery_summary(root)
        self.assertEqual(result, {
            'indexed_business_packages': 3,
            'with_all_three_delivery_types': 2,
            'needs_review': 1,
            'approved': 1,
            'draft': 1,
        })


if __name__ == '__main__':
    unittest.main()
