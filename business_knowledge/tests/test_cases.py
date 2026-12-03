"""案例库契约与首批案例测试。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from business_knowledge.cases import (
    CaseError,
    CaseStudy,
    describe_cases,
    load_cases,
    parse_cases,
    save_cases,
    validate_cases,
)

ROOT = Path(__file__).resolve().parents[2]
SEED = ROOT / 'business_knowledge' / 'seeds' / 'taptap-cases-v4.05.3.jsonl'
DIGEST = 'b' * 64


def base_case(**overrides):
    payload = {
        'case_id': 'TAP-CASE-001',
        'title': '示例活动',
        'activity_type': '官方发布会',
        'organizer': 'TapTap',
        'occurred_at': '2026-07-02',
        'business_goal': '把关注导到预约',
        'target_audience': '关注新游的玩家',
        'creative_form': '直播 + 站内专题',
        'participation_path': ('看直播', '预约'),
        'platform_carry': ('专题页',),
        'public_signals': ('官方称 52 款游戏',),
        'reusable_mechanisms': ('片单 + 直播导流',),
        'risks': ('曝光不等于转化',),
        'effect_data': 'none_public',
        'evidence_status': 'case_observed',
        'sources': ({'url': 'https://www.taptap.cn/moment/1',
                     'title': '官方动态', 'digest': DIGEST,
                     'captured_at': '2026-12-03T23:40:00+08:00'},),
        'review_date': '2026-12-03',
        'notes': '',
    }
    payload.update(overrides)
    return payload


class CaseContractTests(unittest.TestCase):
    def test_roundtrip(self) -> None:
        case = CaseStudy(**base_case())
        self.assertEqual(CaseStudy.from_dict(case.as_dict()), case)
        self.assertEqual(case.as_dict()['participation_path'], ['看直播', '预约'])

    def test_requires_no_effect_claim(self) -> None:
        with self.assertRaises(CaseError):
            CaseStudy(**base_case(effect_data='verified_growth'))
        with self.assertRaises(CaseError):
            CaseStudy(**base_case(evidence_status='source_supported'))

    def test_rejects_bad_id_and_source(self) -> None:
        with self.assertRaises(CaseError):
            CaseStudy(**base_case(case_id='CASE-1'))
        with self.assertRaises(CaseError):
            CaseStudy(**base_case(sources=()))
        with self.assertRaises(CaseError):
            CaseStudy(**base_case(sources=({'url': 'https://www.taptap.cn/m/1?x=1',
                                            'title': 't', 'digest': DIGEST,
                                            'captured_at': '2026-12-03'},)))
        with self.assertRaises(CaseError):
            CaseStudy(**base_case(sources=({'url': 'https://www.taptap.cn/m/1',
                                            'title': 't', 'digest': 'short',
                                            'captured_at': '2026-12-03'},)))

    def test_rejects_unknown_fields(self) -> None:
        payload = base_case()
        payload['raw_text'] = '原文'
        with self.assertRaises(CaseError):
            CaseStudy.from_dict(payload)

    def test_duplicate_ids_rejected(self) -> None:
        case = CaseStudy(**base_case())
        with self.assertRaises(CaseError):
            validate_cases([case, case])


class CaseSeedTests(unittest.TestCase):
    def test_seed_loads_observed_cases(self) -> None:
        cases = load_cases(SEED)
        self.assertGreaterEqual(len(cases), 4)
        self.assertEqual(describe_cases(cases)['total'], len(cases))
        for case in cases:
            self.assertEqual(case.evidence_status, 'case_observed')
            self.assertIn(case.effect_data, ('none_public', 'official_claim_only'))
            self.assertTrue(case.sources)

    def test_seed_covers_expected_activity_types(self) -> None:
        types = {case.activity_type for case in load_cases(SEED)}
        self.assertTrue({'官方发布会', '试玩节', '玩聚节', '创作者激励'} <= types)

    def test_save_roundtrip(self) -> None:
        cases = load_cases(SEED)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'cases.jsonl'
            save_cases(path, cases)
            self.assertEqual(load_cases(path), cases)

    def test_parse_reports_line_number(self) -> None:
        with self.assertRaises(CaseError) as ctx:
            parse_cases('{}\n' + json.dumps(base_case(), ensure_ascii=False))
        self.assertIn('第 1 行', str(ctx.exception))


if __name__ == '__main__':
    unittest.main()
