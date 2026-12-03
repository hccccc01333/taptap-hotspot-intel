"""Deterministic active re-check and replacement-evidence decisions (V4 时效性研究).

This module does not fetch pages, call models, verify facts or approve deliveries.
It compares an already stored observation with a newly captured one and decides
whether the evidence version changed, which quoted facts lost support, and which
**candidates** from the new article body might replace them. A candidate is a
traceable lead for a human reviewer, never an assertion of equivalence.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .engine import normalize, stable_id

SCHEMA = 'v4-timeliness-recheck-v0.1'
TZ = timezone(timedelta(hours=8))
MIN_OVERLAP = 12
ARTICLE_REGIONS = frozenset({'article_body', 'article', 'main_body', 'body'})
PAGE_VERSION_RE = re.compile(r'sha256:[0-9a-f]{64}')

BOUNDARIES = (
    '只比较已落盘的观察，不联网、不调用模型、不判断事实真假。',
    '替代证据只是可追溯候选，必须人工逐字确认，不等同于旧事实仍然成立。',
    '页面版本变化时旧证据不得冒充当前事实；审核状态必须由人工重新决定。',
    '信号卡保持 publication_not_authorized；本模块不授权发布或晋升策略。',
)


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec='seconds')


def canonical_url(value: Any) -> str:
    """Canonical HTTPS/HTTP URL for binding; query and fragment are ignored."""
    try:
        parts = urlsplit(str(value or ''))
    except ValueError:
        return ''
    scheme = parts.scheme.lower()
    if scheme not in ('https', 'http') or not parts.hostname:
        return ''
    default_port = 443 if scheme == 'https' else 80
    port = f':{parts.port}' if parts.port not in (None, default_port) else ''
    path = parts.path.rstrip('/') or '/'
    return urlunsplit((scheme, parts.hostname.lower() + port, path, '', ''))


def body_sha256(body: str) -> str:
    return hashlib.sha256(str(body or '').encode('utf-8')).hexdigest()


def _input_hash(value: Any) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _longest_overlap(left: str, right: str) -> int:
    """Longest common substring length; quotes are short, so O(n*m) is fine."""
    a, b = normalize(left), normalize(right)
    if not a or not b:
        return 0
    previous = [0] * (len(b) + 1)
    best = 0
    for char in a:
        current = [0]
        for index, other in enumerate(b, start=1):
            if char == other:
                value = previous[index - 1] + 1
                current.append(value)
                best = max(best, value)
            else:
                current.append(0)
        previous = current
    return best


def _capture_ids(value: Any) -> list[str]:
    items = value if isinstance(value, list) else []
    result: list[str] = []
    for item in items:
        if isinstance(item, dict) and isinstance(item.get('capture_id'), str):
            result.append(item['capture_id'])
        elif isinstance(item, str) and item:
            result.append(item)
    return result


def _replacement_candidates(fact: dict[str, Any], observed_facts: list[dict[str, Any]],
                            body: str, page_version: str, source_url: str,
                            captures: list[str]) -> list[dict[str, Any]]:
    old_quote = str(fact.get('quote') or '')
    old_text = str(fact.get('text') or '')
    body_norm = normalize(body)
    candidates: list[dict[str, Any]] = []
    for item in observed_facts:
        if not isinstance(item, dict):
            continue
        # Comments, sidebar recommendations and unknown regions are never replacements.
        if item.get('region') not in ARTICLE_REGIONS:
            continue
        quote = str(item.get('quote') or '').strip()
        if not quote or not normalize(quote) or normalize(quote) not in body_norm:
            continue
        overlap = max(_longest_overlap(old_quote, quote), _longest_overlap(old_text, quote),
                      _longest_overlap(old_quote, str(item.get('text') or '')))
        if overlap < MIN_OVERLAP:
            continue
        candidates.append({
            'fact_id': stable_id('replacement_', {'event_id': fact.get('event_id') or '',
                                                  'quote': quote,
                                                  'page_version': page_version}),
            'text': str(item.get('text') or '').strip(),
            'quote': quote,
            'relation': 'candidate_requires_human_confirmation',
            'basis': 'verbatim_quote_overlap',
            'overlap_chars': overlap,
            'verbatim_in_new_body': True,
            'region': item.get('region'),
            'source_url': source_url,
            'page_version': page_version,
            'capture_ids': list(captures),
            'verified': False,
        })
    candidates.sort(key=lambda row: (-row['overlap_chars'], -len(row['quote'])))
    return candidates[:3]


def recheck_event(*, stored: dict[str, Any] | None, observed: dict[str, Any],
                  checked_at: str | None = None) -> dict[str, Any]:
    """Compare a stored observation with a new one and return a decision report.

    ``stored``: event_detail() shape with page_version/source_url/facts.
    ``observed``: event_id, source_url, page_version, article.body, facts (each
    with text/quote/region), captures and run (executed/error/failure_stage).
    """
    stored = stored or {}
    event_id = str(observed.get('event_id') or stored.get('event_id') or '')
    article = observed.get('article') if isinstance(observed.get('article'), dict) else {}
    body = str(article.get('body') or '')
    run = observed.get('run') if isinstance(observed.get('run'), dict) else {}
    new_version = observed.get('page_version') or article.get('page_version') or ''
    old_version = stored.get('page_version') or ''
    observed_url = canonical_url(observed.get('source_url') or article.get('url'))
    stored_url = canonical_url(stored.get('source_url'))
    captured_facts = observed.get('facts') if isinstance(observed.get('facts'), list) else []
    captures = _capture_ids(observed.get('captures') or article.get('captures'))
    checked_at = checked_at or now_iso()

    binding = {
        'event_id': event_id,
        'event_id_match': bool(event_id) and event_id == stored.get('event_id'),
        'source_url': observed_url,
        'stored_source_url': stored_url,
        'url_match': bool(observed_url) and observed_url == stored_url,
        'page_version_old': old_version,
        'page_version_new': new_version,
        'body_sha256': body_sha256(body),
        'capture_ids': captures,
        'facts_source': 'observed.facts' if captured_facts else 'none_provided',
    }
    report: dict[str, Any] = {
        'schema': SCHEMA,
        'generated_at': checked_at,
        'binding': binding,
        'status': 'recheck_failed',
        'facts': [],
        'summary': {'active': 0, 'intact': 0, 'missing': 0,
                    'with_candidates': 0, 'unresolved': 0},
        'decision': {'action': 'record_failure', 'reason': '',
                     'requires_human_review': True,
                     'publication_not_authorized': True},
        'boundaries': list(BOUNDARIES),
        'input_sha256': {'stored': _input_hash(stored), 'observed': _input_hash(observed)},
    }

    def fail(reason: str) -> dict[str, Any]:
        report['decision']['reason'] = reason
        return report

    if not event_id:
        return fail('missing_event_id')
    if run.get('executed') is False or run.get('error') or run.get('failure_stage'):
        return fail('recheck_run_failed')
    if not PAGE_VERSION_RE.fullmatch(str(new_version)):
        return fail('invalid_observed_page_version')
    if not stored:
        report['status'] = 'no_stored_version'
        report['decision'].update(action='ingest_only',
                                  reason='尚无已存页面版本，先入库再进入复核队列。')
        return report
    if not binding['event_id_match'] or not binding['url_match']:
        return fail('event_or_url_binding_mismatch')
    if old_version and not PAGE_VERSION_RE.fullmatch(str(old_version)):
        return fail('invalid_stored_page_version')
    if not body:
        return fail('empty_observed_body')
    binding['page_version_changed'] = new_version != old_version
    if new_version == old_version:
        report['status'] = 'no_change'
        report['decision'].update(action='none', reason='页面版本未变化，不触发交付刷新。')
        return report

    facts = stored.get('facts') if isinstance(stored.get('facts'), list) else []
    active = [item for item in facts if isinstance(item, dict)
              and item.get('status') == 'active']
    report['summary']['active'] = len(active)
    body_norm = normalize(body)
    for item in active:
        quote = str(item.get('quote') or '')
        present = bool(normalize(quote)) and normalize(quote) in body_norm
        row: dict[str, Any] = {
            'fact_id': item.get('fact_id'),
            'text': str(item.get('text') or ''),
            'quote': quote,
            'previous_status': 'active',
            'new_status': 'still_supported' if present else 'quote_missing',
            'verbatim_in_new_body': present,
            'replacement_candidates': [],
        }
        if not present:
            row['replacement_candidates'] = _replacement_candidates(
                {**item, 'event_id': event_id}, captured_facts, body,
                str(new_version), str(observed.get('source_url') or article.get('url') or ''),
                captures)
            report['summary']['missing'] += 1
            if row['replacement_candidates']:
                report['summary']['with_candidates'] += 1
            else:
                report['summary']['unresolved'] += 1
        else:
            report['summary']['intact'] += 1
        report['facts'].append(row)

    if report['summary']['missing'] == 0:
        report['status'] = 'changed_facts_intact'
        report['decision'].update(
            action='ingest_and_refresh',
            reason='页面版本变化但旧引文仍逐字存在；证据版本必须更新并重新审核。')
    elif report['summary']['with_candidates']:
        report['status'] = 'changed_with_replacement_candidates'
        report['decision'].update(
            action='ingest_and_refresh',
            reason='部分引文在新版本消失，已列出可追溯候选；人工逐字确认前不得等同于旧事实。')
    else:
        report['status'] = 'changed_stale_only'
        report['decision'].update(
            action='ingest_stale_only',
            reason='引文在新版本消失且无可信替代候选；旧事实保持 stale，不补写。')
    return report
