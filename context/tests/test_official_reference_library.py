from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from context.official_reference_library import (
    GRANT_REGISTRY_SCHEMA,
    OFFICIAL_REFERENCE_SCHEMA,
    build_empty_official_library,
    official_library_summary,
    sign_grant_registry,
    validate_official_library,
    validate_grant_registry,
)

ROOT = Path(__file__).resolve().parents[2]
TEST_KEY = 'test-only-official-reference-key-32bytes-minimum'
EVIDENCE_SHA256 = 'a' * 64


def grant() -> dict:
    return {
        'authorization_ref': 'AUTH-TEST-001',
        'source_ref_id': 'official_test_article',
        'source_type': 'official_article',
        'url': 'https://example.com/official/test',
        'rights_status': 'authorized_structure_only',
        'granted_by': '权利方测试账户',
        'granted_at': '2026-11-24T09:00:00+08:00',
        'scope': ['structure_only'],
        'evidence_sha256': EVIDENCE_SHA256,
    }


def signed_registry() -> dict:
    return sign_grant_registry([grant()], TEST_KEY)


def authorized_library() -> dict:
    library = build_empty_official_library()
    library.update({
        'status': 'active',
        'note': '测试用授权元数据；不含原文字段或图片。',
        'sources': [{
            'ref_id': 'official_test_article',
            'source_type': 'official_article',
            'title': '测试官方文章',
            'url': 'https://example.com/official/test',
            'observed_at': '2026-11-25T09:00:00+08:00',
            'rights_status': 'authorized_structure_only',
            'authorization': {
                'authorization_ref': 'AUTH-TEST-001',
                'granted_by': '权利方测试账户',
                'granted_at': '2026-11-24T09:00:00+08:00',
                'scope': ['structure_only'],
                'evidence_sha256': EVIDENCE_SHA256,
            },
            'structure_notes': ['先给结论，再列三个要点，最后说明边界'],
            'usage_boundary': '仅内部参考结构；不得复制原文、标题或图片。',
        }],
        'patterns': [{
            'id': 'test_three_point_structure',
            'name': '三点式结构',
            'source_refs': ['official_test_article'],
            'structure': '结论—要点—边界',
            'rhythm': '短句开头，中段展开，结尾克制',
            'apply_keywords': ['公告', '更新'],
            'do_not_copy': ['官方原文', '官方图片', '活动奖励措辞'],
        }],
    })
    return library


def validate(library: dict) -> dict:
    return validate_official_library(
        library, grant_registry=signed_registry(), grant_key=TEST_KEY)


class OfficialReferenceLibraryTests(unittest.TestCase):
    def test_empty_library_is_honestly_pending(self):
        summary = official_library_summary(build_empty_official_library())
        self.assertEqual(summary['status'], 'pending_authorization')
        self.assertEqual(summary['authorized_sources'], 0)
        self.assertFalse(summary['official_sources_registered'])
        self.assertFalse(summary['raw_content_fields_allowed'])

    def test_valid_signed_structure_library(self):
        validated = validate(authorized_library())
        self.assertEqual(validated['schema'], OFFICIAL_REFERENCE_SCHEMA)
        self.assertEqual(len(validated['sources']), 1)
        self.assertEqual(len(validated['patterns']), 1)

    def test_self_declared_authorization_without_registry_is_rejected(self):
        library = authorized_library()
        library['sources'][0]['rights_status'] = 'authorized_internal_reference'
        library['sources'][0]['authorization']['scope'] = ['derivative_work']
        library['sources'][0]['authorization']['authorization_ref'] = 'FORGED-NOT-A-REAL-GRANT'
        with self.assertRaisesRegex(ValueError, '独立签名'):
            validate_official_library(library)

    def test_forged_registry_signature_is_rejected(self):
        registry = signed_registry()
        registry['signature'] = 'hmac-sha256:' + '0' * 64
        with self.assertRaisesRegex(ValueError, '签名无效'):
            validate_grant_registry(registry, TEST_KEY)

    def test_source_must_match_signed_grant_fields(self):
        for field, value in (('url', 'https://example.com/other'),
                             ('source_type', 'official_activity'),
                             ('evidence_sha256', 'b' * 64)):
            library = authorized_library()
            if field == 'evidence_sha256':
                library['sources'][0]['authorization'][field] = value
            else:
                library['sources'][0][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, '不匹配'):
                validate(library)

    def test_unauthorized_rights_are_rejected(self):
        library = authorized_library()
        library['sources'][0]['rights_status'] = 'public_observation_not_official'
        with self.assertRaisesRegex(ValueError, '未证明授权'):
            validate(library)

    def test_missing_or_invalid_evidence_digest_is_rejected(self):
        library = authorized_library()
        del library['sources'][0]['authorization']['evidence_sha256']
        with self.assertRaisesRegex(ValueError, 'evidence_sha256'):
            validate(library)
        library = authorized_library()
        library['sources'][0]['authorization']['evidence_sha256'] = {'raw': 'secret'}
        with self.assertRaisesRegex(ValueError, 'evidence_sha256'):
            validate(library)

    def test_structure_only_scope_is_exact(self):
        library = authorized_library()
        library['sources'][0]['authorization']['scope'] = ['structure_only', 'quote']
        with self.assertRaisesRegex(ValueError, 'scope'):
            validate(library)

    def test_pattern_derivation_requires_explicit_scope(self):
        library = authorized_library()
        library['sources'][0]['rights_status'] = 'authorized_internal_reference'
        library['sources'][0]['authorization']['scope'] = ['quote']
        quote_grant = grant()
        quote_grant['rights_status'] = 'authorized_internal_reference'
        quote_grant['scope'] = ['quote']
        registry = sign_grant_registry([quote_grant], TEST_KEY)
        with self.assertRaisesRegex(ValueError, '结构/派生模式权限'):
            validate_official_library(library, grant_registry=registry, grant_key=TEST_KEY)

        library['sources'][0]['authorization']['scope'] = ['derivative_work']
        derivative_grant = {**quote_grant, 'scope': ['derivative_work']}
        registry = sign_grant_registry([derivative_grant], TEST_KEY)
        validated = validate_official_library(
            library, grant_registry=registry, grant_key=TEST_KEY)
        self.assertEqual(validated['status'], 'active')

    def test_raw_copy_and_images_are_rejected(self):
        for field in ('raw_text', 'excerpt', 'image_base64', 'local_path'):
            library = authorized_library()
            library['sources'][0][field] = 'must not enter'
            with self.subTest(field=field), self.assertRaises(ValueError):
                validate(library)
        library = authorized_library()
        library['patterns'][0]['example_copy'] = 'must not enter'
        with self.assertRaisesRegex(ValueError, 'example_copy'):
            validate(library)

    def test_nested_evidence_note_cannot_smuggle_secrets(self):
        library = authorized_library()
        library['sources'][0]['authorization']['evidence_note'] = {
            'raw_response': {'access_token': 'SECRET', 'article': 'RAW'}}
        with self.assertRaisesRegex(ValueError, '未声明字段'):
            validate(library)

    def test_unknown_fields_cannot_smuggle_content(self):
        library = authorized_library()
        library['sources'][0]['article_text'] = 'must not enter'
        with self.assertRaisesRegex(ValueError, '未声明字段'):
            validate(library)

    def test_secret_markers_and_oversized_free_text_are_rejected(self):
        for secret in ('Authorization: Bearer SECRET-TOKEN',
                       'access_token = SECRET', 'access token：SECRET',
                       'access_token＝SECRET', 'api_key＝SECRET', 'token＝SECRET',
                       'access＿token＝SECRET', 'api_key=SECRET', 'token=SECRET',
                       '令牌＝SECRET', '密钥＝SECRET', '密码＝SECRET',
                       'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturevalue'):
            library = authorized_library()
            library['patterns'][0]['rhythm'] = secret
            with self.subTest(secret=secret), self.assertRaisesRegex(ValueError, '疑似令牌'):
                validate(library)
        library = authorized_library()
        library['patterns'][0]['structure'] = 'x' * 401
        with self.assertRaisesRegex(ValueError, '400'):
            validate(library)

    def test_url_query_tokens_are_rejected(self):
        library = authorized_library()
        library['sources'][0]['url'] = 'https://example.com/official/test?utm_source=test'
        with self.assertRaisesRegex(ValueError, '查询参数'):
            validate(library)

    def test_patterns_must_reference_known_authorized_sources(self):
        library = authorized_library()
        library['patterns'][0]['source_refs'] = ['unknown']
        with self.assertRaisesRegex(ValueError, '未知来源'):
            validate(library)

    def test_expired_authorization_is_rejected(self):
        library = authorized_library()
        library['sources'][0]['authorization']['expires_at'] = '2026-11-24T09:00:00+08:00'
        with self.assertRaisesRegex(ValueError, '已过期'):
            validate(library)

    def test_pending_library_cannot_claim_content(self):
        library = build_empty_official_library()
        library['sources'] = authorized_library()['sources']
        with self.assertRaisesRegex(ValueError, 'pending_authorization'):
            validate_official_library(library)

    def test_active_library_requires_sources_and_patterns(self):
        library = build_empty_official_library()
        library['status'] = 'active'
        with self.assertRaisesRegex(ValueError, 'active'):
            validate_official_library(library)

    def test_cli_initializes_and_checks_empty_without_network(self):
        with tempfile.TemporaryDirectory(prefix='v4-official-ref-') as tmp:
            output = Path(tmp) / 'official.json'
            command = [sys.executable, '-X', 'utf8',
                       str(ROOT / 'scripts' / 'import_official_references.py')]
            initialized = subprocess.run(command + ['--init', str(output)],
                                         capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(initialized.returncode, 0, initialized.stderr)
            checked = subprocess.run(command + ['--check', str(output)],
                                     capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertEqual(json.loads(checked.stdout)['authorized_sources'], 0)
            refused = subprocess.run(command + ['--init', str(output)],
                                     capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(refused.returncode, 2)

    def test_cli_nonempty_import_requires_signed_registry(self):
        with tempfile.TemporaryDirectory(prefix='v4-official-ref-') as tmp:
            source = Path(tmp) / 'candidate.json'
            output = Path(tmp) / 'official.json'
            source.write_text(json.dumps(authorized_library(), ensure_ascii=False), encoding='utf-8')
            result = subprocess.run([
                sys.executable, '-X', 'utf8',
                str(ROOT / 'scripts' / 'import_official_references.py'),
                '--input', str(source), '--output', str(output),
            ], capture_output=True, text=True, encoding='utf-8')
            self.assertEqual(result.returncode, 2)
            self.assertFalse(output.exists())

    def test_cli_valid_signed_import_and_bad_signature(self):
        with tempfile.TemporaryDirectory(prefix='v4-official-ref-') as tmp:
            root = Path(tmp)
            source = root / 'candidate.json'; output = root / 'official.json'
            registry_path = root / 'grants.json'
            source.write_text(json.dumps(authorized_library(), ensure_ascii=False), encoding='utf-8')
            registry_path.write_text(json.dumps(signed_registry(), ensure_ascii=False), encoding='utf-8')
            command = [sys.executable, '-X', 'utf8',
                       str(ROOT / 'scripts' / 'import_official_references.py'),
                       '--input', str(source), '--output', str(output),
                       '--grants', str(registry_path)]
            env = {
                **os.environ,
                'V4_OFFICIAL_REFERENCE_GRANT_KEY': TEST_KEY,
                'V4_OFFICIAL_REFERENCE_REGISTRY_SHA256':
                    hashlib.sha256(registry_path.read_bytes()).hexdigest(),
            }
            valid = subprocess.run(command, capture_output=True, text=True,
                                   encoding='utf-8', env=env)
            self.assertEqual(valid.returncode, 0, valid.stderr)
            self.assertTrue(output.is_file())
            output.unlink()
            env['V4_OFFICIAL_REFERENCE_REGISTRY_SHA256'] = '0' * 64
            stale = subprocess.run(command, capture_output=True, text=True,
                                   encoding='utf-8', env=env)
            self.assertEqual(stale.returncode, 2)
            self.assertFalse(output.exists())
            env['V4_OFFICIAL_REFERENCE_REGISTRY_SHA256'] = '不是十六进制'
            malformed = subprocess.run(command, capture_output=True, text=True,
                                       encoding='utf-8', env=env)
            self.assertEqual(malformed.returncode, 2)
            self.assertNotIn('Traceback', malformed.stderr)
            self.assertFalse(output.exists())
            env['V4_OFFICIAL_REFERENCE_REGISTRY_SHA256'] = (
                hashlib.sha256(registry_path.read_bytes()).hexdigest())
            forged = signed_registry(); forged['signature'] = 'hmac-sha256:' + '0' * 64
            registry_path.write_text(json.dumps(forged), encoding='utf-8')
            env['V4_OFFICIAL_REFERENCE_REGISTRY_SHA256'] = (
                hashlib.sha256(registry_path.read_bytes()).hexdigest())
            invalid = subprocess.run(command, capture_output=True, text=True,
                                     encoding='utf-8', env=env)
            self.assertEqual(invalid.returncode, 2)
            self.assertFalse(output.exists())

    def test_signing_cli_requires_secret_and_signs_without_storing_it(self):
        with tempfile.TemporaryDirectory(prefix='v4-official-ref-') as tmp:
            root = Path(tmp); source = root / 'unsigned.json'; output = root / 'signed.json'
            source.write_text(json.dumps({
                'schema': GRANT_REGISTRY_SCHEMA, 'grants': [grant()],
            }, ensure_ascii=False), encoding='utf-8')
            command = [sys.executable, '-X', 'utf8',
                       str(ROOT / 'scripts' / 'sign_official_reference_grants.py'),
                       '--input', str(source), '--output', str(output)]
            env = {key: value for key, value in os.environ.items()
                   if key != 'V4_OFFICIAL_REFERENCE_GRANT_KEY'}
            missing = subprocess.run(command, capture_output=True, text=True,
                                     encoding='utf-8', env=env)
            self.assertEqual(missing.returncode, 2)
            self.assertFalse(output.exists())
            env['V4_OFFICIAL_REFERENCE_GRANT_KEY'] = TEST_KEY
            signed = subprocess.run(command, capture_output=True, text=True,
                                    encoding='utf-8', env=env)
            self.assertEqual(signed.returncode, 0, signed.stderr)
            payload = output.read_text(encoding='utf-8')
            self.assertNotIn(TEST_KEY, payload)
            self.assertEqual(len(validate_grant_registry(
                json.loads(payload), TEST_KEY)), 1)


if __name__ == '__main__':
    unittest.main()
