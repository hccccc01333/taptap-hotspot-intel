"""V4.25 自采集官方内容参考库构建脚本测试（不联网、不调模型）。

覆盖：库状态与来源类型、provenance 完整性、禁止字段、模式只引用已登记来源、
正文摘要不一致/URL 不合规/证据缺失的拒绝、机械查重、报告内容与 CLI 端到端。
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from context.delivery_review import is_safe_event_id
from context.official_reference_library import (
    FORBIDDEN_PATTERN_FIELDS,
    FORBIDDEN_SOURCE_FIELDS,
    PROVENANCE_FIELDS,
    official_library_summary,
    validate_official_library,
)
from scripts import build_official_reference_library as builder

ROOT = Path(__file__).resolve().parents[2]
REAL_LIBRARY = ROOT / 'docs_local' / 'official-reference-library' / 'library.json'

BODY_INFO = (
    '# 官方信息触达说明\n\n'
    '## 1.1 推送入口\n\n'
    '消息中心红点提醒；每个自然周最多 1 次推送，发送前可以取消。\n\n'
    '| 事项 | 说明 |\n| --- | --- |\n| 时间窗 | 凌晨不推送 |\n'
)
BODY_RULE = (
    '# 评价规则示例\n\n'
    '## 1. 定义\n\n把奖励与评价挂钩属于违规行为。\n\n'
    '## 2. 处理\n\n核实后清理相关评价并重算评分。\n'
)
BODY_REPORT = (
    '# 行业示例长帖\n\n'
    '- 要点一：正面比例 61%\n- 要点二：负面比例 29%\n\n'
    '## 分区一\n\n这是一个用于测试的合成段落，不含任何真实报告文字。\n'
)
BODIES = {
    'doc-info-dissemination': BODY_INFO,
    'doc-review-astroturfers': BODY_RULE,
    'moment-whitepaper-2024': BODY_REPORT,
}
BASE_URLS = {
    'doc-info-dissemination': 'https://developer.taptap.cn/docs/synthetic/info/',
    'doc-review-astroturfers': 'https://developer.taptap.cn/docs/synthetic/rule/',
    'moment-whitepaper-2024': 'https://www.taptap.cn/moment/999999999999999999',
}
TITLES = {
    'doc-info-dissemination': '合成文档 A｜测试',
    'doc-review-astroturfers': '合成规则 B｜测试',
    'moment-whitepaper-2024': '合成长帖 C｜测试',
}
FETCHED_AT = '2026-12-04T10:00:00+08:00'


def make_collection(root: Path, *, keys: tuple[str, ...] = tuple(BODIES),
                    statuses: dict[str, str] | None = None,
                    urls: dict[str, str] | None = None,
                    digests: dict[str, str] | None = None) -> Path:
    """在临时目录写一份 collection.json + raw/ 证据。"""
    statuses = statuses or {}
    urls = urls or {}
    digests = digests or {}
    raw = root / 'raw'
    raw.mkdir(parents=True, exist_ok=True)
    sources = []
    for key in keys:
        body = BODIES[key]
        digest = digests.get(key, hashlib.sha256(body.encode('utf-8')).hexdigest())
        status = statuses.get(key, 'ok')
        url = urls.get(key, BASE_URLS[key])
        sources.append({
            'key': key,
            'url': url,
            'title': TITLES[key],
            'source_type': 'official_document',
            'library_source_type': ('official_article' if 'moment' in key
                                    else 'official_guideline'),
            'source_account': 'TapTap 开发者中心（测试）',
            'page_shape': '合成页面：标题 + 小节 + 清单',
            'kbs': ['KB07'],
            'status': status,
            'fetched_at': FETCHED_AT,
            'chars': len(body),
            'text_sha256': digest,
            'error': '' if status == 'ok' else '合成失败',
            'evidence_path': f'raw/{key}.json',
        })
        (raw / f'{key}.json').write_text(json.dumps({
            'schema': 'provider-sample-v0.1',
            'key': key,
            'url': url,
            'status': status,
            'text': body,
            'text_sha256': hashlib.sha256(body.encode('utf-8')).hexdigest(),
            'fetched_at': FETCHED_AT,
            'chars': len(body),
        }, ensure_ascii=False), encoding='utf-8')
    collection = {
        'schema': builder.COLLECTION_SCHEMA,
        'generated_at': '2026-12-04T10:05:00+08:00',
        'sources': sources,
        'failures': [],
        'probe_candidates': [],
        'rejected_candidates': [
            {'url': 'https://example.invalid/fake', 'reason': '合成否决候选'}],
        'units': [],
        'kb_coverage': {},
    }
    path = root / 'collection.json'
    path.write_text(json.dumps(collection, ensure_ascii=False), encoding='utf-8')
    return path


class OfficialLibraryBuildTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix='v425-library-')
        self.root = Path(self._tmp.name)
        self.collection = make_collection(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def build(self, collection: Path | None = None):
        return builder.build_library(collection or self.collection)

    # ------------------------------------------------------------------ 构建
    def test_builds_valid_active_self_collected_library(self):
        library, audit = self.build()
        self.assertEqual(library['status'], 'active_self_collected')
        self.assertEqual(library['schema'], 'taptap-official-reference-library-v0.1')
        self.assertEqual(len(library['sources']), 3)
        self.assertGreaterEqual(len(library['patterns']), 3)
        self.assertEqual(validate_official_library(library)['status'],
                         'active_self_collected')
        self.assertEqual(audit['summary']['self_collected_sources'], 3)
        self.assertEqual(audit['summary']['authorized_sources'], 0)

    def test_sources_are_self_collected_without_authorization(self):
        library, _ = self.build()
        for source in library['sources']:
            with self.subTest(ref_id=source['ref_id']):
                self.assertEqual(source['rights_status'], 'self_collected_public')
                self.assertNotIn('authorization', source)
                self.assertIn('结构', source['usage_boundary'])
                self.assertIn('不得', source['usage_boundary'])
                self.assertTrue(source['structure_notes'])

    def test_provenance_is_complete_and_unverified(self):
        library, audit = self.build()
        for source in library['sources']:
            provenance = source['provenance']
            with self.subTest(ref_id=source['ref_id']):
                self.assertEqual(set(provenance), set(PROVENANCE_FIELDS))
                self.assertIs(provenance['verified'], False)
                self.assertRegex(provenance['page_version'], r'^sha256:[0-9a-f]{64}$')
                self.assertRegex(provenance['body_sha256'], r'^[0-9a-f]{64}$')
                body = audit['bodies'][source['ref_id']]
                self.assertEqual(
                    provenance['body_sha256'],
                    hashlib.sha256(body.encode('utf-8')).hexdigest())
                self.assertEqual(provenance['collected_at'], FETCHED_AT)
                self.assertEqual(provenance['collection_method'],
                                 'public_http_observation')
                self.assertTrue(provenance['source_account'])
                self.assertTrue(is_safe_event_id(provenance['capture_id']))

    def test_usage_boundary_without_boundary_language_is_rejected(self):
        library, _ = self.build()
        library['sources'][0]['usage_boundary'] = '公开页面可以自由转载'
        with self.assertRaisesRegex(ValueError, 'usage_boundary'):
            validate_official_library(library)

    def test_patterns_reference_registered_sources_only(self):
        library, _ = self.build()
        source_ids = {source['ref_id'] for source in library['sources']}
        referenced = set()
        for pattern in library['patterns']:
            with self.subTest(pattern=pattern['id']):
                self.assertTrue(pattern['source_refs'])
                self.assertTrue(set(pattern['source_refs']) <= source_ids)
                referenced.update(pattern['source_refs'])
                for field in FORBIDDEN_PATTERN_FIELDS:
                    self.assertNotIn(field, pattern)
                self.assertTrue(pattern['do_not_copy'])
                self.assertLessEqual(len(pattern['structure']), 400)
                self.assertLessEqual(len(pattern['rhythm']), 400)
        # 每个登记来源都必须被至少一个模式引用，避免「只登记不用」的僵尸来源。
        self.assertEqual(referenced, source_ids)

    def test_no_forbidden_fields_or_body_text_in_serialized_library(self):
        library, _ = self.build()
        text = json.dumps(library, ensure_ascii=False)
        for forbidden in (*FORBIDDEN_SOURCE_FIELDS, *FORBIDDEN_PATTERN_FIELDS):
            self.assertNotIn(f'"{forbidden}"', text)
        for body in BODIES.values():
            first_sentence = next(line for line in body.splitlines() if line.strip())
            longest_line = max((line.strip() for line in body.splitlines()), key=len)
            self.assertNotIn(first_sentence, text)
            self.assertNotIn(longest_line, text)
        self.assertNotIn('用于测试的合成段落', text)

    # ------------------------------------------------------------------ 拒绝
    def test_builder_rejects_tampered_digest(self):
        digest = 'f' * 64
        collection = make_collection(
            Path(tempfile.mkdtemp(dir=self.root)),
            digests={'doc-info-dissemination': digest})
        with self.assertRaisesRegex(ValueError, 'SHA-256'):
            builder.build_library(collection)

    def test_builder_rejects_non_canonical_or_foreign_url(self):
        for bad in ('https://developer.taptap.cn/docs/synthetic/info/?a=1',
                    'https://developer.taptap.cn/docs/synthetic/info/#part',
                    'http://developer.taptap.cn/docs/synthetic/info/',
                    'https://tpp315.com/docs/synthetic/info/'):
            with self.subTest(url=bad):
                root = Path(tempfile.mkdtemp(dir=self.root))
                collection = make_collection(
                    root, urls={'doc-info-dissemination': bad})
                with self.assertRaises(ValueError):
                    builder.build_library(collection)

    def test_builder_rejects_missing_evidence_file(self):
        (self.root / 'raw' / 'doc-review-astroturfers.json').unlink()
        with self.assertRaisesRegex(ValueError, '缺少证据文件'):
            builder.build_library(self.collection)

    def test_failed_sources_are_skipped_not_registered(self):
        collection = make_collection(
            Path(tempfile.mkdtemp(dir=self.root)),
            statuses={'doc-review-astroturfers': 'failed'})
        library, _ = builder.build_library(collection)
        refs = {source['url'] for source in library['sources']}
        self.assertEqual(len(library['sources']), 2)
        self.assertNotIn(BASE_URLS['doc-review-astroturfers'], refs)

    # ------------------------------------------------------------------ 查重与报告
    def test_no_verbatim_copy_guard_detects_copied_sentence(self):
        library, audit = self.build()
        self.assertLessEqual(builder.assert_no_verbatim_copy(library, audit['bodies']),
                             builder.MAX_VERBATIM_RUN)
        copied = json.loads(json.dumps(library))
        copied['sources'][0]['structure_notes'][0] = (
            '消息中心红点提醒；每个自然周最多 1 次推送，发送前可以取消。')
        with self.assertRaisesRegex(ValueError, '疑似复制原文'):
            builder.assert_no_verbatim_copy(copied, audit['bodies'])

    def test_report_lists_sources_digests_and_boundaries(self):
        library, audit = self.build()
        report = builder.render_report(library, audit, json.loads(
            self.collection.read_text(encoding='utf-8')), 0)
        for source in library['sources']:
            self.assertIn(source['url'], report)
            self.assertIn(source['provenance']['body_sha256'][:12], report)
        self.assertIn('不构成版权授权', report)
        self.assertIn('机械查重', report)
        self.assertIn('不得复制', report)
        self.assertIn('已否决候选', report)
        for body in BODIES.values():
            self.assertNotIn('用于测试的合成段落', report)
        self.assertNotIn(BODIES['doc-review-astroturfers'], report)

    def test_cli_writes_library_and_report(self):
        out = self.root / 'library-out'
        result = subprocess.run(
            [sys.executable, '-X', 'utf8',
             str(ROOT / 'scripts' / 'build_official_reference_library.py'),
             '--collection', str(self.collection),
             '--evidence-dir', str(self.root / 'raw'),
             '--out', str(out), '--force'],
            capture_output=True, text=True, encoding='utf-8', cwd=str(ROOT),
            check=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads((out / 'library.json').read_text(encoding='utf-8'))
        self.assertEqual(validate_official_library(payload)['status'],
                         'active_self_collected')
        self.assertTrue((out / 'report.md').is_file())
        self.assertIn('来源清单', (out / 'report.md').read_text(encoding='utf-8'))

    def test_cli_refuses_to_overwrite_without_force(self):
        out = self.root / 'library-out2'
        args = [sys.executable, '-X', 'utf8',
                str(ROOT / 'scripts' / 'build_official_reference_library.py'),
                '--collection', str(self.collection),
                '--evidence-dir', str(self.root / 'raw'),
                '--out', str(out)]
        first = subprocess.run(args, capture_output=True, text=True,
                               encoding='utf-8', cwd=str(ROOT), check=False)
        self.assertEqual(first.returncode, 0, first.stderr)
        second = subprocess.run(args, capture_output=True, text=True,
                                encoding='utf-8', cwd=str(ROOT), check=False)
        self.assertEqual(second.returncode, 2)
        self.assertIn('未覆盖', second.stderr)

    def test_summary_reports_structure_only_boundary(self):
        library, _ = self.build()
        summary = official_library_summary(library)
        self.assertEqual(summary['self_collected_sources'], 3)
        self.assertEqual(summary['authorized_sources'], 0)
        self.assertFalse(summary['raw_content_fields_allowed'])
        self.assertTrue(summary['structure_only_boundary'])
        self.assertTrue(summary['semantic_copy_review_required'])

    # ------------------------------------------------------------------ 真实产物
    def test_real_library_validates_when_present(self):
        if not REAL_LIBRARY.is_file():
            self.skipTest(f'真实参考库尚未构建：{REAL_LIBRARY}')
        library = json.loads(REAL_LIBRARY.read_text(encoding='utf-8'))
        validated = validate_official_library(library)
        self.assertEqual(validated['status'], 'active_self_collected')
        self.assertGreaterEqual(len(validated['sources']), 8)
        self.assertGreaterEqual(len(validated['patterns']), 3)
        summary = official_library_summary(validated)
        self.assertEqual(summary['authorized_sources'], 0)
        self.assertFalse(summary['raw_content_fields_allowed'])
        for source in validated['sources']:
            self.assertEqual(source['rights_status'], 'self_collected_public')
            self.assertIs(source['provenance']['verified'], False)


if __name__ == '__main__':
    unittest.main()
