"""Independent-review judge from a different family.

The first round is fully independent: no prior judge family or model may be
reused.  Only recorded positions, verified facts and the pro/con arguments are
shown; the reviewer never sees a model's self-declared confidence as evidence.
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence

from ..evaluation.common import PROXY_NOTE, proxy_authorization

SCHEMA = 'opseval-independent-review-v0.1'


def _row(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if isinstance(value, Mapping):
        return dict(value)
    as_dict = getattr(value, 'as_dict', None)
    return dict(as_dict()) if callable(as_dict) else {}


def review(dispute: Any, *, judge_client: Any, judge_id: str,
           judge_family: str, prior_families: Sequence[str] = (),
           prior_models: Sequence[str] = (), round_index: int = 1,
           verified_facts: Sequence[Any] = (), arguments: Any = None) -> dict[str, Any]:
    dispute = _row(dispute)
    did = str(dispute.get('dispute_id') or 'global')
    positions = [dict(_row(item)) for item in (dispute.get('positions') or [])]
    facts = [dict(_row(item)) for item in verified_facts]
    prior_families = {str(item) for item in prior_families if item}
    prior_models = {str(item) for item in prior_models if item}
    overlap = sorted((prior_families & {judge_family}) | (prior_models & {judge_id}))
    base = {
        'schema': SCHEMA, 'dispute_id': did, 'judge_id': judge_id,
        'family': judge_family, 'round': round_index,
        'verdict': 'unresolved', 'reason': '', 'valid': False,
        'used_verified_evidence_only': True, 'forced': False,
        'proxy_only': True, 'authorization': proxy_authorization(),
    }
    if overlap:
        base.update({'independent': False, 'reason': 'family_or_model_overlap',
                     'overlap': overlap,
                     'model_call_failures': [{'dispute_id': did,
                                              'reason': 'prior_judge_reused'}]})
        base['note'] = '首轮必须完全独立：不得复用既往家族或模型。' + PROXY_NOTE
        return base
    if judge_client is None:
        base.update({'independent': True, 'reason': 'no_judge_client',
                     'model_call_failures': [{'dispute_id': did, 'reason': 'no_judge_client'}]})
        base['note'] = PROXY_NOTE
        return base

    prompt = json.dumps({
        'instruction': ('你是与前序评审不同家族的独立复核员。只依据给出的争议位置、'
                        '已核验事实与正反论证判断，不补充外部知识，不因多数意见改判。'
                        '输出 {"verdict":"position_0|position_1|unresolved",'
                        '"reason":"..."} 的合法 JSON，不要 Markdown 围栏。'),
        'dispute_id': did, 'topic': dispute.get('topic'),
        'positions': positions, 'verified_facts': facts,
        'arguments': _row(arguments),
    }, ensure_ascii=False, sort_keys=True, default=str)
    try:
        response = judge_client.complete(
            prompt, model=judge_id,
            session=f'arbitration-independent-r{round_index}')
    except Exception as exc:
        base.update({'independent': True, 'reason': f'{type(exc).__name__}: {exc}',
                     'model_call_failures': [{'dispute_id': did,
                                              'reason': f'{type(exc).__name__}: {exc}'}]})
        base['note'] = PROXY_NOTE
        return base

    raw = str(response.get('content') or '').strip() if isinstance(response, Mapping) else ''
    if raw.startswith('```'):
        raw = re.sub(r'^```[a-zA-Z]*\s*', '', raw)
        raw = re.sub(r'\s*```$', '', raw)
    start, end = raw.find('{'), raw.rfind('}')
    payload: dict[str, Any] = {}
    if start >= 0 and end > start:
        try:
            payload = json.loads(raw[start:end + 1])
        except json.JSONDecodeError:
            payload = {}
    verdict = str(payload.get('verdict') or '').strip().lower()
    valid = verdict in ('position_0', 'position_1', 'unresolved', 'tie')
    target = None
    if valid and len(positions) >= 2 and verdict.startswith('position_'):
        index = int(verdict.split('_')[1])
        if index < len(positions):
            target = positions[index].get('judge_id') or positions[index].get('family')
            if target is None:
                valid = False
    if verdict in ('unresolved', 'tie'):
        target = 'unresolved'
    base.update({
        'independent': True,
        'valid': valid,
        'verdict': target if valid else 'unresolved',
        'reason': str(payload.get('reason') or '')[:600],
        'raw_verdict': verdict,
        'model_call_failures': [] if valid else [
            {'dispute_id': did, 'reason': 'invalid_or_unparseable_verdict'}],
    })
    base['note'] = PROXY_NOTE
    return base
