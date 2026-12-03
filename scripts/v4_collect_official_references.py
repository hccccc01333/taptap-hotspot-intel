"""Build a self-collected official reference library from our own captures.

The operator collects public official pages itself with the existing browser
acquisition layer.  This script consumes the resulting ``evidence.json`` files
and writes ONLY provenance plus structural notes — no article text, no images,
no rights claims.  A self-collected public page supports structure/rhythm study;
it never becomes a rights grant or an authorization to copy.

Manifest shape::

    {"schema":"v4-official-collection-manifest-v0.1","pages":[
      {"ref_id":"official_x","source_type":"official_article",
       "title":"公开官方页面标题","url":"https://www.taptap.cn/moment/...",
       "source_account":"官方账号名","evidence_path":"captures/event/evidence.json",
       "collection_method":"public_browser_observation"}]}

Usage::

    python -X utf8 scripts/v4_collect_official_references.py \
        --manifest <manifest.json> --output data/v4/reference_libraries/official.self.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.delivery_review import is_safe_event_id  # noqa: E402
from context.engine import browser_page_version  # noqa: E402
from context.file_io import atomic_write_json, output_lock  # noqa: E402
from context.official_reference_library import (  # noqa: E402
    SELF_COLLECTED_RIGHTS,
    validate_official_library,
)

MANIFEST_SCHEMA = 'v4-official-collection-manifest-v0.1'
TZ = timezone(timedelta(hours=8))
SOURCE_TYPES = ('official_article', 'official_activity', 'official_brand',
                'official_guideline')
BOUNDARY = ('仅参考结构与节奏，不得复制原文、标题措辞、图片或奖励表述；'
            '自采集公开页面不构成版权授权，使用前仍需独立事实核验。')


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec='seconds')


def _load_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError(f'{path}: 必须是 JSON 对象')
    return value


def _canonical_url(value: Any) -> str:
    text = str(value or '').strip().lower()
    if not text.startswith('https://'):
        return ''
    return text.split('?', 1)[0].split('#', 1)[0].rstrip('/')


def _structural_notes(body: str) -> list[str]:
    """Derive non-verbatim structure descriptors; never emit article text."""
    lines = [line.strip() for line in str(body or '').splitlines() if line.strip()]
    if not lines:
        raise ValueError('采集正文为空，无法登记结构')
    paragraphs = len(lines)
    tag_lines = sum(1 for line in lines if line.startswith('#'))
    numeric_lines = sum(1 for line in lines if re.search(r'\d', line))
    first = min(len(lines[0]), 200)
    notes = [f'正文含{paragraphs}个非空文本行']
    if first <= 20:
        notes.append('首行为短标题式陈述')
    elif first <= 60:
        notes.append('首行为中等长度的主题陈述')
    else:
        notes.append('首行为展开式主题陈述')
    if tag_lines:
        notes.append(f'末尾含{tag_lines}行话题标签')
    if numeric_lines >= 2:
        notes.append('正文含多处数字或日期信息')
    notes.append('事实细节需回到来源页面逐字核验')
    return notes[:8]


def build_library(manifest_path: str | Path) -> dict[str, Any]:
    manifest_path = Path(manifest_path)
    manifest = _load_json(manifest_path)
    if manifest.get('schema') != MANIFEST_SCHEMA:
        raise ValueError('manifest schema 不支持')
    pages = manifest.get('pages')
    if not isinstance(pages, list) or not pages:
        raise ValueError('manifest.pages 必须是非空数组')
    sources: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(pages):
        label = f'pages[{index}]'
        if not isinstance(item, dict):
            raise ValueError(f'{label} 必须是对象')
        ref_id = str(item.get('ref_id') or '')
        if not is_safe_event_id(ref_id) or ref_id in seen:
            raise ValueError(f'{label}.ref_id 非法或重复')
        seen.add(ref_id)
        source_type = item.get('source_type')
        if source_type not in SOURCE_TYPES:
            raise ValueError(f'{label}.source_type 非法')
        url = str(item.get('url') or '')
        if _canonical_url(url) != _canonical_url(url.lower()):
            raise ValueError(f'{label}.url 格式非法')
        evidence_path = Path(str(item.get('evidence_path') or ''))
        if not evidence_path.is_absolute():
            evidence_path = (manifest_path.parent / evidence_path).resolve()
        evidence = _load_json(evidence_path)
        event = evidence.get('event') if isinstance(evidence.get('event'), dict) else {}
        article = evidence.get('article') if isinstance(evidence.get('article'), dict) else {}
        body = str(article.get('body') or '')
        if _canonical_url(event.get('url')) != _canonical_url(url) or \
                _canonical_url(article.get('url')) != _canonical_url(url):
            raise ValueError(f'{label} evidence URL 与 manifest 不一致')
        acquisition = evidence.get('acquisition')
        if not isinstance(acquisition, dict):
            raise ValueError(f'{label} evidence 缺少 acquisition 溯源')
        page_version = browser_page_version(acquisition, body)
        captures = acquisition.get('captures') or []
        capture_id = str(captures[0].get('capture_id') or '') if captures else ''
        if not capture_id:
            raise ValueError(f'{label} acquisition 缺少 capture_id')
        method = str(item.get('collection_method') or 'public_browser_observation')
        if method not in ('public_browser_observation', 'public_http_observation'):
            raise ValueError(f'{label}.collection_method 非法')
        sources.append({
            'ref_id': ref_id,
            'source_type': source_type,
            'title': str(item.get('title') or '').strip(),
            'url': _canonical_url(url),
            'observed_at': str(article.get('fetched_at') or item.get('observed_at') or ''),
            'rights_status': SELF_COLLECTED_RIGHTS,
            'structure_notes': _structural_notes(body),
            'usage_boundary': BOUNDARY,
            'provenance': {
                'page_version': page_version,
                'capture_id': capture_id,
                'body_sha256': hashlib.sha256(body.encode('utf-8')).hexdigest(),
                'collected_at': str(article.get('fetched_at') or _now()),
                'collection_method': method,
                'verified': False,
                'source_account': str(item.get('source_account') or '').strip(),
            },
        })
    patterns = [{
        'id': 'self_collected_structure_rhythm',
        'name': '自采集公开页面的结构与节奏（仅参考）',
        'source_refs': [source['ref_id'] for source in sources],
        'structure': '公开页面按主题陈述—细节展开—边界/标签的顺序组织；仅作结构参考。',
        'rhythm': '先给主题，再列细节，末尾克制收束；不得复制原文措辞。',
        'apply_keywords': ['公开页面', '活动说明', '官方账号'],
        'do_not_copy': ['原文句子', '标题措辞', '图片', '活动奖励表述'],
    }]
    library = {
        'schema': 'taptap-official-reference-library-v0.1',
        'status': 'active_self_collected',
        'generated_at': _now(),
        'note': ('自采集公开官方页面参考库：来源溯源自采集证据，仅结构/节奏参考；'
                 '不声称版权授权，不存储原文或图片，使用前需独立核验。'),
        'sources': sources,
        'patterns': patterns,
    }
    return validate_official_library(library)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--manifest', required=True, help='自采集清单 JSON')
    parser.add_argument('--output', required=True, help='输出官方参考库 JSON')
    parser.add_argument('--force', action='store_true', help='允许覆盖已存在的输出')
    args = parser.parse_args(argv)
    try:
        library = build_library(args.manifest)
        output = Path(args.output)
        with output_lock(output.parent):
            if output.exists() and not args.force:
                raise ValueError(f'输出已存在，未覆盖：{output}')
            atomic_write_json(output, library)
        print(json.dumps({'output': str(output), 'status': library['status'],
                          'sources': len(library['sources']),
                          'patterns': len(library['patterns'])}, ensure_ascii=False))
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f'自采集官方库构建失败：{error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
