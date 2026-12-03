# -*- coding: utf-8 -*-
"""Adapters are read-only and produce frozen Artifact snapshots."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from ops_eval.adapters.benchmark_bridge import (
    artifact_to_case, case_to_artifact, load_cases_from_store, snapshot_fingerprint)
from ops_eval.adapters.v3 import V3Adapter
from ops_eval.adapters.v4 import V4Adapter
from ops_eval.schemas import BenchmarkCase
from ops_eval.store import OpsEvalStore

BASE = Path(__file__).resolve().parents[1] / 'state'
BASE.mkdir(parents=True, exist_ok=True)


class AdapterLayerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=BASE)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_v4_adapter_read_only_and_snapshot(self):
        delivery_dir = self.root / 'e1'
        delivery_dir.mkdir()
        delivery = {
            'schema': 'v4-delivery-v0.1',
            'event': {'event_id': 'e1', 'title': '示例',
                      'published_at': '2026-01-01T00:00:00+08:00'},
            'intelligence': {'headline': '标题', 'summary': '摘要'},
            'material': {'title': '素材', 'draft': '文案'},
            'growth_creative': {'title': '创意', 'used_pattern_ids': ['p1']},
            'status': 'needs_review',
            'creative_generation': {'model': 'hy4-flash-free'},
        }
        (delivery_dir / 'delivery.json').write_text(
            json.dumps(delivery, ensure_ascii=False), encoding='utf-8')
        (delivery_dir / 'preview.html').write_text('<html/>', encoding='utf-8')
        index = {'schema': 'v4-delivery-index-v0.1', 'deliveries': [{
            'event_id': 'e1', 'title': '示例', 'status': 'needs_review',
            'checks_passed': True, 'delivery': 'e1/delivery.json',
            'preview': 'e1/preview.html', 'review_status': 'needs_review',
            'review_risks': ['human_approval_pending'],
            'published_at': '2026-01-01T00:00:00+08:00',
        }]}
        index_path = self.root / 'index.json'
        index_path.write_text(json.dumps(index, ensure_ascii=False), encoding='utf-8')

        before = {str(p.relative_to(self.root)): p.read_bytes()
                  for p in self.root.rglob('*') if p.is_file()}
        adapter = V4Adapter(index_path)
        artifacts = adapter.snapshot()
        types = {a.artifact_type for a in artifacts}
        self.assertEqual(types, {'intelligence', 'material', 'idea', 'full_pack'})
        self.assertTrue(all(a.event_id == 'e1' for a in artifacts))
        self.assertTrue(all(a.source_sha256 for a in artifacts))
        self.assertEqual(adapter.fingerprint(), adapter.fingerprint())
        after = {str(p.relative_to(self.root)): p.read_bytes()
                 for p in self.root.rglob('*') if p.is_file()}
        self.assertEqual(before, after)  # adapter never wrote to production data
        with self.assertRaises(ValueError):
            adapter.delivery('../outside.json')

    def test_v3_adapter_and_benchmark_bridge(self):
        source = self.root / 'v3.json'
        source.write_text(json.dumps({'assessments': [{
            'topic_id': 'topic-1', 'summary': '摘要', 'facts': [{'quote': '原文'}],
            'inferences': ['推断'], 'unknowns': ['未知'],
            'opportunity': {'audience_need': '需求'},
            'creatives': [{'title': '创意', 'copy': '文案'}],
        }]}, ensure_ascii=False), encoding='utf-8')
        before = source.read_bytes()
        adapter = V3Adapter(source)
        artifacts = adapter.snapshot()
        self.assertEqual({a.artifact_type for a in artifacts},
                         {'intelligence', 'idea', 'material'})
        self.assertEqual(source.read_bytes(), before)

        case = artifact_to_case(artifacts[0], {'winner': 'A'}, evidence_grade='G1')
        self.assertIsInstance(case, BenchmarkCase)
        roundtrip = case_to_artifact(case)
        self.assertIn('bench:', roundtrip.artifact_id)
        fp1 = snapshot_fingerprint(artifacts)
        fp2 = snapshot_fingerprint(adapter.snapshot())
        self.assertEqual(fp1, fp2)

        store = OpsEvalStore(self.root / 'ops.db')
        store.append('benchmark_cases', case_id=case.case_id, event_id=case.event_id,
                     split=case.split, grade=case.evidence_grade, version=case.version,
                     body=case.as_dict())
        loaded = load_cases_from_store(store, split='development')
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].case_id, case.case_id)


if __name__ == '__main__':
    unittest.main()
