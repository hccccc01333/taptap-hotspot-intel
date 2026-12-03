"""Automated supplementary evidence lookup.

An injected fetch client is the only network access; there is no API key and
no default online lookup.  A fact enters ``verified_facts`` only when its quote
is found verbatim in a fetched or provided source body.  Model self-reports
are never promoted to verified facts.
"""
from __future__ import annotations

from typing import Any, Mapping, Sequence

from ..evaluation.common import PROXY_NOTE, norm_text, proxy_authorization

SCHEMA = 'opseval-evidence-research-v0.1'


def _row(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    as_dict = getattr(value, 'as_dict', None)
    return dict(as_dict()) if callable(as_dict) else {}


def _body(response: Any) -> str:
    if not isinstance(response, Mapping):
        return ''
    return str(response.get('text') or response.get('body') or '')


def _source_row(value: Any) -> dict[str, Any]:
    """Read the source body directly; as_dict() intentionally reports only its size."""
    row = _row(value)
    body = getattr(value, 'body', None)
    if body is not None:
        row['body'] = body
    return row


def _status(response: Any) -> int:
    if not isinstance(response, Mapping):
        return 0
    try:
        return int(response.get('status_code', response.get('status', 0)))
    except (TypeError, ValueError):
        return 0


def research(disputes: Sequence[Any], *, fetch_client: Any | None = None,
             online: bool = False, sources: Sequence[Any] = (),
             claims: Sequence[Mapping[str, Any]] = ()) -> dict[str, Any]:
    dispute_rows = [_row(item) for item in disputes]
    source_rows = [_source_row(item) for item in sources]
    by_id = {str(row.get('source_id') or ''): row for row in source_rows}
    by_url = {str(row.get('url') or ''): row for row in source_rows if row.get('url')}

    claim_rows: list[dict[str, Any]] = [dict(row) for row in claims]
    if not claim_rows:
        for dispute in dispute_rows:
            for claim in (dispute.get('claims') or []):
                row = dict(_row(claim))
                row.setdefault('dispute_id', dispute.get('dispute_id'))
                claim_rows.append(row)

    verified: list[dict[str, Any]] = []
    unverifiable: list[dict[str, Any]] = []
    fetch_failures: list[dict[str, Any]] = []
    for claim in claim_rows:
        did = str(claim.get('dispute_id') or 'global')
        quote = str(claim.get('quote') or '')
        sid = str(claim.get('source_id') or '')
        url = str(claim.get('url') or (by_id.get(sid, {}).get('url') or ''))
        body = str(by_id.get(sid, {}).get('body') or '')
        if not body and url in by_url:
            body = str(by_url[url].get('body') or '')
        if online and url and fetch_client is not None:
            try:
                response = fetch_client.fetch(url)
            except Exception as exc:
                fetch_failures.append({'dispute_id': did, 'url': url,
                                       'error': f'{type(exc).__name__}: {exc}'})
                response = None
            if response is not None:
                code = _status(response)
                if 200 <= code < 300:
                    body = _body(response)
                else:
                    fetch_failures.append({'dispute_id': did, 'url': url,
                                           'error': f'HTTP {code}'})
        if not body:
            unverifiable.append({'dispute_id': did, 'quote': quote[:120],
                                 'reason': 'no_reachable_source_body'})
            continue
        if not quote or norm_text(quote) not in norm_text(body):
            unverifiable.append({'dispute_id': did, 'quote': quote[:120],
                                 'reason': 'quote_not_found_verbatim'})
            continue
        verified.append({
            'dispute_id': did, 'quote': quote[:500], 'source_id': sid,
            'url': url, 'kind': 'verbatim_quote',
            'method': 'fetch' if (online and url and fetch_client is not None) else 'provided_body',
        })

    by_dispute: dict[str, list[dict[str, Any]]] = {}
    for fact in verified:
        by_dispute.setdefault(str(fact['dispute_id']), []).append(fact)

    return {
        'schema': SCHEMA,
        'online': online,
        'fetch_client_injected': fetch_client is not None,
        'api_key_used': False,
        'verified_facts': verified,
        'verified_by_dispute': by_dispute,
        'unverifiable': unverifiable,
        'fetch_failures': fetch_failures,
        'model_self_report_used': False,
        'model_self_report_used_as_verification': False,
        'forced': False,
        'proxy_only': True,
        'authorization': proxy_authorization(),
        'note': ('只有逐字命中来源正文的事实才记为 verified；无 key、无默认联网。' + PROXY_NOTE),
    }
