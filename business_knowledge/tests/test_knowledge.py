"""业务知识单元契约与首批种子库测试。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from business_knowledge import (
    KnowledgeError,
    KnowledgeUnit,
    load_units,
    parse_units,
    render_context,
    save_units,
    select_units,
    validate_units,
)

ROOT = Path(__file__).resolve().parents[2]
SEED = ROOT / 'business_knowledge' / 'seeds' / 'taptap-v4.05.1.jsonl'
DIGEST = 'a' * 64


def base_unit(**overrides):
    payload = {
        'knowledge_id': 'TAP-DIST-001',
        'kb': 'KB02',
        'domain': '游戏分发',
        'topic': '冷启动首页推荐扶持',
        'applicable_stage': ('reservation',),
        'business_goal': '提高初期曝光',
        'mechanism': '首次开放预约时系统自动给予首页推荐流量倾斜，持续约 3 天。',
        'constraints': ('仅首次预约适用',),
        'source_type': 'official_document',
        'evidence_status': 'source_supported',
        'source_ref': '预约首曝期运营手册',
        'source_url': 'https://developer.taptap.cn/docs/store/operation/teaser/reserve-handbook/',
        'source_digest': DIGEST,
        'retrieved_at': '2026-12-03T22:45:00+08:00',
        'review_date': '2026-12-03',
        'notes': '',
    }
    payload.update(overrides)
    return payload


class UnitContractTests(unittest.TestCase):
    def test_roundtrip_keeps_fields(self) -> None:
        unit = KnowledgeUnit(**base_unit())
        again = KnowledgeUnit.from_dict(unit.as_dict())
        self.assertEqual(unit, again)
        self.assertEqual(again.as_dict()['applicable_stage'], ['reservation'])

    def test_rejects_bad_id_and_unknown_kb(self) -> None:
        with self.assertRaises(KnowledgeError):
            KnowledgeUnit(**base_unit(knowledge_id='DIST-1'))
        with self.assertRaises(KnowledgeError):
            KnowledgeUnit(**base_unit(kb='KB99'))

    def test_rejects_unknown_stage_and_mixed_unknown(self) -> None:
        with self.assertRaises(KnowledgeError):
            KnowledgeUnit(**base_unit(applicable_stage=('launch',)))
        with self.assertRaises(KnowledgeError):
            KnowledgeUnit(**base_unit(applicable_stage=('unknown', 'reservation')))

    def test_rejects_overlong_mechanism(self) -> None:
        with self.assertRaises(KnowledgeError):
            KnowledgeUnit(**base_unit(mechanism='机制' * 300))

    def test_official_source_requires_digest_and_url(self) -> None:
        with self.assertRaises(KnowledgeError):
            KnowledgeUnit(**base_unit(source_digest=''))
        with self.assertRaises(KnowledgeError):
            KnowledgeUnit(**base_unit(source_url=''))

    def test_observation_source_cannot_claim_official(self) -> None:
        with self.assertRaises(KnowledgeError):
            KnowledgeUnit(**base_unit(source_type='community_observation',
                                      evidence_status='source_supported',
                                      source_url='https://www.taptap.cn/moment/1'))
        with self.assertRaises(KnowledgeError):
            KnowledgeUnit(**base_unit(source_type='public_case',
                                      evidence_status='source_supported',
                                      source_url='https://www.taptap.cn/moment/1'))

    def test_rejects_url_with_query_or_userinfo(self) -> None:
        with self.assertRaises(KnowledgeError):
            KnowledgeUnit(**base_unit(source_url='https://developer.taptap.cn/x?y=1'))
        with self.assertRaises(KnowledgeError):
            KnowledgeUnit(**base_unit(source_url='https://u:p@developer.taptap.cn/x'))

    def test_rejects_unknown_field(self) -> None:
        payload = base_unit()
        payload['raw_text'] = '原文'
        with self.assertRaises(KnowledgeError):
            KnowledgeUnit.from_dict(payload)

    def test_duplicate_ids_rejected(self) -> None:
        unit = KnowledgeUnit(**base_unit())
        with self.assertRaises(KnowledgeError):
            validate_units([unit, unit])


class StoreTests(unittest.TestCase):
    def test_seed_library_loads_and_is_cited(self) -> None:
        units = load_units(SEED)
        self.assertGreaterEqual(len(units), 10)
        counts = validate_units(units)
        self.assertEqual(counts['total'], len(units))
        official = [unit for unit in units
                    if unit.source_type.startswith('official_')]
        self.assertTrue(official)
        for unit in official:
            self.assertEqual(len(unit.source_digest), 64)
            self.assertTrue(unit.source_ref)
            self.assertTrue(unit.review_date)

    def test_seed_covers_core_stages(self) -> None:
        units = load_units(SEED)
        stages = {stage for unit in units for stage in unit.applicable_stage}
        for stage in ('reservation', 'testing', 'first_launch', 'long_term'):
            self.assertIn(stage, stages)

    def test_select_and_render_respect_filters_and_budget(self) -> None:
        units = load_units(SEED)
        testing = select_units(units, stage='testing')
        self.assertTrue(testing)
        self.assertTrue(all('testing' in unit.applicable_stage for unit in testing))
        text = render_context(units, stage='testing', limit=2, max_chars=700)
        self.assertIn('TapTap 业务知识', text)
        self.assertLessEqual(len(text), 700)
        self.assertNotIn('TAP-METRIC-001', text)
        self.assertEqual(render_context([], stage='testing'), '')

    def test_save_and_load_roundtrip(self) -> None:
        units = load_units(SEED)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'units.jsonl'
            save_units(path, units)
            self.assertEqual(load_units(path), units)

    def test_parse_reports_line_number(self) -> None:
        with self.assertRaises(KnowledgeError) as ctx:
            parse_units('{}\n' + json.dumps(base_unit(), ensure_ascii=False),
                        source='memory')
        self.assertIn('第 1 行', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
