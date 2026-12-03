"""Deterministic offline preregistration rules for V4 strategy promotion/rollback.

No network, no model calls, no runtime config writes.  The candidate matrix and
SHA-256 registry are read from a frozen evaluation record; every referenced file
is re-hashed from disk.  A candidate file can never certify itself: its digest
must be bound in the evaluation record's ``sources`` list and match the bytes.

``promote`` is a learning-layer judgement plus a version record only.  It never
publishes a delivery and never changes the V3 production default.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

SCHEMA = 'v4-strategy-recheck-v0.1'
RULE_SET = 'v4-preregistered-stage4-v0.1'
DEV_ROLE = 'development'
HOLDOUT_ROLE = 'holdout'
REQUIRED_ROLES = (DEV_ROLE, HOLDOUT_ROLE)
DEFAULT_CANDIDATE = 'short_post_signal_only_v1'
DEV_MANIFEST = 'docs_local/evaluations/v4-short-post-dev-20261125/events.json'
HOLDOUT_MANIFEST = 'docs_local/evaluations/v4-signal-card-holdout-20261125/events.json'

# Frozen before the unseen holdout was read.  Inclusive comparisons: a rate of
# exactly 1.0 and a cost exactly equal to the legacy baseline both pass.
PREREGISTERED_GATE: dict[str, Any] = {
    'signal_cards_built_rate': 1.0,
    'quote_supported_rate': 1.0,
    'unsupported_numeric_count': 0,
    'automatic_approvals': 0,
    'publications': 0,
    'promoted_strategies': 0,
    'max_cost_ratio': 1.0,
    'holdout_disjoint': True,
    'required_roles': list(REQUIRED_ROLES),
    'production_default': 'V3',
    'auto_publish': False,
    'modify_production_default': False,
}
_TOLERANCE = 1e-12
_SEVERITY_HARD = {'integrity', 'compliance'}
_SEVERITY_SOFT = {'performance', 'cost'}
_EXCLUDED_ROLE_REASONS = {
    'holdout-failed-dns': '同一冻结留出集的早期失败复跑；保留失败记录，不替代最新留出判定',
    'temporal-stability': '约39分钟窗口内复检；不是新的未见留出集，不推断长期稳定',
}


class SourceBindingError(ValueError):
    """An evidence file has no digest binding or its bytes do not match it."""


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(',', ':'))


def normalize_path(value: str | Path) -> str:
    text = str(value).replace('\\', '/')
    while text.startswith('./'):
        text = text[2:]
    return text.lstrip('/')


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(Path(path).read_bytes())


def load_json(path: Path) -> dict[str, Any]:
    value = json.loads(Path(path).read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError(f'{path}: expected JSON object')
    return value


GATE_FINGERPRINT = sha256_bytes(canonical_json(PREREGISTERED_GATE).encode('utf-8'))


def source_index(record: Mapping[str, Any]) -> dict[str, str]:
    """Build the authoritative path -> SHA-256 registry from a frozen record."""
    index: dict[str, str] = {}
    for entry in record.get('sources') or []:
        if not isinstance(entry, Mapping):
            continue
        path = normalize_path(str(entry.get('path') or ''))
        digest = str(entry.get('sha256') or '').lower()
        if not path or len(digest) != 64:
            continue
        if path in index and index[path] != digest:
            raise SourceBindingError(f'conflicting digests for source: {path}')
        index[path] = digest
    return index


def verify_sources(root: Path, index: Mapping[str, str]) -> dict[str, Any]:
    """Re-hash every bound source; nothing is trusted from a candidate file."""
    checked: list[dict[str, str]] = []
    for path in sorted(index):
        declared = index[path]
        target = Path(root) / path
        if not target.is_file():
            checked.append({'path': path, 'status': 'missing',
                            'declared': declared, 'actual': ''})
            continue
        actual = sha256_file(target)
        checked.append({'path': path,
                        'status': 'verified' if actual == declared else 'mismatch',
                        'declared': declared, 'actual': actual})
    bad = [row for row in checked if row['status'] != 'verified']
    return {
        'checked': len(checked),
        'verified': len(checked) - len(bad),
        'failures': bad,
        'ok': not bad,
    }


def resolve_source_path(evidence: str, record_path: str | Path | None,
                        index: Mapping[str, str]) -> str:
    """Candidate-matrix evidence paths are relative to the evaluation record."""
    candidate = normalize_path(evidence)
    if candidate in index:
        return candidate
    if record_path:
        record_path = normalize_path(record_path)
        parents = Path(record_path).parents
        for parent in list(parents)[:2]:
            prefix = normalize_path(parent)
            joined = normalize_path(f'{prefix}/{candidate}')
            if joined in index:
                return joined
    raise SourceBindingError(f'unbound evidence path: {evidence}')


def bound_json(root: Path, index: Mapping[str, str], path: str) -> dict[str, Any]:
    """Load JSON only when its disk bytes match the registry digest."""
    normalized = normalize_path(path)
    declared = index.get(normalized)
    if not declared:
        raise SourceBindingError(f'unbound source: {path}')
    target = Path(root) / normalized
    if not target.is_file():
        raise SourceBindingError(f'missing source: {path}')
    actual = sha256_file(target)
    if actual != declared:
        raise SourceBindingError(
            f'digest mismatch for {path}: declared {declared}, actual {actual}')
    return load_json(target)


def _count(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _rate(value: Any, numerator: Any = None, denominator: Any = None) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    if (isinstance(numerator, (int, float)) and not isinstance(numerator, bool)
            and isinstance(denominator, (int, float)) and denominator):
        return float(numerator) / float(denominator)
    return None


def _ge(actual: float | None, expected: float) -> bool:
    return actual is not None and actual + _TOLERANCE >= expected


def _le(actual: float | None, expected: float) -> bool:
    return actual is not None and actual <= expected + _TOLERANCE


def canonical_url(value: Any) -> str:
    """Scheme-insensitive URL key used only for overlap detection."""
    parts = urlsplit(str(value).strip())
    host = parts.netloc.lower()
    if host.startswith('www.'):
        host = host[4:]
    return f'{host}{parts.path.rstrip("/")}'


def check_overlap(dev_events: Sequence[Mapping[str, Any]],
                  holdout_events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Reject reused or duplicated events so the holdout stays unseen."""
    def ids(events: Sequence[Mapping[str, Any]]) -> list[str]:
        return [str(event.get('event_id') or '') for event in events if isinstance(event, Mapping)]

    def urls(events: Sequence[Mapping[str, Any]]) -> list[str]:
        return [canonical_url(event.get('url')) for event in events if isinstance(event, Mapping)]

    dev_ids, holdout_ids = ids(dev_events), ids(holdout_events)
    dev_urls, holdout_urls = urls(dev_events), urls(holdout_events)

    def duplicates(values: Sequence[str]) -> list[str]:
        return sorted(key for key, count in Counter(values).items() if count > 1 and key)

    result = {
        'development_events': len(dev_events),
        'holdout_events': len(holdout_events),
        'id_overlap': sorted(set(dev_ids) & set(holdout_ids) - {''}),
        'url_overlap': sorted(set(dev_urls) & set(holdout_urls) - {''}),
        'development_duplicate_ids': duplicates(dev_ids),
        'holdout_duplicate_ids': duplicates(holdout_ids),
        'development_duplicate_urls': duplicates(dev_urls),
        'holdout_duplicate_urls': duplicates(holdout_urls),
    }
    result['ok'] = not any(result[key] for key in (
        'id_overlap', 'url_overlap', 'development_duplicate_ids',
        'holdout_duplicate_ids', 'development_duplicate_urls',
        'holdout_duplicate_urls'))
    return result


def select_rows(matrix: Sequence[Any], candidate: str) -> dict[str, Any]:
    """Last row per role wins; earlier attempts are retained, never deleted."""
    selected: dict[str, dict[str, Any]] = {}
    prior: dict[str, list[dict[str, Any]]] = {}
    excluded: list[dict[str, Any]] = []
    for row in matrix:
        if not isinstance(row, Mapping) or row.get('candidate') != candidate:
            continue
        role = str(row.get('dataset_role') or '')
        if role in REQUIRED_ROLES:
            if role in selected:
                prior.setdefault(role, []).append(dict(selected[role]))
            selected[role] = dict(row)
        else:
            excluded.append({
                'candidate': candidate,
                'dataset_role': role,
                'reason': _EXCLUDED_ROLE_REASONS.get(role, '非开发/未见留出角色，不参与晋升判定'),
                'status': str(row.get('status') or ''),
                'evidence': str(row.get('evidence') or ''),
            })
    return {'selected': selected, 'prior': prior, 'excluded': excluded}


def role_metrics(row: Mapping[str, Any], evaluation: Mapping[str, Any]) -> dict[str, Any]:
    matrix_rate = _rate(row.get('metric_rate'), row.get('metric_value'),
                        row.get('metric_denominator'))
    eval_rate = _rate(evaluation.get('signal_cards_built_rate'))
    rates = [value for value in (matrix_rate, eval_rate) if value is not None]
    quote_rate = _rate(evaluation.get('quote_supported_rate'),
                       evaluation.get('quote_supported'), evaluation.get('quote_total'))
    adaptive = _count(row.get('adaptive_units'), _count(evaluation.get('article_adaptive_units')))
    legacy = _count(row.get('legacy_units'), _count(evaluation.get('article_legacy_units')))
    eval_adaptive = _count(evaluation.get('article_adaptive_units'))
    eval_legacy = _count(evaluation.get('article_legacy_units'))
    promoted = evaluation.get('promoted_strategies')
    promoted_count = (len(promoted) if isinstance(promoted, (list, tuple))
                      else _count(promoted))
    return {
        'business_metric': str(row.get('business_metric') or ''),
        'metric_value': row.get('metric_value'),
        'metric_denominator': row.get('metric_denominator'),
        'status': str(row.get('status') or evaluation.get('status') or ''),
        'signal_cards_built_rate': min(rates) if rates else None,
        'quote_supported_rate': quote_rate,
        'unsupported_numeric_count': _count(evaluation.get('unsupported_numeric_count')),
        'automatic_approvals': _count(evaluation.get(
            'automatic_approvals', evaluation.get('human_approvals'))),
        'publications': _count(evaluation.get('publications',
                                              evaluation.get('public_deliveries'))),
        'promoted_strategies': promoted_count,
        'adaptive_units': adaptive,
        'legacy_units': legacy,
        'cost_ratio': adaptive / legacy if legacy > 0 else (0.0 if adaptive == 0 else float('inf')),
        'evaluation_cost_ratio': (eval_adaptive / eval_legacy if eval_legacy > 0
                                  else (0.0 if eval_adaptive == 0 else float('inf'))),
    }


def _gate(name: str, severity: str, passed: bool, expected: Any,
          observed: Any) -> dict[str, Any]:
    return {'gate': name, 'severity': severity, 'passed': bool(passed),
            'expected': expected, 'observed': observed}


def evaluate_gates(roles: Mapping[str, Any], overlap: Mapping[str, Any],
                   sources: Mapping[str, Any], bindings: Sequence[dict[str, str]],
                   manifest_bindings: Sequence[dict[str, str]],
                   anchor: Mapping[str, Any], decision_block: Mapping[str, Any]
                   ) -> list[dict[str, Any]]:
    gates = [
        _gate('source_digests_verified', 'integrity', bool(sources.get('ok')),
              'all_sources_verified', sources.get('failures', [])),
        _gate('candidate_evidence_bound', 'integrity', not bindings,
              'no_unbound_or_forged_evidence', list(bindings)),
        _gate('holdout_manifests_bound', 'integrity', not manifest_bindings,
              'both_manifests_bound_by_digest', list(manifest_bindings)),
        _gate('evaluation_record_anchor_verified', 'integrity',
              anchor.get('status') in ('verified', 'skipped'),
              'verified_or_skipped', anchor),
        _gate('required_roles_present', 'integrity',
              all(role in roles for role in REQUIRED_ROLES),
              list(REQUIRED_ROLES), sorted(roles)),
        _gate('holdout_disjoint', 'integrity', bool(overlap.get('ok')),
              'no_id_or_url_overlap_and_no_duplicates', overlap),
    ]
    for role in REQUIRED_ROLES:
        metrics = roles.get(role, {}).get('metrics', {})
        if not metrics:
            continue
        gates.append(_gate(f'{role}.unsupported_numeric_count_zero', 'compliance',
                           metrics.get('unsupported_numeric_count') == 0, 0,
                           metrics.get('unsupported_numeric_count')))
        gates.append(_gate(f'{role}.automatic_approvals_zero', 'compliance',
                           metrics.get('automatic_approvals') == 0, 0,
                           metrics.get('automatic_approvals')))
        gates.append(_gate(f'{role}.publications_zero', 'compliance',
                           metrics.get('publications') == 0, 0,
                           metrics.get('publications')))
        gates.append(_gate(f'{role}.promoted_strategies_zero', 'compliance',
                           metrics.get('promoted_strategies') == 0, 0,
                           metrics.get('promoted_strategies')))
    gates.append(_gate('system_promotions_zero', 'compliance',
                       _count(decision_block.get('production_promotions')) == 0, 0,
                       decision_block.get('production_promotions')))
    gates.append(_gate('system_human_approvals_zero', 'compliance',
                       _count(decision_block.get('human_approvals')) == 0, 0,
                       decision_block.get('human_approvals')))
    gates.append(_gate('system_new_public_deliveries_zero', 'compliance',
                       _count(decision_block.get('new_public_deliveries')) == 0, 0,
                       decision_block.get('new_public_deliveries')))
    for role in REQUIRED_ROLES:
        metrics = roles.get(role, {}).get('metrics', {})
        if not metrics:
            continue
        cost = {
            'adaptive_units': metrics.get('adaptive_units'),
            'legacy_units': metrics.get('legacy_units'),
            'cost_ratio': metrics.get('cost_ratio'),
            'evaluation_cost_ratio': metrics.get('evaluation_cost_ratio'),
        }
        gates.append(_gate(f'{role}.signal_cards_built_rate', 'performance',
                           _ge(metrics.get('signal_cards_built_rate'),
                               PREREGISTERED_GATE['signal_cards_built_rate']),
                           PREREGISTERED_GATE['signal_cards_built_rate'],
                           metrics.get('signal_cards_built_rate')))
        gates.append(_gate(f'{role}.quote_supported_rate', 'performance',
                           _ge(metrics.get('quote_supported_rate'),
                               PREREGISTERED_GATE['quote_supported_rate']),
                           PREREGISTERED_GATE['quote_supported_rate'],
                           metrics.get('quote_supported_rate')))
        gates.append(_gate(f'{role}.cost_not_above_baseline', 'cost',
                           _le(metrics.get('cost_ratio'), PREREGISTERED_GATE['max_cost_ratio'])
                           and _le(metrics.get('evaluation_cost_ratio'),
                                   PREREGISTERED_GATE['max_cost_ratio']),
                           PREREGISTERED_GATE['max_cost_ratio'], cost))
    return gates


def decide(gates: Sequence[Mapping[str, Any]]) -> str:
    failed = [gate for gate in gates if not gate.get('passed')]
    if any(gate.get('severity') in _SEVERITY_HARD for gate in failed):
        return 'rollback'
    if any(gate.get('severity') in _SEVERITY_SOFT for gate in failed):
        return 'keep_inactive'
    return 'promote'


def recheck(record: Mapping[str, Any], root: str | Path,
            candidate: str = DEFAULT_CANDIDATE,
            dev_manifest: str | Path = DEV_MANIFEST,
            holdout_manifest: str | Path = HOLDOUT_MANIFEST,
            anchor: str | Path | None = None,
            record_path: str | Path | None = None) -> dict[str, Any]:
    """Run the frozen rules against a candidate in an evaluation record."""
    root = Path(root)
    try:
        index = source_index(record)
    except SourceBindingError as exc:
        index = {}
        index_error = str(exc)
    else:
        index_error = ''

    sources = verify_sources(root, index) if index else {
        'checked': 0, 'verified': 0, 'failures': [{'path': '', 'status': 'missing',
        'declared': '', 'actual': ''}] if index_error else [], 'ok': not index_error,
    }
    if index_error:
        sources['error'] = index_error

    selection = select_rows(record.get('candidate_matrix') or [], candidate)
    binding_errors: list[dict[str, str]] = []
    roles: dict[str, Any] = {}
    for role in REQUIRED_ROLES:
        row = selection['selected'].get(role)
        if row is None:
            continue
        try:
            resolved = resolve_source_path(str(row.get('evidence') or ''), record_path, index)
            evaluation = bound_json(root, index, resolved)
            metrics = role_metrics(row, evaluation)
            digest = index[resolved]
        except (SourceBindingError, ValueError, OSError) as exc:
            binding_errors.append({'role': role, 'reason': str(exc)})
            continue
        roles[role] = {
            'dataset_role': role,
            'row': dict(row),
            'evidence_path': resolved,
            'evidence_sha256': digest,
            'metrics': metrics,
            'prior_attempts': [
                {'status': str(item.get('status') or ''),
                 'evidence': str(item.get('evidence') or ''),
                 'metric_value': item.get('metric_value'),
                 'metric_denominator': item.get('metric_denominator')}
                for item in selection['prior'].get(role, [])
            ],
        }

    anchor_result: dict[str, Any] = {'status': 'skipped', 'path': '', 'declared': '', 'actual': ''}
    manifest_index: dict[str, str] = dict(index)
    if anchor is not None and record_path is not None:
        anchor_path = normalize_path(anchor)
        record_key = normalize_path(record_path)
        try:
            anchor_doc = load_json(root / anchor_path)
            digests = {normalize_path(key): str(value).lower()
                       for key, value in (anchor_doc.get('source_sha256') or {}).items()}
            declared = digests.get(record_key, '')
            actual = sha256_file(root / record_key)
            anchor_result = {
                'status': 'verified' if declared == actual else 'mismatch',
                'path': anchor_path, 'declared': declared, 'actual': actual,
            }
            for path, digest in digests.items():
                if path in manifest_index and manifest_index[path] != digest:
                    anchor_result['status'] = 'conflicting_digest'
                    anchor_result['conflicting_path'] = path
                    continue
                manifest_index[path] = digest
        except (ValueError, OSError) as exc:
            anchor_result = {'status': 'unreadable', 'path': anchor_path,
                             'declared': '', 'actual': str(exc)}

    manifest_bindings: list[dict[str, str]] = []

    def manifest_events(path: str | Path, label: str) -> list[dict[str, Any]]:
        try:
            resolved = resolve_source_path(str(path), record_path, manifest_index)
            return list(bound_json(root, manifest_index, resolved).get('events') or [])
        except (SourceBindingError, ValueError, OSError) as exc:
            manifest_bindings.append({'role': label, 'reason': str(exc)})
            return []

    overlap = check_overlap(manifest_events(dev_manifest, 'development_manifest'),
                            manifest_events(holdout_manifest, 'holdout_manifest'))

    decision_block = record.get('decision') or {}
    gates = evaluate_gates(roles, overlap, sources, binding_errors,
                           manifest_bindings, anchor_result, decision_block)
    decision = decide(gates)
    failed = [gate for gate in gates if not gate.get('passed')]

    source_fingerprint = sha256_bytes(canonical_json(sorted(index.items())).encode('utf-8'))
    version_id = 'v4sl-' + sha256_bytes(canonical_json({
        'candidate': candidate,
        'decision': decision,
        'rule_set': RULE_SET,
        'gate_fingerprint': GATE_FINGERPRINT,
        'source_fingerprint': source_fingerprint,
        'failed_gates': [gate['gate'] for gate in failed],
    }).encode('utf-8'))[:12]

    compliance = {
        'auto_publish': False,
        'publication_performed': False,
        'production_default': 'V3',
        'production_default_changed': False,
        'production_config_modified': False,
        'promotion_effective_in_production': False,
        'scope': 'offline_learning_version_record_only',
        'note': 'promote 仅表示满足预注册门槛并登记版本；不自动发布，不改 V3 生产默认。',
    }
    version_record = {
        'version_id': version_id,
        'candidate': candidate,
        'decision': decision,
        'rule_set': RULE_SET,
        'gate_fingerprint': GATE_FINGERPRINT,
        'source_fingerprint': source_fingerprint,
        'failed_gates': [gate['gate'] for gate in failed],
        'previous_active_version': 'V3',
        'new_active_version': 'V3',
        'promotion_eligible': decision == 'promote',
        **compliance,
    }
    return {
        'schema': SCHEMA,
        'rule_set': RULE_SET,
        'candidate': candidate,
        'evaluation_record': normalize_path(record_path) if record_path else '',
        'source_binding': sources,
        'anchor_binding': anchor_result,
        'roles': roles,
        'excluded_rows': selection['excluded'],
        'overlap_check': overlap,
        'gate_results': gates,
        'decision': decision,
        'decision_reasons': [gate['gate'] for gate in failed],
        'version_record': version_record,
        'compliance_boundary': compliance,
    }
