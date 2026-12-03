import json
import sqlite3
import unittest
from pathlib import Path

from scripts.opseval_ingest_official import (
    CAPTURE_DIR, _load_captures, _visible_text,
)
from ops_eval.knowledge.evidence_verifier import EvidenceVerifier
from ops_eval.knowledge.official_crawler import (
    OFFICIAL_HANDBOOK_PATHS, OfficialCrawler, resolve_official_url,
)
from ops_eval.knowledge.rule_extractor import RULE_TEMPLATES, RuleExtractor
from ops_eval.schemas import G1

WORKSPACE = Path(__file__).resolve().parents[2]
DB = WORKSPACE / 'data' / 'ops_eval' / 'opseval.sqlite'


@unittest.skipUnless(
    CAPTURE_DIR.is_dir(),
    '官方页面私有抓取文件位于 docs_local，不随仓库分发，缺少时跳过',
)
class OfficialIngestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.texts, cls.raw_hashes = _load_captures()

    def test_all_four_captures_have_real_content(self):
        self.assertEqual(len(self.texts), 4)
        for url, text in self.texts.items():
            self.assertGreater(len(text), 2000, url)

    def test_real_rule_templates_grounded_in_official_quotes(self):
        real = [t for t in RULE_TEMPLATES if t.rule_id.startswith(
            ('OPS-RESERVE', 'OPS-LAUNCH', 'OPS-LONG', 'OPS-COMMUNITY'))]
        self.assertGreaterEqual(len(real), 8)
        extractor = RuleExtractor()
        found = set()
        for key in OFFICIAL_HANDBOOK_PATHS:
            crawler = OfficialCrawler(lambda url: self.texts[url])
            result = crawler.collect_official(key, keywords=(
                '申请', '曝光', '活动', '社区', '预约', '奖励'), max_quotes=20)
            for ev in result.evidence:
                for rule in extractor.extract(ev):
                    if rule.rule_id in {t.rule_id for t in real}:
                        found.add(rule.rule_id)
        self.assertGreaterEqual(len(found), 8, f'实际命中规则: {sorted(found)}')

    def test_verbatim_quotes_verify_against_captured_body(self):
        verifier = EvidenceVerifier()
        crawler = OfficialCrawler(lambda url: self.texts[url])
        checked = 0
        for key in OFFICIAL_HANDBOOK_PATHS:
            url = resolve_official_url(key)
            result = crawler.collect_official(key, keywords=('申请', '活动', '社区', '预约'))
            for ev in result.evidence:
                if any(m in ev.quote for m in ('跳到主要内容', 'Skip to main content')):
                    continue
                self.assertEqual(verifier.verify(ev, body=self.texts[url],
                                                 expected_url=url).status, 'verified')
                checked += 1
        self.assertGreater(checked, 10)

    def test_stored_knowledge_is_g1_and_evidence_rows_not_duplicated(self):
        if not DB.is_file():
            self.skipTest('评测库尚未建立')
        conn = sqlite3.connect(str(DB))
        rows = [json.loads(r[0]) for r in conn.execute(
            'select body from operation_knowledge')]
        records = [r for r in rows if r.get('record_id', '').startswith('opseval-official-')]
        self.assertTrue(records)
        self.assertTrue(all(r.get('evidence_grade') == G1 for r in records))
        ev_count = conn.execute('select count(*) from knowledge_evidence').fetchone()[0]
        self.assertEqual(ev_count, len(records), '证据行不得按记录重复写入')
        conn.close()

    def test_deliverable_never_contains_raw_body(self):
        crawler = OfficialCrawler(lambda url: self.texts[url])
        url = resolve_official_url('long_term')
        result = crawler.collect_official('long_term', keywords=('活动中心',))
        self.assertTrue(result.assert_no_raw_body(self.texts[url]))


if __name__ == '__main__':
    unittest.main()
