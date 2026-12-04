"""REVIEW-BOOK 合成测试（离线）。"""
from __future__ import annotations

import unittest

from scripts.v4_build_review_book import build_book


def index():
    return {
        'run_id': 'demo',
        'blank_fields': ['reviewer', 'conclusion'],
        'files': [
            {'case_no': '01', 'delivery_id': 'd1', 'file': 'case-01.md',
             'kind': 'signal_card', 'judge_overall_score': 0.5,
             'judge_decision': 'reject'},
            {'case_no': '02', 'delivery_id': 'd2', 'file': 'case-02.md',
             'kind': 'three_type', 'judge_overall_score': None,
             'judge_decision': 'review'},
        ],
    }


class BuildBookTests(unittest.TestCase):
    def test_includes_index_and_cases(self) -> None:
        book = build_book(index(), {'case-01.md': '# 案例一\n内容',
                                    'case-02.md': '# 案例二\n内容'})
        self.assertIn('G4 人工抽检阅读本', book)
        self.assertIn('`d1`', book)
        self.assertIn('# 案例一', book)
        self.assertIn('## 签名', book)

    def test_missing_case_is_marked(self) -> None:
        book = build_book(index(), {'case-01.md': 'x'})
        self.assertIn('缺少文件 case-02.md', book)

    def test_rejects_empty_index(self) -> None:
        with self.assertRaises(ValueError):
            build_book({'files': []}, {})
        with self.assertRaises(ValueError):
            build_book({}, {})

    def test_keeps_judge_fields(self) -> None:
        book = build_book(index(), {'case-01.md': 'a', 'case-02.md': 'b'})
        self.assertIn('0.5', book)
        self.assertIn('reject', book)


if __name__ == '__main__':
    unittest.main()
