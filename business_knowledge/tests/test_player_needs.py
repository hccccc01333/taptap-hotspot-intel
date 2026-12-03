"""玩家需求观察契约与种子库测试。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from business_knowledge.player_needs import (
    NeedError,
    NeedObservation,
    describe_needs,
    load_needs,
    parse_needs,
    save_needs,
    validate_needs,
)

ROOT = Path(__file__).resolve().parents[2]
SEED = ROOT / 'business_knowledge' / 'seeds' / 'taptap-needs-v4.05.4.jsonl'
DIGEST = 'c' * 64


def base_need(**overrides):
    payload = {
        'need_id': 'TAP-NEED-001',
        'category': '发现游戏',
        'statement': '玩家希望更快找到适合自己的游戏。',
        'audience_hint': '站内浏览新游的玩家',
        'evidence_type': 'public_post',
        'channel': 'TapTap',
        'sources': ({'url': 'https://www.taptap.cn/moment/1',
                     'title': '公开动态', 'digest': DIGEST,
                     'captured_at': '2026-12-04T00:25:00+08:00'},),
        'observed_at': '2026-12-04',
        'limitations': ('单个用户自述，不能代表整体',),
        'prevalence_claim': False,
        'review_date': '2026-12-04',
        'notes': '',
    }
    payload.update(overrides)
    return payload


class NeedContractTests(unittest.TestCase):
    def test_roundtrip(self) -> None:
        item = NeedObservation(**base_need())
        self.assertEqual(NeedObservation.from_dict(item.as_dict()), item)

    def test_rejects_bad_enum_values(self) -> None:
        for field, value in (('category', '娱乐'), ('channel', '贴吧'),
                             ('evidence_type', 'rumor')):
            with self.assertRaises(NeedError):
                NeedObservation(**base_need(**{field: value}))

    def test_rejects_prevalence_claim(self) -> None:
        with self.assertRaises(NeedError):
            NeedObservation(**base_need(prevalence_claim=True))

    def test_requires_source_digest_and_limitations(self) -> None:
        with self.assertRaises(NeedError):
            NeedObservation(**base_need(sources=()))
        with self.assertRaises(NeedError):
            NeedObservation(**base_need(limitations=()))
        with self.assertRaises(NeedError):
            NeedObservation(**base_need(sources=({'url': 'https://www.taptap.cn/m/1',
                                                  'title': 't', 'digest': 'short',
                                                  'captured_at': '2026-12-04'},)))

    def test_rejects_unknown_field(self) -> None:
        payload = base_need()
        payload['raw_text'] = '原文'
        with self.assertRaises(NeedError):
            NeedObservation.from_dict(payload)

    def test_duplicate_ids_rejected(self) -> None:
        item = NeedObservation(**base_need())
        with self.assertRaises(NeedError):
            validate_needs([item, item])


class NeedSeedTests(unittest.TestCase):
    def test_seed_loads_and_is_caveated(self) -> None:
        items = load_needs(SEED)
        self.assertGreaterEqual(len(items), 10)
        self.assertEqual(describe_needs(items)['total'], len(items))
        for item in items:
            self.assertFalse(item.prevalence_claim)
            self.assertTrue(item.limitations)
            self.assertTrue(item.sources)

    def test_seed_covers_core_categories(self) -> None:
        categories = {item.category for item in load_needs(SEED)}
        for category in ('发现游戏', '判断与避坑', '攻略答疑', '交流归属', '创作认可'):
            self.assertIn(category, categories)

    def test_save_roundtrip(self) -> None:
        items = load_needs(SEED)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'needs.jsonl'
            save_needs(path, items)
            self.assertEqual(load_needs(path), items)

    def test_parse_reports_line_number(self) -> None:
        with self.assertRaises(NeedError) as ctx:
            parse_needs('{}\n' + json.dumps(base_need(), ensure_ascii=False))
        self.assertIn('第 1 行', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
