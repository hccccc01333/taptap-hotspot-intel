import json
import tempfile
import unittest
from pathlib import Path

from scripts.v4_system_evaluation import _failure_label, _index_summary


class SystemEvaluationTests(unittest.TestCase):
    def test_failure_label_prefers_business_gap_then_known_network_errors(self):
        self.assertEqual(_failure_label({'gap': 'objectives_uncovered'}), 'objectives_uncovered')
        self.assertEqual(_failure_label({
            'receipts': [{'error': 'WorkerProtocolError: non_public_address'}],
        }), 'non_public_address')
        self.assertEqual(_failure_label({
            'receipts': [{'error': 'WorkerProtocolError: dns_lookup_failed'}],
        }), 'dns_lookup_failed')
        self.assertEqual(_failure_label({'stop_reason': 'budget_exhausted'}), 'budget_exhausted')

    def test_index_summary_counts_signal_cards_and_review_states(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'index.json'
            path.write_text(json.dumps({'deliveries': [
                {'event_id': 'ordinary', 'review_status': 'needs_review'},
                {'event_id': 'signal_one', 'kind': 'signal_card', 'status': 'needs_review'},
                {'event_id': 'signal_two', 'kind': 'signal_card', 'review_status': 'approved'},
            ]}), encoding='utf-8')
            result = _index_summary(path)
        self.assertEqual(result['deliveries'], 3)
        self.assertEqual(result['signal_cards'], 2)
        self.assertEqual(result['needs_review'], 2)
        self.assertEqual(result['approved'], 1)
        self.assertEqual(len(result['sha256']), 64)


if __name__ == '__main__':
    unittest.main()
