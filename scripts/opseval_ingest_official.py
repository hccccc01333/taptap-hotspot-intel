# -*- coding: utf-8 -*-
"""Ingest real TapTap official public handbooks into the OpsEval knowledge store.

Reads the PRIVATE local captures under docs_local/ops-eval-spec-20261127/
(no raw article body enters a deliverable), feeds their visible text through
the real OfficialCrawler code path, verifies every verbatim quote against the
captured body hash, and appends only verified evidence to the append-only store.

Usage:
    python -X utf8 scripts/opseval_ingest_official.py --dry
    python -X utf8 scripts/opseval_ingest_official.py
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKSPACE))

from ops_eval.knowledge.evidence_verifier import EvidenceVerifier  # noqa: E402
from ops_eval.knowledge.official_crawler import (  # noqa: E402
    OFFICIAL_HANDBOOK_PATHS, OfficialCrawler, resolve_official_url,
)
from ops_eval.knowledge.rule_extractor import RuleExtractor  # noqa: E402
from ops_eval.schemas import G1  # noqa: E402
from ops_eval.store import OpsEvalStore  # noqa: E402

CAPTURE_DIR = WORKSPACE / 'docs_local' / 'ops-eval-spec-20261127' / 'official-capture'
STORE_PATH = WORKSPACE / 'data' / 'ops_eval' / 'opseval.sqlite'

KEYWORDS: dict[str, tuple[str, ...]] = {
    'teaser_reserve': ('免费资源位', '预约', '首页推荐', '申请', '曝光', '无需申请'),
    'events': ('今日游戏', '社区活动', '首发', '曝光', '申请', '资源位'),
    'long_term': ('活动中心', '曝光', '签到', '礼包', '游戏内活动', '资源位'),
    'advanced_community': ('社区', '运营', '活动', '内容', '玩家'),
}
KB_FOR: dict[str, str] = {
    'teaser_reserve': 'PlatformKB',
    'events': 'ActivityKB',
    'long_term': 'OperationKB',
    'advanced_community': 'ContentKB',
}


def _visible_text(html: str) -> str:
    text = re.sub(r'<script[\s\S]*?</script>', ' ', html)
    text = re.sub(r'<style[\s\S]*?</style>', ' ', text)
    text = re.sub(r'<[^>]+>', ' ', text)
    import html as html_mod
    text = html_mod.unescape(text)
    return re.sub(r'\s+', ' ', text).strip()


def _load_captures() -> tuple[dict[str, str], dict[str, str]]:
    """Return url -> visible text and url -> raw html sha256."""
    texts: dict[str, str] = {}
    raw_hashes: dict[str, str] = {}
    for key in OFFICIAL_HANDBOOK_PATHS:
        path = CAPTURE_DIR / f'{key}.html'
        if not path.is_file():
            raise FileNotFoundError(f'缺少本地私有抓取文件: {path}')
        raw = path.read_text(encoding='utf-8')
        url = resolve_official_url(key)
        texts[url] = _visible_text(raw)
        raw_hashes[url] = hashlib.sha256(raw.encode('utf-8')).hexdigest()
    return texts, raw_hashes


def run(*, dry: bool) -> int:
    texts, raw_hashes = _load_captures()
    fetcher = lambda url: texts[url]  # noqa: E731 — explicit opt-in, local capture only
    crawler = OfficialCrawler(fetcher)
    verifier = EvidenceVerifier()
    extractor = RuleExtractor()
    store = None if dry else OpsEvalStore(STORE_PATH)

    manifest: dict[str, object] = {
        'schema': 'opseval-official-ingest-v0.1',
        'captured_at': datetime.now(timezone.utc).isoformat(),
        'scope_note': '面向游戏开发者的公开指南，不是 TapTap 内部运营手册；仅作结构/规则溯源，不是版权授权。',
        'source': 'self_collected_public_official_docs',
        'handbooks': [],
    }
    total_records = total_rules = total_verified = 0
    for key in OFFICIAL_HANDBOOK_PATHS:
        url = resolve_official_url(key)
        result = crawler.collect_official(
            key, keywords=KEYWORDS[key], max_quotes=8, max_chars=240)
        assert result.assert_no_raw_body(texts[url]), '原始正文泄漏到交付物'
        verified_evidence = []
        for ev in result.evidence:
            # Site navigation/header text matched by generic keywords is not a
            # business rule; drop it before verification and storage.
            if any(marker in ev.quote for marker in
                   ('跳到主要内容', 'Skip to main content', '文档首页', 'Help Document')):
                continue
            check = verifier.verify(ev, body=texts[url], expected_url=url)
            if check.status != 'verified':
                continue
            from ops_eval.knowledge.utils import replace_evidence_status
            verified_evidence.append(replace_evidence_status(ev, 'verified'))
        total_verified += len(verified_evidence)
        records, rules = [], []
        for index, ev in enumerate(verified_evidence):
            record = crawler.to_record(
                type('R', (), {'evidence': verified_evidence, 'url': url})(),
                index, f'opseval-official-{key}-{index:02d}', KB_FOR[key],
                note=f'官方公开手册逐字片段（{key}）', version='v1',
                evidence_grade=G1)
            records.append(record)
            for rule in extractor.extract(ev):
                rules.append(rule)
        if store is not None:
            for record in records:
                store.append('operation_knowledge', record_id=record.record_id,
                             kb=record.kb, version=record.version, body=record.as_dict())
            # One evidence row per verified quote, not per record.
            for index, ev in enumerate(verified_evidence):
                store.append('knowledge_evidence',
                             evidence_id=f'opseval-official-{key}-e{index:02d}',
                             record_id=f'opseval-official-{key}-{index:02d}',
                             body=ev.as_dict())
            for rule in rules:
                # Reuse the dedicated rules table if present; otherwise the
                # knowledge table carries the executable rule verbatim.
                store.append('operation_knowledge',
                             record_id=f'rule:{rule.rule_id}:{hashlib.sha256(rule.condition.encode()).hexdigest()[:8]}',
                             kb='OperationKB', version=rule.version, body=rule.as_dict())
        total_records += len(records)
        total_rules += len(rules)
        manifest['handbooks'].append({
            'key': key, 'url': url,
            'raw_html_sha256': raw_hashes[url],
            'captured_body_sha256': result.content_sha256,
            'quotes_found': len(result.evidence),
            'quotes_verified': len(verified_evidence),
            'records': [r.as_dict() for r in records],
            'rules': [r.as_dict() for r in rules],
            'read_range': result.read_range,
        })

    manifest['totals'] = {'verified_quotes': total_verified,
                          'knowledge_records': total_records,
                          'business_rules': total_rules}
    out = CAPTURE_DIR / 'ingest-manifest.json'
    if not dry:
        out.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'dry': dry, 'totals': manifest['totals'],
                      'manifest': str(out) if not dry else None,
                      'per_handbook': [{'key': h['key'], 'found': h['quotes_found'],
                                        'verified': h['quotes_verified'],
                                        'rules': len(h['rules'])}
                                       for h in manifest['handbooks']]},
                     ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--dry', action='store_true')
    raise SystemExit(run(dry=parser.parse_args().dry))
