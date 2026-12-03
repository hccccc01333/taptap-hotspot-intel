"""Official TapTap reference library: self-collected or granted sources.

Two acquisition paths exist:
1. ``self_collected_public`` — the operator collects a public official page
   itself and registers traceable provenance (URL, observed_at, page_version,
   capture and body hash).  This is an operator-owned observation, NOT a rights
   grant: only structure/rhythm may be referenced, never raw copy or images.
2. ``authorized_*`` — a separately signed grant registry proves rights.

No raw articles, activity pages, copy, or images are bundled.  Patterns describe
structure and rhythm only.  Mechanical checks cannot prove that free text is
not copied, so semantic copy review remains part of the contract.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .delivery_review import is_safe_event_id

OFFICIAL_REFERENCE_SCHEMA = 'taptap-official-reference-library-v0.1'
GRANT_REGISTRY_SCHEMA = 'taptap-official-reference-grants-v0.1'
LIBRARY_STATUSES = ('pending_authorization', 'active', 'retired', 'active_self_collected')
SOURCE_TYPES = ('official_article', 'official_activity', 'official_brand',
                'official_guideline')
SELF_COLLECTED_RIGHTS = 'self_collected_public'
AUTHORIZED_RIGHTS = ('authorized_internal_reference', 'authorized_structure_only')
RIGHTS_STATUSES = (*AUTHORIZED_RIGHTS, SELF_COLLECTED_RIGHTS)
AUTHORIZATION_SCOPES = ('internal_reference', 'structure_only', 'quote', 'derivative_work')
PROVENANCE_FIELDS = {'page_version', 'capture_id', 'body_sha256', 'collected_at',
                     'collection_method', 'verified', 'source_account'}
FORBIDDEN_SOURCE_FIELDS = ('raw_text', 'raw_html', 'excerpt', 'content', 'body',
                           'image_data', 'image_base64', 'images', 'image_urls',
                           'local_path', 'file_path', 'access_token', 'cookie')
FORBIDDEN_PATTERN_FIELDS = ('example_copy', 'sample_text', 'raw_text', 'raw_html',
                            'image_data', 'image_base64')
LIBRARY_FIELDS = {'schema', 'status', 'generated_at', 'note', 'sources', 'patterns'}
SOURCE_FIELDS = {'ref_id', 'source_type', 'title', 'url', 'observed_at',
                 'rights_status', 'authorization', 'structure_notes', 'usage_boundary',
                 'provenance'}
AUTHORIZATION_FIELDS = {'authorization_ref', 'granted_by', 'granted_at', 'scope',
                        'expires_at', 'evidence_sha256'}
PATTERN_FIELDS = {'id', 'name', 'source_refs', 'structure', 'rhythm',
                  'apply_keywords', 'do_not_copy'}
GRANT_FIELDS = {'authorization_ref', 'source_ref_id', 'source_type', 'url',
                'rights_status', 'granted_by', 'granted_at', 'scope', 'expires_at',
                'evidence_sha256'}
GRANT_REGISTRY_FIELDS = {'schema', 'grants', 'signature'}
SECRET_PATTERNS = (
    re.compile(r'\b(?:access[\s_\uFF3F-]?token|api[\s_\uFF3F-]?key|token|secret|password|cookie|authorization)\b\s*[:：=＝]\s*\S+', re.I),
    re.compile(r'\bbearer\s+[A-Za-z0-9._~+/-]{8,}=*', re.I),
    re.compile(r'\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b'),
    re.compile(r'\b(?:sk|ghp|github_pat|xox[baprs]|AKIA)[-_][A-Za-z0-9_-]{8,}', re.I),
    re.compile(r'(?:令牌|密钥|密码)\s*[:：=＝]\s*\S+'),
)


def build_empty_official_library() -> dict[str, Any]:
    """Return an auditable empty library; this is not an official content claim."""
    return {
        'schema': OFFICIAL_REFERENCE_SCHEMA,
        'status': 'pending_authorization',
        'generated_at': datetime.now(timezone.utc).isoformat(),
        'note': '尚无登记来源；本文件仅是权限门控骨架，不代表官方规范库已建成。',
        'sources': [],
        'patterns': [],
    }


def _reject_unknown_fields(value: dict[str, Any], allowed: set[str], field: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValueError(f'{field} 含未声明字段: {unknown}')


def _required_text(value: Any, field: str, *, max_length: int = 500) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{field} 不能为空')
    text = value.strip()
    if len(text) > max_length:
        raise ValueError(f'{field} 不能超过 {max_length} 字符')
    scan_text = unicodedata.normalize('NFKC', text)
    if (any(pattern.search(scan_text) for pattern in SECRET_PATTERNS)
            or '-----begin ' in scan_text.lower() or 'raw_response' in scan_text.lower()):
        raise ValueError(f'{field} 含疑似令牌或原始响应标记')
    return text


def _string_list(value: Any, field: str, *, nonempty: bool = False,
                 max_items: int = 12, max_length: int = 240) -> list[str]:
    if not isinstance(value, list) or (nonempty and not value):
        raise ValueError(f'{field} 必须是非空数组' if nonempty else f'{field} 必须是数组')
    if len(value) > max_items:
        raise ValueError(f'{field} 不能超过 {max_items} 项')
    items = [_required_text(item, f'{field}[]', max_length=max_length) for item in value]
    if len(items) != len(set(items)):
        raise ValueError(f'{field} 不能重复')
    return items


def _iso_time(value: Any, field: str) -> str:
    text = _required_text(value, field, max_length=40)
    try:
        parsed = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError as error:
        raise ValueError(f'{field} 必须是 ISO 8601 时间') from error
    if parsed.tzinfo is None:
        raise ValueError(f'{field} 必须带时区')
    return text


def _validate_https_url(value: Any, field: str) -> str:
    url = _required_text(value, field, max_length=500)
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as error:
        raise ValueError(f'{field}.url 格式非法') from error
    if (parsed.scheme != 'https' or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment
            or port not in (None, 443)):
        raise ValueError(f'{field} 必须是公开 HTTPS 页面且不得含查询参数或片段')
    return url


def _sha256(value: Any, field: str) -> str:
    text = _required_text(value, field, max_length=64).lower()
    if not re.fullmatch(r'[0-9a-f]{64}', text):
        raise ValueError(f'{field} 必须是 64 位十六进制 SHA-256')
    return text


def _key_bytes(grant_key: str | bytes | None) -> bytes:
    if grant_key is None:
        raise ValueError('非空官方参考库必须提供可信 grant 密钥')
    key = grant_key.encode('utf-8') if isinstance(grant_key, str) else grant_key
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError('grant 密钥必须是至少 32 字节的独立秘密')
    return key


def _grant_signature(grants: list[dict[str, Any]], grant_key: str | bytes) -> str:
    payload = json.dumps(grants, ensure_ascii=False, sort_keys=True,
                         separators=(',', ':')).encode('utf-8')
    return 'hmac-sha256:' + hmac.new(_key_bytes(grant_key), payload, hashlib.sha256).hexdigest()


def _validate_grant(grant: Any, index: int) -> dict[str, Any]:
    field = f'grants[{index}]'
    if not isinstance(grant, dict):
        raise ValueError(f'{field} 必须是对象')
    _reject_unknown_fields(grant, GRANT_FIELDS, field)
    authorization_ref = _required_text(
        grant.get('authorization_ref'), f'{field}.authorization_ref', max_length=120)
    source_ref_id = _required_text(
        grant.get('source_ref_id'), f'{field}.source_ref_id', max_length=120)
    if not is_safe_event_id(authorization_ref) or not is_safe_event_id(source_ref_id):
        raise ValueError(f'{field} 的授权/来源标识不是安全标识')
    source_type = grant.get('source_type')
    if source_type not in SOURCE_TYPES:
        raise ValueError(f'{field}.source_type 不是官方来源类型')
    rights = grant.get('rights_status')
    if rights not in AUTHORIZED_RIGHTS:
        raise ValueError(f'{field}.rights_status 未证明授权')
    scope = _string_list(grant.get('scope'), f'{field}.scope',
                         nonempty=True, max_length=40)
    if any(item not in AUTHORIZATION_SCOPES for item in scope):
        raise ValueError(f'{field}.scope 含未知范围')
    if rights == 'authorized_structure_only' and scope != ['structure_only']:
        raise ValueError(f'{field} 仅结构授权时 scope 必须恰好为 structure_only')
    normalized: dict[str, Any] = {
        'authorization_ref': authorization_ref,
        'source_ref_id': source_ref_id,
        'source_type': source_type,
        'url': _validate_https_url(grant.get('url'), f'{field}.url'),
        'rights_status': rights,
        'granted_by': _required_text(
            grant.get('granted_by'), f'{field}.granted_by', max_length=160),
        'granted_at': _iso_time(grant.get('granted_at'), f'{field}.granted_at'),
        'scope': scope,
        'evidence_sha256': _sha256(
            grant.get('evidence_sha256'), f'{field}.evidence_sha256'),
    }
    if grant.get('expires_at') is not None:
        normalized['expires_at'] = _iso_time(
            grant.get('expires_at'), f'{field}.expires_at')
    return normalized


def validate_grant_registry(registry: Any,
                            grant_key: str | bytes | None) -> list[dict[str, Any]]:
    """Verify the independent registry signature and return normalized grants."""
    key = _key_bytes(grant_key)
    if not isinstance(registry, dict) or registry.get('schema') != GRANT_REGISTRY_SCHEMA:
        raise ValueError('可信 grant registry schema 非法')
    _reject_unknown_fields(registry, GRANT_REGISTRY_FIELDS, 'grant_registry')
    raw_grants = registry.get('grants')
    if not isinstance(raw_grants, list) or not raw_grants:
        raise ValueError('可信 grant registry 必须包含非空 grants')
    grants = [_validate_grant(grant, index) for index, grant in enumerate(raw_grants)]
    refs = [grant['authorization_ref'] for grant in grants]
    if len(refs) != len(set(refs)):
        raise ValueError('grant authorization_ref 不能重复')
    signature = registry.get('signature')
    expected = _grant_signature(grants, key)
    if not isinstance(signature, str) or not hmac.compare_digest(signature, expected):
        raise ValueError('可信 grant registry 签名无效；候选文件不能自证授权')
    now = datetime.now(timezone.utc)
    for grant in grants:
        granted_at = datetime.fromisoformat(grant['granted_at'].replace('Z', '+00:00'))
        if granted_at > now:
            raise ValueError(f"grant {grant['authorization_ref']} 的授权时间在未来")
        if grant.get('expires_at'):
            expires_at = datetime.fromisoformat(grant['expires_at'].replace('Z', '+00:00'))
            if expires_at <= now:
                raise ValueError(f"grant {grant['authorization_ref']} 已过期")
    return grants


def sign_grant_registry(grants: list[dict[str, Any]],
                        grant_key: str | bytes) -> dict[str, Any]:
    """Operator-side helper; the signing key must never be stored in the library."""
    if not isinstance(grants, list) or not grants:
        raise ValueError('grants 必须是非空数组')
    normalized = [_validate_grant(grant, index) for index, grant in enumerate(grants)]
    refs = [grant['authorization_ref'] for grant in normalized]
    if len(refs) != len(set(refs)):
        raise ValueError('grant authorization_ref 不能重复')
    return {
        'schema': GRANT_REGISTRY_SCHEMA,
        'grants': normalized,
        'signature': _grant_signature(normalized, grant_key),
    }


def _assert_source_granted(source: dict[str, Any],
                           grants: dict[str, dict[str, Any]]) -> None:
    authorization = source['authorization']
    grant = grants.get(authorization['authorization_ref'])
    if grant is None:
        raise ValueError(f"source {source['ref_id']} 没有可信签名授权")
    expected = {
        'source_ref_id': source['ref_id'],
        'source_type': source['source_type'],
        'url': source['url'],
        'rights_status': source['rights_status'],
        'granted_by': authorization['granted_by'],
        'granted_at': authorization['granted_at'],
        'scope': authorization['scope'],
        'evidence_sha256': authorization['evidence_sha256'],
    }
    for field, value in expected.items():
        if grant.get(field) != value:
            raise ValueError(f"source {source['ref_id']} 与可信 grant 的 {field} 不匹配")
    if grant.get('expires_at') != authorization.get('expires_at'):
        raise ValueError(f"source {source['ref_id']} 与可信 grant 的 expires_at 不匹配")


def _assert_pattern_scopes(sources: list[dict[str, Any]],
                           patterns: list[dict[str, Any]]) -> None:
    referenced = {ref for pattern in patterns for ref in pattern['source_refs']}
    for source in sources:
        if source['ref_id'] not in referenced:
            continue
        if source['rights_status'] == SELF_COLLECTED_RIGHTS:
            # 自采集公开页面只支持结构/节奏参考，不声称版权授权。
            continue
        scope = source['authorization']['scope']
        if not {'structure_only', 'derivative_work'}.intersection(scope):
            raise ValueError(
                f"source {source['ref_id']} 的授权不含结构/派生模式权限")


def _validate_provenance(value: Any, field: str) -> dict[str, Any]:
    """Validate self-collection traceability; it is evidence, not a rights grant."""
    if not isinstance(value, dict):
        raise ValueError(f'{field} 必须是对象')
    _reject_unknown_fields(value, PROVENANCE_FIELDS, field)
    page_version = _required_text(
        value.get('page_version'), f'{field}.page_version', max_length=71)
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', page_version):
        raise ValueError(f'{field}.page_version 必须是 sha256:<64 hex>')
    verified = value.get('verified')
    if verified is not False:
        raise ValueError(f'{field}.verified 必须为 false；机械采集不等于事实核验')
    return {
        'page_version': page_version,
        'capture_id': _required_text(
            value.get('capture_id'), f'{field}.capture_id', max_length=120),
        'body_sha256': _sha256(value.get('body_sha256'), f'{field}.body_sha256'),
        'collected_at': _iso_time(value.get('collected_at'), f'{field}.collected_at'),
        'collection_method': _required_text(
            value.get('collection_method'), f'{field}.collection_method', max_length=60),
        'verified': False,
        'source_account': _required_text(
            value.get('source_account'), f'{field}.source_account', max_length=120),
    }


def _validate_source(source: Any, index: int) -> dict[str, Any]:
    field = f'sources[{index}]'
    if not isinstance(source, dict):
        raise ValueError(f'{field} 必须是对象')
    for forbidden in FORBIDDEN_SOURCE_FIELDS:
        if forbidden in source:
            raise ValueError(f'{field}.{forbidden} 禁止进入官方参考库')
    _reject_unknown_fields(source, SOURCE_FIELDS, field)
    ref_id = _required_text(source.get('ref_id'), f'{field}.ref_id', max_length=120)
    if not is_safe_event_id(ref_id):
        raise ValueError(f'{field}.ref_id 不是安全标识')
    source_type = source.get('source_type')
    if source_type not in SOURCE_TYPES:
        raise ValueError(f'{field}.source_type 不是官方来源类型')
    rights = source.get('rights_status')
    if rights not in RIGHTS_STATUSES:
        raise ValueError(f'{field}.rights_status 未证明授权或不是合法自采集状态')
    normalized = copy.deepcopy(source)
    normalized.update({
        'ref_id': ref_id,
        'source_type': source_type,
        'url': _validate_https_url(source.get('url'), f'{field}.url'),
        'title': _required_text(source.get('title'), f'{field}.title', max_length=160),
        'observed_at': _iso_time(source.get('observed_at'), f'{field}.observed_at'),
        'rights_status': rights,
        'structure_notes': _string_list(
            source.get('structure_notes'), f'{field}.structure_notes',
            nonempty=True, max_items=8, max_length=240),
        'usage_boundary': _required_text(
            source.get('usage_boundary'), f'{field}.usage_boundary', max_length=300),
    })
    if rights == SELF_COLLECTED_RIGHTS:
        if 'authorization' in source:
            raise ValueError(f'{field} 自采集来源不得填写 authorization')
        normalized['provenance'] = _validate_provenance(
            source.get('provenance'), f'{field}.provenance')
        boundary = normalized['usage_boundary']
        if '结构' not in boundary or '不得' not in boundary:
            raise ValueError(f'{field}.usage_boundary 必须明确仅参考结构且禁止复制原文')
        return normalized
    authorization = source.get('authorization')
    if not isinstance(authorization, dict):
        raise ValueError(f'{field}.authorization 必须是对象')
    _reject_unknown_fields(authorization, AUTHORIZATION_FIELDS, f'{field}.authorization')
    scope = _string_list(authorization.get('scope'),
                         f'{field}.authorization.scope', nonempty=True, max_length=40)
    if any(item not in AUTHORIZATION_SCOPES for item in scope):
        raise ValueError(f'{field}.authorization.scope 含未知范围')
    if rights == 'authorized_structure_only' and scope != ['structure_only']:
        raise ValueError(f'{field} 仅结构授权时 scope 必须恰好为 structure_only')
    normalized['authorization'] = {
        'authorization_ref': _required_text(
            authorization.get('authorization_ref'),
            f'{field}.authorization.authorization_ref', max_length=120),
        'granted_by': _required_text(
            authorization.get('granted_by'),
            f'{field}.authorization.granted_by', max_length=160),
        'granted_at': _iso_time(
            authorization.get('granted_at'), f'{field}.authorization.granted_at'),
        'scope': scope,
        'evidence_sha256': _sha256(
            authorization.get('evidence_sha256'),
            f'{field}.authorization.evidence_sha256'),
    }
    if authorization.get('expires_at') is not None:
        normalized['authorization']['expires_at'] = _iso_time(
            authorization.get('expires_at'), f'{field}.authorization.expires_at')
    now = datetime.now(timezone.utc)
    granted_at = datetime.fromisoformat(
        normalized['authorization']['granted_at'].replace('Z', '+00:00'))
    if granted_at > now:
        raise ValueError(f'{field}.authorization.granted_at 不能晚于当前时间')
    if normalized['authorization'].get('expires_at'):
        expires_at = datetime.fromisoformat(
            normalized['authorization']['expires_at'].replace('Z', '+00:00'))
        if expires_at <= now:
            raise ValueError(f'{field}.authorization.expires_at 已过期')
    return normalized


def _validate_pattern(pattern: Any, index: int, source_ids: set[str]) -> dict[str, Any]:
    field = f'patterns[{index}]'
    if not isinstance(pattern, dict):
        raise ValueError(f'{field} 必须是对象')
    for forbidden in FORBIDDEN_PATTERN_FIELDS:
        if forbidden in pattern:
            raise ValueError(f'{field}.{forbidden} 禁止进入模式库')
    _reject_unknown_fields(pattern, PATTERN_FIELDS, field)
    pattern_id = _required_text(pattern.get('id'), f'{field}.id', max_length=120)
    if not is_safe_event_id(pattern_id):
        raise ValueError(f'{field}.id 不是安全标识')
    refs = _string_list(pattern.get('source_refs'), f'{field}.source_refs',
                        nonempty=True, max_length=120)
    missing = [ref for ref in refs if ref not in source_ids]
    if missing:
        raise ValueError(f'{field}.source_refs 引用未知来源: {missing}')
    return {
        'id': pattern_id,
        'name': _required_text(pattern.get('name'), f'{field}.name', max_length=160),
        'source_refs': refs,
        'structure': _required_text(
            pattern.get('structure'), f'{field}.structure', max_length=400),
        'rhythm': _required_text(
            pattern.get('rhythm'), f'{field}.rhythm', max_length=400),
        'apply_keywords': _string_list(
            pattern.get('apply_keywords', []), f'{field}.apply_keywords',
            max_items=12, max_length=60),
        'do_not_copy': _string_list(
            pattern.get('do_not_copy'), f'{field}.do_not_copy',
            nonempty=True, max_items=12, max_length=120),
    }


def validate_official_library(value: Any, *, grant_registry: Any = None,
                              grant_key: str | bytes | None = None) -> dict[str, Any]:
    """Validate schema, signed authorization, and the no-raw-field boundary."""
    if not isinstance(value, dict) or value.get('schema') != OFFICIAL_REFERENCE_SCHEMA:
        raise ValueError(f'不支持的官方参考库 schema: {value.get("schema") if isinstance(value, dict) else None}')
    _reject_unknown_fields(value, LIBRARY_FIELDS, 'library')
    status = value.get('status')
    if status not in LIBRARY_STATUSES:
        raise ValueError('官方参考库 status 非法')
    raw_sources = value.get('sources')
    raw_patterns = value.get('patterns')
    if not isinstance(raw_sources, list) or not isinstance(raw_patterns, list):
        raise ValueError('sources/patterns 必须是数组')
    sources = [_validate_source(source, index) for index, source in enumerate(raw_sources)]
    source_ids = {source['ref_id'] for source in sources}
    if len(source_ids) != len(sources):
        raise ValueError('source ref_id 不能重复')
    patterns = [_validate_pattern(pattern, index, source_ids)
                for index, pattern in enumerate(raw_patterns)]
    pattern_ids = {pattern['id'] for pattern in patterns}
    if len(pattern_ids) != len(patterns):
        raise ValueError('pattern id 不能重复')
    _assert_pattern_scopes(sources, patterns)
    if status == 'active' and (not sources or not patterns):
        raise ValueError('active 官方参考库必须有来源与模式；无来源时应为 pending_authorization')
    if status == 'active_self_collected':
        if not sources or not patterns:
            raise ValueError('active_self_collected 必须有自采集来源与结构模式')
        if any(source['rights_status'] != SELF_COLLECTED_RIGHTS for source in sources):
            raise ValueError('active_self_collected 只登记自采集公开来源')
    if status == 'pending_authorization' and (sources or patterns):
        raise ValueError('pending_authorization 不得包含来源或模式')
    if sources and status != 'active_self_collected':
        if grant_registry is None or grant_key is None:
            raise ValueError('授权模式的非空官方参考库必须提供独立签名 grant registry 与密钥')
        grants = validate_grant_registry(grant_registry, grant_key)
        grant_by_ref = {grant['authorization_ref']: grant for grant in grants}
        for source in sources:
            _assert_source_granted(source, grant_by_ref)
    if status == 'active_self_collected' and (grant_registry is not None or grant_key is not None):
        raise ValueError('active_self_collected 不接受授权签名输入；自采集溯源不等于版权授权')
    normalized = copy.deepcopy(value)
    normalized.update(status=status, sources=sources, patterns=patterns)
    normalized['generated_at'] = _iso_time(value.get('generated_at'), 'generated_at')
    normalized['note'] = _required_text(value.get('note'), 'note', max_length=600)
    return normalized


def load_official_library(path: str | Path, *, grant_registry: Any = None,
                          grant_key: str | bytes | None = None) -> dict[str, Any]:
    value = json.loads(Path(path).read_text(encoding='utf-8'))
    if isinstance(grant_registry, (str, Path)):
        grant_registry = json.loads(Path(grant_registry).read_text(encoding='utf-8'))
    return validate_official_library(value, grant_registry=grant_registry,
                                     grant_key=grant_key)


def official_library_summary(library: dict[str, Any], *, grant_registry: Any = None,
                             grant_key: str | bytes | None = None) -> dict[str, Any]:
    validated = validate_official_library(library, grant_registry=grant_registry,
                                          grant_key=grant_key)
    sources = validated['sources']
    self_collected = sum(1 for s in sources if s['rights_status'] == SELF_COLLECTED_RIGHTS)
    return {
        'schema': validated['schema'],
        'status': validated['status'],
        'authorized_sources': len(sources) - self_collected,
        'self_collected_sources': self_collected,
        'patterns': len(validated['patterns']),
        'official_sources_registered': bool(sources),
        'raw_content_fields_allowed': False,
        'semantic_copy_review_required': bool(sources),
        'structure_only_boundary': validated['status'] == 'active_self_collected',
        'note': validated['note'],
    }
