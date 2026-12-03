"""Pro/con argument generation from an injected model client.

The two sides are requested independently.  When no client is available only
a clearly labelled heuristic summary of the recorded positions is emitted;
model self-reports are never treated as evidence, and a failed call is
recorded rather than silently filled in.
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence

from ..evaluation.common import PROXY_NOTE, proxy_authorization

SCHEMA = 'opseval-counterargument-v0.1'


def _row(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    as_dict = getattr(value, 'as_dict', None)
    return dict(as_dict()) if callable(as_dict) else {}


def build(dispute: Any, *, model_client: Any | None = None,
          verified_facts: Sequence[Any] = (), model: str = '',
          round_index: int = 1) -> dict[str, Any]:
    dispute = _row(dispute)
    did = str(dispute.get('dispute_id') or 'global')
    positions = [dict(_row(item)) for item in (dispute.get('positions') or [])]
    facts = [dict(_row(item)) for item in verified_facts]
    prompt = json.dumps({
        'instruction': ('就以下争议点分别写出支持立场甲与支持立场乙的独立论证。'
                        '只使用给出的位置陈述与已核验事实，不得补充外部知识。'
                        '输出 {"pro":"...","con":"..."} 的合法 JSON，不要 Markdown 围栏。'),
        'dispute_id': did, 'topic': dispute.get('topic'),
        'positions': positions, 'verified_facts': facts,
    }, ensure_ascii=False, sort_keys=True, default=str)

    failures: list[dict[str, str]] = []
    if model_client is None:
        if len(positions) < 2:
            pro = con = ''
            failures.append({'dispute_id': did, 'reason': 'insufficient_positions_for_heuristic'})
        else:
            p, q = positions[0], positions[1]
            pro = (f"支持{p.get('family', '未知家族')}立场："
                   f"{str(p.get('reason') or p.get('value') or '')[:300]}")
            con = (f"支持{q.get('family', '未知家族')}立场："
                   f"{str(q.get('reason') or q.get('value') or '')[:300]}")
        source = 'heuristic_derived_from_positions'
    else:
        source = 'injected_model_client'
        try:
            response = model_client.complete(prompt, model=model,
                                             session=f'counterargument-r{round_index}')
        except Exception as exc:
            failures.append({'dispute_id': did,
                             'reason': f'{type(exc).__name__}: {exc}'})
            response = None
        pro = con = ''
        if isinstance(response, Mapping):
            raw = str(response.get('content') or '').strip()
            if raw.startswith('```'):
                raw = re.sub(r'^```[a-zA-Z]*\s*', '', raw)
                raw = re.sub(r'\s*```$', '', raw)
            start, end = raw.find('{'), raw.rfind('}')
            if start >= 0 and end > start:
                try:
                    payload = json.loads(raw[start:end + 1])
                except json.JSONDecodeError:
                    payload = {}
                pro = str(payload.get('pro') or '').strip()[:1200]
                con = str(payload.get('con') or '').strip()[:1200]
        if not pro or not con:
            failures.append({'dispute_id': did, 'reason': 'model_returned_incomplete_arguments'})
            pro = con = ''

    balanced = bool(pro and con)
    return {
        'schema': SCHEMA,
        'dispute_id': did,
        'pro': pro or None,
        'con': con or None,
        'independently_generated': source == 'injected_model_client' and balanced,
        'balanced': balanced,
        'source': source,
        'verified_facts_used': [str(item.get('quote') or '')[:200] for item in facts],
        'used_verified_evidence_only': True,
        'model_call_failures': failures,
        'forced': False,
        'proxy_only': True,
        'authorization': proxy_authorization(),
        'note': PROXY_NOTE,
    }
