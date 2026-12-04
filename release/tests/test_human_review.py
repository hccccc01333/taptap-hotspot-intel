"""G4 人工评审表测试（离线）。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from release.human_review import (
    ReviewError,
    apply_evidence,
    build_template,
    render_report,
    validate_sheet,
)


def sheet(count=10, **overrides):
    payload = {
        'schema': 'v4-human-review-sheet-v0.1',
        'reviewer': '张三',
        'signed_at': '2026-12-04T17:00:00+08:00',
        'cases': [{'delivery_id': f'd{i}', 'decision': 'accept',
                   'rationale': '事实与来源一致，引文可以回溯，未发现承诺性表述。',
                   'reviewed_at': '2026-12-04T16:50:00+08:00'}
                  for i in range(count)],
    }
    payload.update(overrides)
    return payload


def evidence():
    return {'schema': 'v4-release-evidence-v0.1',
            'review': {'human_reviewed_deliveries': 0, 'reviewer': None}}


class TemplateTests(unittest.TestCase):
    def test_build_template(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp) / 'index.json'
            index.write_text(json.dumps({'cases': [
                {'delivery_id': f'd{i}'} for i in range(12)]}), encoding='utf-8')
            template = build_template(index)
        self.assertEqual(len(template['cases']), 12)
        self.assertEqual(template['cases'][0]['decision'], '')

    def test_template_too_few(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp) / 'index.json'
            index.write_text(json.dumps({'cases': [{'delivery_id': 'x'}]}),
                             encoding='utf-8')
            with self.assertRaises(ReviewError):
                build_template(index)


class ValidateTests(unittest.TestCase):
    def test_valid_sheet(self) -> None:
        self.assertEqual(len(validate_sheet(sheet())), 10)

    def test_requires_ten(self) -> None:
        with self.assertRaises(ReviewError):
            validate_sheet(sheet(count=9))

    def test_rejects_bad_decision_and_short_rationale(self) -> None:
        bad = sheet()
        bad['cases'][0]['decision'] = 'ok'
        with self.assertRaises(ReviewError):
            validate_sheet(bad)
        short = sheet()
        short['cases'][0]['rationale'] = '好'
        with self.assertRaises(ReviewError):
            validate_sheet(short)

    def test_rejects_duplicate_and_bad_time(self) -> None:
        dup = sheet()
        dup['cases'][1]['delivery_id'] = dup['cases'][0]['delivery_id']
        with self.assertRaises(ReviewError):
            validate_sheet(dup)
        bad_time = sheet()
        bad_time['signed_at'] = '昨天'
        with self.assertRaises(ReviewError):
            validate_sheet(bad_time)

    def test_apply_evidence_requires_same_reviewer(self) -> None:
        with self.assertRaises(ReviewError):
            apply_evidence(evidence(), sheet(), reviewer='李四')

    def test_apply_evidence_writes_fields(self) -> None:
        updated = apply_evidence(evidence(), sheet(), reviewer='张三')
        review = updated['review']
        self.assertEqual(review['human_reviewed_deliveries'], 10)
        self.assertEqual(review['reviewer'], '张三')
        self.assertEqual(len(review['sheet_sha256']), 64)
        self.assertEqual(review['decisions']['d0'], 'accept')
        # 原始证据对象不被修改
        self.assertEqual(evidence()['review']['human_reviewed_deliveries'], 0)

    def test_report_counts(self) -> None:
        rows = validate_sheet(sheet())
        text = render_report(rows, reviewer='张三')
        self.assertIn('条数：10', text)
        self.assertIn("'accept': 10", text)


if __name__ == '__main__':
    unittest.main()
