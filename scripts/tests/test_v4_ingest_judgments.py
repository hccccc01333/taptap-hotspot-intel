"""真实裁判入库测试（离线）。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ops_eval.store import OpsEvalStore
from scripts.v4_ingest_judgments import build_rows, ingest_rows


def payload(count=2):
    runs = []
    for i in range(count):
        runs.append({
            'delivery_id': f'd{i}', 'kind': 'three_type', 'title': f'T{i}',
            'material_sha256': 'a' * 64, 'verdict_count': 1,
            'judge': {'ok': True, 'judge_id': 'deepseek-chat',
                      'scores': [{'dimension': 'fact_accuracy', 'score': 0.5}],
                      'error': ''},
            'arbitration': {'decision': 'review', 'confidence': 0.3},
        })
    return {'runs': runs}


class BuildRowsTests(unittest.TestCase):
    def test_builds_judgment_and_arbitration(self) -> None:
        rows = build_rows(payload(2))
        self.assertEqual(len(rows), 4)
        tables = [row['table'] for row in rows]
        self.assertEqual(tables.count('raw_judgments'), 2)
        self.assertEqual(tables.count('arbitration_records'), 2)

    def test_skips_missing_ids_and_bad_judge(self) -> None:
        data = payload(1)
        data['runs'].append({'delivery_id': '', 'judge': {'ok': True}})
        data['runs'].append({'delivery_id': 'x', 'judge': 'not-a-dict'})
        self.assertEqual(len(build_rows(data)), 2)

    def test_failed_judge_is_preserved(self) -> None:
        data = payload(1)
        data['runs'][0]['judge'] = {'ok': False, 'error': 'parse_error',
                                    'scores': []}
        rows = build_rows(data)
        self.assertFalse(rows[0]['body']['judge']['ok'])


class IngestRowsTests(unittest.TestCase):
    def test_appends_and_is_idempotent(self) -> None:
        rows = build_rows(payload(2))
        with tempfile.TemporaryDirectory() as tmp:
            store = OpsEvalStore(Path(tmp) / 'ops.sqlite')
            first = ingest_rows(store, rows)
            second = ingest_rows(store, rows)
            stored = store.count('raw_judgments')
        self.assertEqual(first['raw_judgments'], 2)
        self.assertEqual(first['arbitration_records'], 2)
        self.assertEqual(second['skipped'], 4)
        self.assertEqual(stored, 2)

    def test_empty_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpsEvalStore(Path(tmp) / 'ops.sqlite')
            summary = ingest_rows(store, [])
        self.assertEqual(summary['raw_judgments'], 0)


if __name__ == '__main__':
    unittest.main()
