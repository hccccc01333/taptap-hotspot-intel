"""自采集官方参考库契约与构建脚本测试（不联网、不调模型）。"""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from context.official_reference_library import (
    official_library_summary,
    validate_official_library,
)

ROOT = Path(__file__).resolve().parents[2]
URL = 'https://www.taptap.cn/moment/873976126270079622'
BODY = ('无内购、无广告、完全免费，为什么这款游戏被称为音游天花板？\n'
        '11/235456 次播放综合\n#宝藏游戏安利派对 #发现好游戏 #游戏推荐\n表情回应')
VERSION = 'sha256:' + hashlib.sha256(
    ''.join(BODY.splitlines()).encode('utf-8')).hexdigest()


def self_collected_library() -> dict:
    library = {
        'schema': 'taptap-official-reference-library-v0.1',
        'status': 'active_self_collected',
        'generated_at': '2026-11-27T10:00:00+08:00',
        'note': '自采集公开官方页面参考库；仅结构/节奏参考，不复制原文。',
        'sources': [{
            'ref_id': 'official_phigros',
            'source_type': 'official_article',
            'title': '公开官方页面标题',
            'url': URL,
            'observed_at': '2026-11-26T12:16:24+0800',
            'rights_status': 'self_collected_public',
            'structure_notes': ['首行为短标题式陈述', '末尾含话题标签行'],
            'usage_boundary': '仅参考结构与节奏，不得复制原文、图片或奖励措辞。',
            'provenance': {
                'page_version': VERSION,
                'capture_id': 'capture_test_001',
                'body_sha256': hashlib.sha256(BODY.encode('utf-8')).hexdigest(),
                'collected_at': '2026-11-26T12:16:24+0800',
                'collection_method': 'public_browser_observation',
                'verified': False,
                'source_account': 'Phigros 官方账号',
            },
        }],
        'patterns': [{
            'id': 'self_structure',
            'name': '自采集结构参考',
            'source_refs': ['official_phigros'],
            'structure': '主题—细节—标签',
            'rhythm': '先主题后展开',
            'apply_keywords': ['公开页面'],
            'do_not_copy': ['原文', '图片'],
        }],
    }
    return library


class SelfCollectedLibraryTests(unittest.TestCase):
    def test_self_collected_library_needs_no_grant(self):
        validated = validate_official_library(self_collected_library())
        self.assertEqual(validated['status'], 'active_self_collected')
        summary = official_library_summary(validated)
        self.assertEqual(summary['self_collected_sources'], 1)
        self.assertEqual(summary['authorized_sources'], 0)
        self.assertTrue(summary['structure_only_boundary'])
        self.assertFalse(summary['raw_content_fields_allowed'])

    def test_self_collected_cannot_claim_authorization(self):
        library = self_collected_library()
        library['sources'][0]['authorization'] = {'authorization_ref': 'FORGED'}
        with self.assertRaisesRegex(ValueError, '不得填写 authorization'):
            validate_official_library(library)

    def test_provenance_verified_true_is_rejected(self):
        library = self_collected_library()
        library['sources'][0]['provenance']['verified'] = True
        with self.assertRaisesRegex(ValueError, 'verified 必须为 false'):
            validate_official_library(library)

    def test_usage_boundary_must_state_structure_only_and_no_copy(self):
        library = self_collected_library()
        library['sources'][0]['usage_boundary'] = '公开页面可以自由转载'
        with self.assertRaisesRegex(ValueError, 'usage_boundary'):
            validate_official_library(library)

    def test_grant_inputs_are_rejected_for_self_collected(self):
        from context.official_reference_library import sign_grant_registry
        key = 'test-only-official-reference-key-32bytes-minimum'
        grant = {
            'authorization_ref': 'AUTH-TEST-001', 'source_ref_id': 'official_phigros',
            'source_type': 'official_article', 'url': URL,
            'rights_status': 'authorized_structure_only', 'granted_by': '测试方',
            'granted_at': '2026-11-24T09:00:00+08:00', 'scope': ['structure_only'],
            'evidence_sha256': 'a' * 64,
        }
        with self.assertRaisesRegex(ValueError, '不接受授权签名'):
            validate_official_library(self_collected_library(),
                                      grant_registry=sign_grant_registry([grant], key),
                                      grant_key=key)

    def test_collect_script_builds_library_without_raw_text(self):
        with tempfile.TemporaryDirectory(prefix='v4-self-collect-') as tmp:
            root = Path(tmp)
            captures = root / 'captures' / 'official_page'
            captures.mkdir(parents=True)
            evidence = {
                'event': {'event_id': 'official_page', 'url': URL},
                'article': {'body': BODY, 'url': URL,
                            'fetched_at': '2026-11-26T12:16:24+0800'},
                'acquisition': {
                    'schema': 'v4-business-acquisition-v0.1',
                    'page_version': VERSION,
                    'body_sha256': hashlib.sha256(BODY.encode('utf-8')).hexdigest(),
                    'captures': [{'capture_id': 'capture_test_001',
                                  'page_version': VERSION}],
                },
            }
            (captures / 'evidence.json').write_text(
                json.dumps(evidence, ensure_ascii=False), encoding='utf-8')
            manifest = root / 'manifest.json'
            manifest.write_text(json.dumps({
                'schema': 'v4-official-collection-manifest-v0.1',
                'pages': [{
                    'ref_id': 'official_phigros', 'source_type': 'official_article',
                    'title': '公开官方页面标题', 'url': URL,
                    'source_account': 'Phigros 官方账号',
                    'evidence_path': 'captures/official_page/evidence.json',
                    'collection_method': 'public_browser_observation',
                }],
            }, ensure_ascii=False), encoding='utf-8')
            output = root / 'official.self.json'
            import subprocess
            import sys
            result = subprocess.run(
                [sys.executable, '-X', 'utf8',
                 str(ROOT / 'scripts' / 'v4_collect_official_references.py'),
                 '--manifest', str(manifest), '--output', str(output)],
                capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(result.returncode, 0, result.stderr)
            library = json.loads(output.read_text(encoding='utf-8'))
            self.assertEqual(library['status'], 'active_self_collected')
            serialized = output.read_text(encoding='utf-8')
            self.assertNotIn(BODY, serialized)
            self.assertNotIn('无内购、无广告', serialized)
            source = library['sources'][0]
            self.assertEqual(source['provenance']['page_version'], VERSION)
            self.assertEqual(len(source['structure_notes']) >= 2, True)
            self.assertTrue(all('结构' in source['usage_boundary']
                                and '不得' in source['usage_boundary']
                                for _ in [0]))


if __name__ == '__main__':
    unittest.main()
