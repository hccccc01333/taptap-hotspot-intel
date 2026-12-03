"""Review state for V4 deliveries; automatic checks never imply approval."""
from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .file_io import atomic_write_json, atomic_write_text, output_lock


class ReviewContentChanged(ValueError):
    """The reviewer approved a different content hash than the one on disk."""


REVIEW_STATUSES = ('draft', 'needs_review', 'approved')
DEFAULT_RISKS = ['independent_fact_check_pending', 'human_approval_pending']


def is_safe_event_id(value: Any) -> bool:
    """Return a single safe path component on both POSIX and Windows."""
    if not isinstance(value, str) or not re.fullmatch(
            r'[A-Za-z0-9][A-Za-z0-9_.-]{0,119}', value):
        return False
    if value.endswith('.'):
        return False
    stem = value.split('.', 1)[0].upper()
    return stem not in {'CON', 'PRN', 'AUX', 'NUL',
                        *(f'COM{i}' for i in range(1, 10)),
                        *(f'LPT{i}' for i in range(1, 10))}


def _content_hash(package: dict[str, Any]) -> str:
    content = {key: package.get(key) for key in
               ('event', 'intelligence', 'material', 'growth_creative', 'checks')}
    evidence = copy.deepcopy(package.get('evidence') or {})
    evidence.pop('fetched_at', None)
    acquisition = evidence.get('acquisition')
    if isinstance(acquisition, dict):
        for capture in acquisition.get('captures') or []:
            if isinstance(capture, dict):
                capture.pop('at', None)
                capture.pop('fetched_at', None)
        for item in acquisition.get('evidence') or []:
            if isinstance(item, dict):
                item.pop('at', None)
                item.pop('fetched_at', None)
    content['evidence'] = evidence
    if 'delivery_kind' in package:
        content['delivery_kind'] = package.get('delivery_kind')
    if 'signal_card' in package:
        signal_card = copy.deepcopy(package.get('signal_card') or {})
        signal_card.pop('observed_at', None)
        content['signal_card'] = signal_card
    creative = dict(content['growth_creative'] or {})
    creative.pop('quality', None)
    creative.pop('usage', None)
    content['growth_creative'] = creative
    raw = json.dumps(content, ensure_ascii=False, sort_keys=True).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def _legacy_content_hash(package: dict[str, Any]) -> str:
    """Hash contract used before timestamp/quality fields were excluded."""
    content = {key: package.get(key) for key in
               ('event', 'intelligence', 'material', 'growth_creative', 'checks')}
    content['evidence'] = dict(package.get('evidence') or {})
    raw = json.dumps(content, ensure_ascii=False, sort_keys=True).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def review_package(package: dict[str, Any], previous: dict[str, Any] | None = None) -> dict[str, Any]:
    """Attach explicit review metadata without overwriting an existing approval."""
    previous = previous or {}
    history = list(previous.get('review_history') or [])
    approved = previous.get('review', {}).get('status') == 'approved'
    current_hash = _content_hash(package)
    previous_hash = previous.get('review', {}).get('content_hash')
    stale = not previous_hash or previous_hash not in (
        current_hash, _legacy_content_hash(package))
    next_status = 'needs_review' if package.get('checks', {}).get('passed') else 'draft'
    if approved and (not package.get('checks', {}).get('passed') or stale):
        history.append({'previous_status': 'approved', 'status': next_status,
                        'reviewer': 'system', 'note': '内容或自动检查变化，原审核失效。',
                        'reviewed_at': datetime.now(timezone.utc).isoformat()})
        approved = False
    review = dict(previous.get('review') or {})
    if not approved:
        review = {
            'status': next_status,
            'reviewer': None,
            'note': '自动检查通过不等于人工审核通过。',
            'reviewed_at': None,
        }
    risks = list(DEFAULT_RISKS if review.get('status') != 'approved' else [])
    for risk in previous.get('review', {}).get('risks') or []:
        if risk not in risks:
            risks.append(risk)
    review['risks'] = risks
    review['content_hash'] = current_hash
    package['status'] = review['status']
    package['review'] = review
    package['review_history'] = history
    return package


def record_review(root: str | Path, event_id: str, status: str, reviewer: str,
                  note: str, *, expected_hash: str | None = None) -> dict[str, Any]:
    """Append a human review decision under the shared output lock."""
    if status not in REVIEW_STATUSES:
        raise ValueError(f'unsupported review status: {status}')
    if not is_safe_event_id(event_id):
        raise ValueError('invalid event_id')
    if not reviewer.strip() or not note.strip():
        raise ValueError('reviewer and note are required')
    root = Path(root)
    path = root / event_id / 'delivery.json'
    with output_lock(root):
        package = json.loads(path.read_text(encoding='utf-8'))
        current_hash = _content_hash(package)
        if expected_hash is not None and expected_hash != current_hash:
            raise ReviewContentChanged('delivery content changed; refresh before review')
        if status == 'approved' and not package.get('checks', {}).get('passed'):
            raise ValueError('cannot approve a delivery with failed automatic checks')
        now = datetime.now(timezone.utc).isoformat()
        previous = package.get('review') or {}
        risks = [risk for risk in (previous.get('risks') or []) if risk not in DEFAULT_RISKS]
        review = {'status': status, 'reviewer': reviewer.strip(), 'note': note.strip(),
                  'reviewed_at': now, 'risks': risks, 'content_hash': current_hash}
        history = list(package.get('review_history') or [])
        history.append({'previous_status': previous.get('status'), **review})
        package['status'] = status
        package['review'] = review
        package['review_history'] = history[-50:]
        from .delivery import render_html
        preview = render_html(package)
        index_path = root / 'index.json'
        index = json.loads(index_path.read_text(encoding='utf-8')) if index_path.is_file() else {}
        for item in index.get('deliveries') or []:
            if item.get('event_id') == event_id:
                item['status'] = status
                item['review_status'] = status
                item['review_risks'] = risks
        atomic_write_text(root / event_id / 'preview.html', preview)
        atomic_write_json(path, package)
        atomic_write_json(index_path, index)
        return review


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    temp = path.with_suffix(path.suffix + '.tmp')
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temp.replace(path)
