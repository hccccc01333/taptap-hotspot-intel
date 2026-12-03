"""Deterministic factuality checks.

Only mechanical checks against a provided source body, date fields, and an
injected fetch client can produce a *confirmed* issue.  A model saying
"this is verified" is never used as verification evidence.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from .common import PROXY_NOTE, norm_text, proxy_authorization

SCHEMA = 'opseval-factuality-v0.1'
DATE_KINDS = ('happen', 'report', 'capture')
DATE_FIELD = {'happen': 'happened_at', 'report': 'reported_at', 'capture': 'captured_at'}
QUOTE_RE = re.compile(r'[「“"]([^」”"]{4,})[」”"]')
DATE_RE = re.compile(
    r'(20\d{2})\s*[年/\-]\s*(\d{1,2})\s*[月/\-]\s*(\d{1,2})\s*日?')
NUMBER_RE = re.compile(r'\d+(?:\.\d+)?\s*%?')


@dataclass(frozen=True)
class SourceRecord:
    source_id: str
    body: str
    url: str = ''
    happened_at: str = ''
    reported_at: str = ''
    captured_at: str = ''
    online: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            'source_id': self.source_id, 'body_chars': len(self.body or ''),
            'url': self.url, 'happened_at': self.happened_at,
            'reported_at': self.reported_at, 'captured_at': self.captured_at,
            'online': self.online,
        }


def _date_tuple(value: Any) -> tuple[int, int, int] | None:
    match = DATE_RE.search(str(value or ''))
    if not match:
        return None
    try:
        return tuple(int(part) for part in match.groups())  # type: ignore[return-value]
    except ValueError:
        return None


def _issue(code: str, category: str, severity: str, detail: str) -> dict[str, str]:
    return {'code': code, 'category': category, 'severity': severity, 'detail': detail[:400]}


def _status(resp: Any) -> int:
    if not isinstance(resp, Mapping):
        return 0
    raw = resp.get('status_code', resp.get('status', 0))
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _response_body(resp: Any) -> str:
    if not isinstance(resp, Mapping):
        return ''
    return str(resp.get('text') or resp.get('body') or '')


def _derive_claims(artifact: Any) -> list[dict[str, Any]]:
    """Fallback claim extraction when no explicit claim list is supplied."""
    content = str(getattr(artifact, 'content', '') or '')
    quotes = [match.group(1) for match in QUOTE_RE.finditer(content)]
    claims = [{'text': quote, 'quote': quote} for quote in quotes]
    if not claims:
        claims.append({'text': content})
    return claims


def verify(artifact: Any, sources: Sequence[SourceRecord],
           *, claims: Sequence[Mapping[str, Any]] | None = None,
           fetch_client: Any | None = None, online: bool = False) -> dict[str, Any]:
    """Run all deterministic checks and return a structured verification."""
    claim_rows = [dict(item) for item in claims] if claims is not None else _derive_claims(artifact)
    by_id = {source.source_id: source for source in sources}
    issues: list[dict[str, str]] = []
    unverifiable: list[str] = []

    # 1. Verbatim quote presence against the saved source body.
    quote_total = 0
    quote_present = 0
    missing_quotes: list[str] = []
    for claim in claim_rows:
        quote = str(claim.get('quote') or '')
        if not quote:
            continue
        quote_total += 1
        source = by_id.get(str(claim.get('source_id') or ''))
        if source is None:
            unverifiable.append('quote_source_missing')
            continue
        if norm_text(quote) in norm_text(source.body):
            quote_present += 1
        else:
            missing_quotes.append(quote[:120])
            issues.append(_issue('verbatim_quote_missing', 'factual', 'major',
                                 f'引文未在来源正文逐字出现: {quote[:80]}'))

    # 2. Dates: distinguish happened / reported / captured.
    date_results: dict[str, list[str]] = {kind: [] for kind in DATE_KINDS}
    for claim in claim_rows:
        value = claim.get('date') if isinstance(claim.get('date'), Mapping) else {}
        kind = str(value.get('kind') or claim.get('date_kind') or '')
        raw_date = value.get('value') or claim.get('date_value')
        if kind not in DATE_KINDS or not raw_date:
            continue
        parsed = _date_tuple(raw_date)
        source = by_id.get(str(claim.get('source_id') or ''))
        if source is None:
            unverifiable.append(f'date_source_missing:{kind}')
            continue
        expected = _date_tuple(getattr(source, DATE_FIELD[kind]))
        if expected is None:
            unverifiable.append(f'date_field_missing:{kind}')
            continue
        if parsed == expected:
            date_results[kind].append('supported')
        else:
            date_results[kind].append(f'unsupported:{raw_date}')
            issues.append(_issue('unsupported_date', 'factual', 'major',
                                 f'{kind} 日期与来源字段不一致: {raw_date}'))

    # 3. No unsupported numbers. Dates are removed first so they are checked
    #    in their own dedicated step above.
    body_norm = norm_text(' '.join(source.body for source in sources))
    seen: set[str] = set()
    unsupported_numbers: list[str] = []
    texts = [str(claim.get('text') or '') for claim in claim_rows]
    texts.append(str(getattr(artifact, 'content', '') or ''))
    for text in texts:
        without_dates = DATE_RE.sub(' ', text)
        for number in NUMBER_RE.findall(without_dates):
            atom = norm_text(number)
            if not atom or atom in seen:
                continue
            seen.add(atom)
            if body_norm and atom not in body_norm:
                unsupported_numbers.append(atom)
                issues.append(_issue('unsupported_number', 'factual', 'major',
                                     f'数字/百分比未在来源正文出现: {atom}'))

    # 4. Source reachability only when explicitly online and a client exists.
    reachability: dict[str, Any] = {'checked': False, 'reachable': None, 'details': []}
    online_sources = [source for source in sources if source.online and source.url]
    if online:
        if fetch_client is None:
            reachability['note'] = 'online=true 但未注入 fetch client，来源可达性未核验'
            unverifiable.append('source_reachability_no_client')
        else:
            reachability['checked'] = bool(online_sources)
            for source in online_sources:
                try:
                    response = fetch_client.fetch(source.url)
                except Exception as exc:  # network failure is a fact, not a guess
                    issues.append(_issue('source_unreachable', 'platform', 'major',
                                         f'{source.url}: {type(exc).__name__}: {exc}'))
                    reachability['details'].append({'source_id': source.source_id, 'reachable': False})
                    continue
                code = _status(response)
                reachable = 200 <= code < 300
                reachability['details'].append({
                    'source_id': source.source_id, 'status': code, 'reachable': reachable})
                if not reachable:
                    issues.append(_issue('source_unreachable', 'platform', 'major',
                                         f'{source.url}: HTTP {code}'))
            flags = [item['reachable'] for item in reachability['details']]
            reachability['reachable'] = all(flags) if flags else None

    if issues:
        status = 'failed'
    elif quote_total == 0 and not date_results and not online_sources:
        status = 'unverifiable'
    else:
        status = 'verified'

    return {
        'schema': SCHEMA,
        'artifact_id': str(getattr(artifact, 'artifact_id', '') or ''),
        'status': status,
        'verified': status == 'verified',
        'checks': {
            'verbatim_quotes': {
                'total': quote_total, 'present': quote_present,
                'missing': missing_quotes,
            },
            'dates': date_results,
            'source_reachability': reachability,
            'unsupported_numbers': unsupported_numbers,
        },
        'confirmed_issues': issues,
        'unverifiable': unverifiable,
        'sources': [source.as_dict() for source in sources],
        'claims_checked': len(claim_rows),
        'model_self_report_used': False,
        'model_self_report_used_as_verification': False,
        'proxy_only': True,
        'authorization': proxy_authorization(),
        'note': ('结果仅来自逐字匹配、日期字段比对、来源可达性与数字核对；'
                 '模型自报的“已核实”不构成核验。' + PROXY_NOTE),
    }
