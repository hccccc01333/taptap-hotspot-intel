# -*- coding: utf-8 -*-
"""Prospective validation log with 1/3/7/15/30-day collection (spec §11).

Every daily prediction is appended with its own timestamp and baseline.  Public
information is collected later through an injected fetch client.  Matching is
done by game / time / activity format / observable baseline, and every output
states that this is descriptive only: it validates trend and opportunity
recognition, cannot prove unpublished ideas would grow, and never establishes
causation.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Mapping, Sequence

from ops_eval.store import OpsEvalStore, content_hash

from .common import ExperimentError, utc_timestamp

SCHEMA = 'opseval-prospective-v0.1'
WINDOWS_DAYS = (1, 3, 7, 15, 30)
NO_CAUSAL_CLAIM = (
    '本前瞻性记录只做按游戏、发布时间、活动形式与可观测基线的描述性匹配分析；'
    '不构成因果关系证明，也不能证明尚未发布的创意会带来实际增长。'
)
NO_PROOF_UNPUBLISHED = '未发布创意没有结果证据：不得把“未被采用”记为错误，也不得声称其有效性已获证明。'


def _iso(value: str | datetime) -> str:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def _parse(value: str) -> datetime:
    parsed = utc_timestamp(value)
    if parsed is None:
        raise ExperimentError(f'无法解析时间: {value!r}')
    return datetime.fromtimestamp(parsed, tz=timezone.utc)


class ProspectiveLog:
    """Append-only daily prediction log backed by ``prospective_observations``."""

    def __init__(self, store: OpsEvalStore) -> None:
        self.store = store

    def log_prediction(
        self,
        event_id: str,
        predicted_at: str,
        prediction: Mapping[str, Any],
        *,
        baseline: Mapping[str, Any] | None = None,
    ) -> str:
        """Append one prediction; future evidence is rejected as leakage."""
        if not event_id:
            raise ExperimentError('event_id 不能为空')
        stamp = utc_timestamp(predicted_at)
        if stamp is None:
            raise ExperimentError(f'无法解析 predicted_at: {predicted_at!r}')
        for ref in prediction.get('evidence') or []:
            captured = utc_timestamp(ref.get('captured_at')) if isinstance(ref, dict) else None
            if captured is not None and captured > stamp:
                raise ExperimentError('预测引用了预测时点之后的资料，违反前瞻性冻结')
        observation_id = f'pred:{event_id}:{content_hash({"at": predicted_at, "p": dict(prediction)})[:16]}'
        body = {
            'schema': SCHEMA, 'kind': 'prediction', 'observation_id': observation_id,
            'event_id': event_id,
            'predicted_at': predicted_at, 'prediction': dict(prediction),
            'baseline': dict(baseline or {}), 'windows_days': list(WINDOWS_DAYS),
            'disclaimer': NO_CAUSAL_CLAIM + ' ' + NO_PROOF_UNPUBLISHED,
        }
        self.store.append('prospective_observations', observation_id=observation_id,
                          event_id=event_id, body=body)
        return observation_id

    def predictions(self) -> list[dict[str, Any]]:
        return [row for row in self.store.rows('prospective_observations')
                if (json_body(row).get('kind') == 'prediction')]

    def record_collection(self, observation_id: str, window_days: int,
                          payload: Mapping[str, Any], *, collected_at: str) -> str:
        if window_days not in WINDOWS_DAYS:
            raise ExperimentError(f'非法收集窗口: {window_days}')
        row = _json_body_from_id(self.store, observation_id)
        if row is None:
            raise ExperimentError(f'找不到预测记录: {observation_id}')
        event_id = str(row['event_id'])
        collection_id = f'collect:{observation_id}:{window_days}'
        body = {'schema': SCHEMA, 'kind': 'collection', 'parent_observation_id': observation_id,
                'window_days': window_days, 'collected_at': collected_at,
                'payload': dict(payload), 'disclaimer': NO_CAUSAL_CLAIM}
        self.store.append('prospective_observations', observation_id=collection_id,
                          event_id=event_id, body=body)
        return collection_id

    def collections(self, observation_id: str) -> list[dict[str, Any]]:
        return [json_body(row) for row in self.store.rows('prospective_observations',
                where={'event_id': _event_of(self.store, observation_id) or ''})
                if json_body(row).get('parent_observation_id') == observation_id]

    def pending(self, now: str) -> list[dict[str, Any]]:
        """Return (prediction, window) pairs whose observation date has arrived."""
        now_dt = _parse(now)
        pending: list[dict[str, Any]] = []
        for row in self.predictions():
            body = json_body(row)
            observed_windows = {int(c.get('window_days')) for c in self.collections(
                str(row['observation_id']))}
            predicted = _parse(body['predicted_at'])
            for days in WINDOWS_DAYS:
                if days in observed_windows:
                    continue
                if predicted + timedelta(days=days) <= now_dt:
                    pending.append({'observation_id': str(row['observation_id']),
                                    'event_id': str(row['event_id']),
                                    'predicted_at': body['predicted_at'],
                                    'window_days': days})
        return pending

    def collect_due(self, now: str, fetch_client: Any) -> dict[str, Any]:
        """Collect due windows with an injected read-only public fetch client."""
        if fetch_client is None:
            raise ExperimentError('必须注入公开信息 fetch client；本层不访问网络')
        collected: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        for item in self.pending(now):
            try:
                if hasattr(fetch_client, 'fetch') and callable(fetch_client.fetch):
                    payload = fetch_client.fetch(item['event_id'], item['window_days'],
                                                 as_of=now)
                elif callable(fetch_client):
                    payload = fetch_client(item['event_id'], item['window_days'], as_of=now)
                else:
                    raise ExperimentError(f'不支持的 fetch client: {type(fetch_client)!r}')
                self.record_collection(item['observation_id'], item['window_days'],
                                       dict(payload or {}), collected_at=now)
                collected.append(dict(item, status='collected'))
            except Exception as exc:
                failures.append(dict(item, status='fetch_failed',
                                     error=f'{type(exc).__name__}: {exc}'))
        return {'collected': collected, 'failures': failures, 'as_of': now,
                'disclaimer': NO_CAUSAL_CLAIM + ' ' + NO_PROOF_UNPUBLISHED}


def json_body(row: Mapping[str, Any]) -> dict[str, Any]:
    import json
    raw = row.get('body')
    if isinstance(raw, str):
        try:
            return dict(json.loads(raw))
        except (ValueError, TypeError):
            return {}
    return dict(raw or {})


def _json_body_from_id(store: OpsEvalStore, observation_id: str) -> dict[str, Any] | None:
    for row in store.rows('prospective_observations', where={'observation_id': observation_id}):
        return json_body(row)
    return None


def _event_of(store: OpsEvalStore, observation_id: str) -> str | None:
    for row in store.rows('prospective_observations', where={'observation_id': observation_id}):
        return str(row.get('event_id') or '')
    return None


def analyze_matching(prediction: Mapping[str, Any], collection: Mapping[str, Any],
                     *, baseline: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Descriptive match by game / time / format / baseline — never causal."""
    payload = collection.get('payload') or {}
    base = dict(baseline or prediction.get('baseline') or {})
    pairs: list[dict[str, Any]] = []
    for metric, value in (payload.get('metrics') or {}).items():
        reference = base.get(metric)
        if isinstance(reference, (int, float)) and isinstance(value, (int, float)):
            delta = float(value) - float(reference)
            ratio = (float(value) / float(reference)) if reference else None
            pairs.append({'metric': str(metric), 'observed': float(value),
                          'baseline': float(reference), 'delta': delta, 'ratio': ratio})
    dimensions = {
        'game_matched': bool(prediction.get('game') and
                             (prediction.get('game') == payload.get('game') or
                              str(prediction.get('game')) in str(payload.get('games') or ''))),
        'time_window_days': int(collection.get('window_days') or 0),
        'format_matched': bool(prediction.get('activity_format') and
                               prediction.get('activity_format') == payload.get('activity_format')),
        'baseline_available': bool(base),
    }
    return {
        'schema': SCHEMA, 'comparisons': pairs, 'match_dimensions': dimensions,
        'n_metrics': len(pairs),
        'evidence_level': 'descriptive_public_observation_only',
        'causal_claim': False,
        'unpublished_idea_proof': False,
        'disclaimer': NO_CAUSAL_CLAIM + ' ' + NO_PROOF_UNPUBLISHED,
    }


def analyze_event(log: ProspectiveLog, event_id: str) -> dict[str, Any]:
    """Summarise one event's window coverage and matched observations."""
    rows = [json_body(row) for row in log.store.rows('prospective_observations',
                                                     where={'event_id': event_id})]
    predictions = [row for row in rows if row.get('kind') == 'prediction']
    collections = [row for row in rows if row.get('kind') == 'collection']
    sections = []
    for prediction in predictions:
        for collection in collections:
            if collection.get('parent_observation_id') != prediction.get('observation_id'):
                continue
            sections.append(analyze_matching(prediction, collection))
    due = len(predictions) * len(WINDOWS_DAYS)
    return {'schema': SCHEMA, 'event_id': event_id,
            'n_predictions': len(predictions), 'n_collections': len(collections),
            'window_coverage': (len(collections) / due) if due else None,
            'sections': sections, 'causal_claim': False,
            'disclaimer': NO_CAUSAL_CLAIM + ' ' + NO_PROOF_UNPUBLISHED}
