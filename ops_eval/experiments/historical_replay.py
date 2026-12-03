# -*- coding: utf-8 -*-
"""Historical replay with a temporal freeze (spec §11).

Inputs are frozen at a past cut-off; only material captured on or before that
instant is visible to the predictor.  Public operations appearing *after* the
cut-off are then collected through an injected fetch client and compared.

Two rules are enforced in code:

* non-adoption is reported as **inconclusive**, never as a wrong prediction —
  budget, schedule and staffing are not observable;
* no causal claim is made — matching public behaviour is external validity for
  trend/opportunity recognition only.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

from ops_eval.store import OpsEvalStore, content_hash

from .common import (
    DESIGN_PARAMETER_NOTE, ExperimentError, call_model, experiment_run_id,
    record_run, utc_timestamp,
)
from ops_eval.statistics import bootstrap

SCHEMA = 'opseval-historical-replay-v0.1'
DIMENSIONS = ('hotspot_selection', 'game_matching', 'content_trend',
              'activity_format', 'player_demand')
NON_ADOPTION_NOTE = (
    '未被实际采用的创意不计为错误：预算、排期、人员与内部决策不可观测，'
    '统一记为无法判定（inconclusive）。'
)
NO_CAUSAL_CLAIM = '本实验只对照公开可观察行为，不建立因果关系，不证明创意导致增长。'


@dataclass(frozen=True)
class FreezePoint:
    cutoff: str
    events: tuple[dict[str, Any], ...]
    frozen_hash: str
    n_dropped_future_records: int

    def as_dict(self) -> dict[str, Any]:
        return {'cutoff': self.cutoff, 'events': list(self.events),
                'frozen_hash': self.frozen_hash,
                'n_dropped_future_records': self.n_dropped_future_records}


def freeze_inputs(events: Sequence[dict[str, Any]], cutoff: str) -> FreezePoint:
    """Drop every record captured after ``cutoff`` — no future leakage."""
    limit = utc_timestamp(cutoff)
    if limit is None:
        raise ExperimentError(f'无法解析冻结时间点: {cutoff!r}')
    kept: list[dict[str, Any]] = []
    dropped = 0
    for event in events:
        material = []
        for record in event.get('material') or []:
            stamp = utc_timestamp(record.get('captured_at'))
            if stamp is not None and stamp <= limit:
                material.append(dict(record))
            else:
                dropped += 1
        clone = dict(event)
        clone['material'] = material
        # A publication after the cut-off is an outcome, not a frozen input.
        published = utc_timestamp(event.get('published_at'))
        if published is not None and published > limit:
            clone.pop('published_at', None)
        kept.append(clone)
    return FreezePoint(cutoff=cutoff, events=tuple(kept),
                       frozen_hash=content_hash({'cutoff': cutoff, 'events': kept}),
                       n_dropped_future_records=dropped)


def _structured(text: str) -> Any:
    import json
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def generate_predictions(point: FreezePoint, predictor: Any, *, model: str = 'beam-free') -> list[dict[str, Any]]:
    """Call an injected predictor (callable or model client) on frozen inputs."""
    if predictor is None:
        raise ExperimentError('历史回溯必须注入 predictor 或模型客户端')
    prompt = ('仅使用以下冻结资料（不得使用冻结时间点之后的信息），'
              '预测热点选择、游戏匹配、内容趋势、活动形式与玩家需求。'
              '返回 JSON 数组，每项含 event_id/dimension/prediction/target。\n'
              + content_hash(point.as_dict()) + '\n'
              + '\n'.join(f"{e.get('event_id', '')}: {e.get('title', '')}" for e in point.events))
    if hasattr(predictor, 'complete') or callable(predictor) and not hasattr(predictor, 'run'):
        raw = call_model(predictor, prompt, model=model)
        parsed = _structured(raw)
        if not isinstance(parsed, list):
            raise ExperimentError('模型预测不是结构化 JSON 数组，无法用于历史回溯对比')
        predictions = [dict(item) for item in parsed]
    elif hasattr(predictor, 'run') and callable(predictor.run):
        result = predictor.run(point.as_dict())
        predictions = [dict(item) for item in (result if isinstance(result, list) else result.get('predictions', []))]
    else:
        raise ExperimentError(f'不支持的 predictor 类型: {type(predictor)!r}')
    for item in predictions:
        if item.get('dimension') not in DIMENSIONS:
            raise ExperimentError(f'未知预测维度: {item.get("dimension")!r}')
        item.setdefault('frozen_hash', point.frozen_hash)
        item.setdefault('target', '')
    return predictions


def collect_observations(
    fetch_client: Any,
    predictions: Sequence[dict[str, Any]],
    *,
    cutoff: str,
    as_of: str | None = None,
) -> dict[str, Any]:
    """Fetch public outcomes after the cut-off through an injected client."""
    if fetch_client is None:
        raise ExperimentError('必须注入只读公开信息 fetch client')
    limit = utc_timestamp(cutoff)
    observations: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for prediction in predictions:
        key = (str(prediction.get('event_id', '')), str(prediction.get('dimension', '')))
        if key in seen:
            continue
        seen.add(key)
        try:
            if hasattr(fetch_client, 'fetch') and callable(fetch_client.fetch):
                rows = fetch_client.fetch(key[0], key[1], since=cutoff, as_of=as_of)
            elif callable(fetch_client):
                rows = fetch_client(key[0], key[1], since=cutoff)
            else:
                raise ExperimentError(f'不支持的 fetch client: {type(fetch_client)!r}')
        except Exception as exc:
            failures.append({'event_id': key[0], 'dimension': key[1],
                             'error': f'{type(exc).__name__}: {exc}'})
            continue
        for row in rows or []:
            stamp = utc_timestamp(row.get('observed_at') or row.get('published_at'))
            if stamp is None or (limit is not None and stamp <= limit):
                continue  # not a post-cut-off observation
            observations.append(dict(row, event_id=key[0], dimension=key[1]))
    return {'observations': observations, 'fetch_failures': failures, 'cutoff': cutoff}


def _target_match(prediction: dict[str, Any], observation: dict[str, Any]) -> bool:
    target = str(prediction.get('target') or '').strip().casefold()
    text = str(observation.get('description') or observation.get('title') or '').casefold()
    if not target:
        return False
    return target in text or text in target


def compare(predictions: Sequence[dict[str, Any]], collected: Mapping[str, Any]) -> dict[str, Any]:
    """Score only observable decisions; non-adoption is never a miss."""
    by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in collected.get('observations') or []:
        by_key.setdefault((str(row.get('event_id', '')), str(row.get('dimension', ''))), []).append(row)
    rows: list[dict[str, Any]] = []
    counts = {dim: {'hit': 0, 'miss': 0, 'inconclusive': 0, 'no_observation': 0}
              for dim in DIMENSIONS}
    for prediction in predictions:
        key = (str(prediction.get('event_id', '')), str(prediction.get('dimension', '')))
        observed = by_key.get(key) or []
        adopted = [row for row in observed if bool(row.get('adopted'))]
        if not observed:
            status = 'no_observation'
        elif not adopted:
            # Public record shows no adoption: budget/schedule invisible.
            status = 'inconclusive'
        else:
            status = 'hit' if any(_target_match(prediction, row) for row in adopted) else 'miss'
        counts[key[1]][status] = counts[key[1]].get(status, 0) + 1
        rows.append({'event_id': key[0], 'dimension': key[1],
                     'prediction': prediction.get('prediction', ''),
                     'target': prediction.get('target', ''), 'status': status,
                     'n_observations': len(observed)})
    per_dimension: dict[str, Any] = {}
    for dim, values in counts.items():
        scored = values['hit'] + values['miss']
        per_dimension[dim] = {
            **values,
            'hit_rate': (values['hit'] / scored) if scored else None,
            'ci': bootstrap.wilson_interval(values['hit'], scored, confidence=0.95),
        }
    total_hit = sum(v['hit'] for v in counts.values())
    total_miss = sum(v['miss'] for v in counts.values())
    return {
        'schema': SCHEMA, 'rows': rows, 'per_dimension': per_dimension,
        'hit_rate': (total_hit / (total_hit + total_miss)) if (total_hit + total_miss) else None,
        'ci': bootstrap.wilson_interval(total_hit, total_hit + total_miss, confidence=0.95),
        'n_predictions': len(predictions),
        'n_inconclusive': sum(v['inconclusive'] for v in counts.values()),
        'n_no_observation': sum(v['no_observation'] for v in counts.values()),
        'fetch_failures': list(collected.get('fetch_failures') or []),
        'notes': [NON_ADOPTION_NOTE, NO_CAUSAL_CLAIM, DESIGN_PARAMETER_NOTE],
        'proxy_only': True,
    }


def run_historical_replay(
    events: Sequence[dict[str, Any]],
    cutoff: str,
    predictor: Any,
    fetch_client: Any,
    *,
    store: OpsEvalStore | None = None,
) -> dict[str, Any]:
    """Full freeze → predict → observe → compare pipeline."""
    point = freeze_inputs(events, cutoff)
    predictions = generate_predictions(point, predictor)
    collected = collect_observations(fetch_client, predictions, cutoff=cutoff)
    report = compare(predictions, collected)
    report.update({'cutoff': cutoff, 'frozen_hash': point.frozen_hash,
                   'frozen_event_count': len(point.events),
                   'dropped_future_records': point.n_dropped_future_records,
                   'predictions': predictions})
    if store is not None:
        run_id = experiment_run_id('historical', 'replay', point.frozen_hash,
                                   {'cutoff': cutoff})
        record_run(store, run_id, report, {'hit_rate': report['hit_rate']})
    return report
