"""V4 real-business acquisition pilot: public TapTap event -> replayable evidence.

This runner is deliberately narrower than a production collector:

- reads a frozen event list (public HTTPS pages only);
- runs ``adaptive`` and ``legacy_v3`` through the real isolated browser driver;
- keeps every failure, receipt, cost unit and egress decision;
- requires semantic ``article_body`` evidence before writing a research pack;
- never calls a model, never publishes, and never claims fact correctness.

The generated ``evidence.json`` is compatible with
``scripts/business_event_pack.py --replay-dir`` so the existing content and
review layers can consume exactly the text observed by the browser.

Usage::

    python -X utf8 scripts/v4_live_business_pilot.py \
        --events docs_local/evaluations/v4-live-business-pilot-20261125/events.json \
        --out docs_local/evaluations/v4-live-business-pilot-20261125
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from acquisition import model  # noqa: E402
from acquisition.harness import AcquisitionHarness  # noqa: E402
from acquisition.live_driver import PlaywrightDriver  # noqa: E402
from acquisition.live_pilot import RecordingDriver  # noqa: E402
from acquisition.policy import AdaptiveObservationPolicy, LegacyV3Policy  # noqa: E402
from acquisition.store import AcquisitionStore  # noqa: E402
from context.delivery_review import is_safe_event_id  # noqa: E402
from context.file_io import atomic_write_json, atomic_write_text, output_lock  # noqa: E402

SCHEMA = 'v4-live-business-pilot-v0.1'
DEFAULT_BUDGET = model.Budget(max_units=24, max_captures=8, max_ocr_calls=8,
                              max_vlm_calls=0, max_steps=30)
POLICIES = ('adaptive', 'legacy_v3')
MIN_ARTICLE_CHARS = 200


class PilotError(RuntimeError):
    """A frozen input or pilot output violates the business-pilot contract."""


@dataclass(frozen=True)
class BusinessEvent:
    event_id: str
    url: str
    title: str
    source: str
    published_at: str
    objective: str
    allowed_hosts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not is_safe_event_id(self.event_id):
            raise ValueError('event.event_id 不是安全的单层目录名')
        parsed = urlsplit(self.url)
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username
                or parsed.password or parsed.port not in (None, 443)):
            raise ValueError('event.url 必须是公开 HTTPS 页面')
        host = parsed.hostname.lower()
        if not isinstance(self.allowed_hosts, (list, tuple)) or not self.allowed_hosts:
            raise ValueError('event.allowed_hosts 必须是非空数组')
        hosts: list[str] = []
        for raw in self.allowed_hosts:
            if not isinstance(raw, str) or not raw.strip():
                raise ValueError('event.allowed_hosts 含空 host')
            item = raw.strip().lower()
            if not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?', item):
                raise ValueError(f'非法 host: {item}')
            if item not in hosts:
                hosts.append(item)
        if host not in hosts:
            raise ValueError('event.url 的 host 必须在 allowed_hosts 中')
        object.__setattr__(self, 'allowed_hosts', tuple(hosts))

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> 'BusinessEvent':
        if not isinstance(value, Mapping):
            raise ValueError('event 必须是对象')
        fields: dict[str, str] = {}
        for key in ('event_id', 'url', 'title', 'source', 'published_at', 'objective'):
            item = value.get(key)
            if not isinstance(item, str) or not item.strip():
                raise ValueError(f'event.{key} 不能为空')
            fields[key] = item.strip()
        if not is_safe_event_id(fields['event_id']):
            raise ValueError('event.event_id 不是安全的单层目录名')
        parsed = urlsplit(fields['url'])
        if (parsed.scheme != 'https' or not parsed.hostname or parsed.username
                or parsed.password or parsed.port not in (None, 443)):
            raise ValueError('event.url 必须是公开 HTTPS 页面')
        host = parsed.hostname.lower()
        raw_hosts = value.get('allowed_hosts', (host,))
        if not isinstance(raw_hosts, (list, tuple)) or not raw_hosts:
            raise ValueError('event.allowed_hosts 必须是非空数组')
        hosts: list[str] = []
        for raw in raw_hosts:
            if not isinstance(raw, str) or not raw.strip():
                raise ValueError('event.allowed_hosts 含空 host')
            item = raw.strip().lower()
            if not re.fullmatch(r'[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?', item):
                raise ValueError(f'非法 host: {item}')
            if item not in hosts:
                hosts.append(item)
        if host not in hosts:
            raise ValueError('event.url 的 host 必须在 allowed_hosts 中')
        return cls(**fields, allowed_hosts=tuple(hosts))

    def as_dict(self) -> dict[str, Any]:
        return {'event_id': self.event_id, 'url': self.url, 'title': self.title,
                'source': self.source, 'published_at': self.published_at,
                'objective': self.objective, 'allowed_hosts': list(self.allowed_hosts)}


def load_events(path: str | Path) -> tuple[BusinessEvent, ...]:
    raw = json.loads(Path(path).read_text(encoding='utf-8'))
    values = raw.get('events') if isinstance(raw, dict) else raw
    if not isinstance(values, list) or not values:
        raise ValueError('事件清单需要非空数组或 {"events": [...]}')
    events = tuple(BusinessEvent.from_dict(item) for item in values)
    ids = [item.event_id for item in events]
    if len(ids) != len(set(ids)):
        raise ValueError('event_id 不能重复')
    return events


def build_goal(event: BusinessEvent) -> model.ResearchGoal:
    objective = model.Objective(
        objective_id='post_body',
        question=event.objective,
        answer_kind='text',
        region_hints=('article_body',),
        required=True,
    )
    return model.ResearchGoal(
        task_id=f'business::{event.event_id}',
        question=event.objective,
        objectives=(objective,),
        allowed_hosts=event.allowed_hosts,
        policy_note='真实公开 TapTap 业务事件试点；候选证据不等于事实核验',
    )


def make_policy(name: str):
    if name == 'adaptive':
        return AdaptiveObservationPolicy()
    if name == 'legacy_v3':
        return LegacyV3Policy()
    raise ValueError(f'未知策略: {name}')


def _driver_factory(event: BusinessEvent, artifact_dir: Path) -> PlaywrightDriver:
    return PlaywrightDriver(
        url=event.url,
        allow_network=True,
        egress_allowlist=event.allowed_hosts,
        artifact_dir=artifact_dir,
        timeout=45,
    )


def _egress_records(driver: Any) -> list[dict[str, Any]]:
    records = []
    for item in getattr(driver, 'egress_records', ()) or ():
        records.append({
            'host': str(getattr(item, 'host', '')),
            'port': int(getattr(item, 'port', 0)),
            'resolved_ips': list(getattr(item, 'resolved_ips', ()) or ()),
            'decision': str(getattr(item, 'decision', '')),
            'reason': str(getattr(item, 'reason', '')),
            'bytes_in': int(getattr(item, 'bytes_in', 0)),
            'bytes_out': int(getattr(item, 'bytes_out', 0)),
            'at': str(getattr(item, 'at', '')),
        })
    return records


def _run_one(event: BusinessEvent, policy_name: str, *, artifacts_root: Path,
             driver_factory: Callable[..., Any], budgets: model.Budget,
             goal: model.ResearchGoal | None = None,
             run_label: str | None = None) -> dict[str, Any]:
    goal = goal or build_goal(event)
    label = run_label or policy_name
    if not re.fullmatch(r'[a-z0-9_:-]+', label):
        raise ValueError('run_label 含不安全字符')
    run_dir = artifacts_root / f'{event.event_id}__{label}'
    store_path = run_dir / 'store.sqlite3'
    record: dict[str, Any] = {
        'event_id': event.event_id,
        'policy': policy_name,
        'run_label': label,
        'executed': False,
        'failure_stage': '',
        'error': '',
        'artifacts': {'dir': str(run_dir), 'store': str(store_path)},
    }
    driver = None
    wrapper = None
    store = None
    trace = None
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        driver = driver_factory(event=event, artifact_dir=run_dir)
        wrapper = RecordingDriver(driver)
        store = AcquisitionStore(store_path)
        harness = AcquisitionHarness(wrapper, make_policy(policy_name), store,
                                     budgets=budgets)
        trace = harness.run(goal)
        record['executed'] = True
    except Exception as exc:
        record['failure_stage'] = 'harness' if store is not None else 'driver_construct'
        record['error'] = f'{type(exc).__name__}: {exc}'
        if store is not None:
            try:
                trace = store.trace(store.find_task(goal.task_id)['task_id'],
                                    goal, policy=policy_name, backend='playwright')
            except Exception:
                trace = None
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:
                pass
        if wrapper is not None:
            try:
                wrapper.close()
            except Exception:
                pass
        elif driver is not None:
            try:
                driver.close()
            except Exception:
                pass
        record['egress'] = _egress_records(wrapper or driver)
    record['launch'] = dict(getattr(wrapper or driver, 'launch_info', {}) or {})
    record['call_counts'] = dict(getattr(wrapper or driver, 'call_counts', {}) or {})
    if wrapper is not None and wrapper.initial_view is not None:
        view = wrapper.initial_view
        record['page'] = {
            'url': view.url,
            'title': view.title,
            'page_version': view.page_version,
            'blocked_reason': view.blocked_reason,
            'dom_text_chars': len(view.dom_text),
            'regions': [{'region_id': item.region_id, 'role': item.role,
                         'bbox': list(item.bbox), 'text_chars': len(item.text),
                         'visual_only': item.visual_only, 'lazy': item.lazy,
                         'requires': item.requires, 'blocked': item.blocked}
                        for item in view.regions],
        }
    if trace is not None:
        record['trace'] = trace.as_dict()
    return record


def _role_evidence(event: BusinessEvent, run: Mapping[str, Any], role: str, *,
                   min_chars: int = MIN_ARTICLE_CHARS) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if role not in model.REGION_ROLES or min_chars < 1:
        raise ValueError('role 或 min_chars 无效')
    trace = run.get('trace') if isinstance(run.get('trace'), dict) else {}
    evidence = trace.get('evidence') if isinstance(trace.get('evidence'), list) else []
    region_roles = {item.get('region_id'): item.get('role')
                    for item in (run.get('page', {}).get('regions') or [])}
    selected = [item for item in evidence
                if isinstance(item, dict)
                and region_roles.get(item.get('region')) == role
                and str(item.get('text') or '').strip()
                and item.get('page_version')]
    if not selected:
        raise PilotError(f'adaptive 未产出 {role} 语义证据；拒绝用整页噪声冒充目标区域')
    versions = {str(item.get('page_version')) for item in selected}
    if any(not re.fullmatch(r'sha256:[0-9a-f]{64}', version) for version in versions):
        raise PilotError(f'{role} 证据 page_version 无效')
    if len(versions) != 1:
        raise PilotError(f'{role} 证据跨越多个页面版本；拒绝混合成单一事件版本')
    parts: list[str] = []
    captures: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in selected:
        text = str(item.get('text') or '').strip()
        key = re.sub(r'\s+', '', text)
        if not key or key in seen:
            continue
        seen.add(key)
        parts.append(text)
        captures.append({k: item.get(k) for k in
                         ('capture_id', 'page_version', 'region', 'extraction',
                          'bbox', 'source_url', 'verified', 'at')})
    body = '\n'.join(parts).strip()
    if len(body) < min_chars:
        raise PilotError(f'{role} 正文过短（{len(body)} < {min_chars}）')
    page = run.get('page') or {}
    article = {
        'title': str(page.get('title') or event.title),
        'body': body,
        'url': event.url,
        'fetched_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
        'page_version': next(iter(versions)),
    }
    return article, captures


def _article_body(event: BusinessEvent, run: Mapping[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    return _role_evidence(event, run, 'article_body')


def _check(check_id: str, passed: bool, expected: str, actual: str) -> dict[str, Any]:
    return {'id': check_id, 'passed': bool(passed), 'expected': expected, 'actual': actual}


def _mechanical_checks(event: BusinessEvent, runs: Mapping[str, Mapping[str, Any]],
                       article: Mapping[str, Any] | None,
                       captures: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    adaptive = runs.get('adaptive') or {}
    baseline = runs.get('legacy_v3') or {}
    trace = adaptive.get('trace') or {}
    egress = adaptive.get('egress') or []
    allowed = [item for item in egress if item.get('decision') == 'allowed']
    denied = [item for item in egress if item.get('decision') == 'denied']
    bad_allowed = [item for item in allowed if item.get('host') not in event.allowed_hosts]
    baseline_egress = baseline.get('egress') or []
    baseline_allowed = [item for item in baseline_egress if item.get('decision') == 'allowed']
    baseline_bad_allowed = [item for item in baseline_allowed
                            if item.get('host') not in event.allowed_hosts]
    evidence = trace.get('evidence') or []
    return [
        _check('adaptive_executed', adaptive.get('executed') is True,
               'adaptive 已执行', str(adaptive.get('executed'))),
        _check('adaptive_succeeded', trace.get('status') == 'succeeded',
               'adaptive task succeeded', str(trace.get('status'))),
        _check('article_body_evidence', article is not None and bool(captures),
               '至少一条 article_body 证据', f'captures={len(captures)}'),
        _check('article_body_length', article is not None and len(article.get('body') or '') >= MIN_ARTICLE_CHARS,
               f'正文不少于 {MIN_ARTICLE_CHARS} 字',
               f"chars={len((article or {}).get('body') or '')}"),
        _check('evidence_bound_to_page_version', bool(captures) and all(
            str(item.get('page_version') or '').startswith('sha256:') for item in captures),
               '所有正文证据绑定 page_version', f'captures={len(captures)}'),
        _check('evidence_not_verified', bool(evidence) and all(item.get('verified') is False for item in evidence),
               '提取证据保持未核验', f"verified={sum(bool(item.get('verified')) for item in evidence)}"),
        _check('egress_records_available', bool(egress), '至少有出网审计记录', f'records={len(egress)}'),
        _check('egress_allowlist_respected', bool(allowed) and not bad_allowed,
               'allowed 连接只允许冻结 host',
               f"allowed={len(allowed)} denied={len(denied)} violations={len(bad_allowed)}"),
        _check('legacy_v3_baseline_executed', baseline.get('executed') is True,
               'legacy_v3 基线已执行', str(baseline.get('executed'))),
        _check('legacy_v3_baseline_succeeded', (baseline.get('trace') or {}).get('status') == 'succeeded',
               'legacy_v3 task succeeded', str((baseline.get('trace') or {}).get('status'))),
        _check('legacy_v3_egress_allowlist_respected',
               bool(baseline_egress) and not baseline_bad_allowed,
               'legacy_v3 allowed 连接只允许冻结 host',
               f"records={len(baseline_egress)} violations={len(baseline_bad_allowed)}"),
    ]


def _summary(event: BusinessEvent, runs: Mapping[str, Mapping[str, Any]],
             article: Mapping[str, Any] | None, *, delivered: bool | None = None) -> dict[str, Any]:
    adaptive = runs.get('adaptive') or {}
    baseline = runs.get('legacy_v3') or {}
    return {
        'event_id': event.event_id,
        'title': event.title,
        'url': event.url,
        'delivered': article is not None if delivered is None else delivered,
        'article_chars': len((article or {}).get('body') or ''),
        'page_version': (article or {}).get('page_version') or (
            (adaptive.get('trace') or {}).get('page_versions', [None])[0]
            if (adaptive.get('trace') or {}).get('page_versions') else None),
        'adaptive': {'status': (adaptive.get('trace') or {}).get('status'),
                     'stop_reason': (adaptive.get('trace') or {}).get('stop_reason'),
                     'cost': (adaptive.get('trace') or {}).get('cost'),
                     'steps': (adaptive.get('trace') or {}).get('steps'),
                     'evidence_count': len((adaptive.get('trace') or {}).get('evidence') or [])},
        'legacy_v3': {'status': (baseline.get('trace') or {}).get('status'),
                      'stop_reason': (baseline.get('trace') or {}).get('stop_reason'),
                      'cost': (baseline.get('trace') or {}).get('cost'),
                      'steps': (baseline.get('trace') or {}).get('steps'),
                      'evidence_count': len((baseline.get('trace') or {}).get('evidence') or [])},
    }


def _render_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        '# V4 真实 TapTap 业务事件取证试点',
        '',
        f"- Schema：`{report.get('schema')}`",
        f"- 运行时间：{report.get('started_at')}（UTC+08）",
        f"- 事件：{report.get('event', {}).get('title')}",
        f"- 来源：{report.get('event', {}).get('url')}",
        f"- 机械检查：{'通过' if report.get('checks_passed') else '未通过'}",
        '',
        '## 结论边界',
        '',
        '本报告只证明动态浏览器与出网隔离在指定公开页面上按设计运行，'
        '不证明帖子内容真实、不证明排名/商业因果、不代表人工审核或发布许可。',
        '',
        '## 策略对照',
        '',
        '| 策略 | 状态 | 停止原因 | 成本单位 | 步数 | 证据数 |',
        '|---|---|---|---:|---:|---:|',
    ]
    for name in POLICIES:
        run = (report.get('runs') or {}).get(name) or {}
        trace = run.get('trace') or {}
        cost = trace.get('cost') or {}
        lines.append(f"| {name} | {trace.get('status') or run.get('error') or '未执行'} | "
                     f"{trace.get('stop_reason') or '-'} | {cost.get('units', '-')} | "
                     f"{trace.get('steps', '-')} | {len(trace.get('evidence') or [])} |")
    lines.extend(['', '## 机械检查', ''])
    for item in report.get('mechanical_checks') or []:
        lines.append(f"- {'✅' if item.get('passed') else '❌'} `{item.get('id')}`："
                     f"{item.get('actual')}（期望：{item.get('expected')}）")
    lines.extend(['', '## 人工核查项', ''])
    for item in report.get('human_review') or []:
        lines.append(f"- [ ] {item}")
    lines.extend(['', '## 失败与出网拒绝', ''])
    failures = report.get('failures') or []
    if failures:
        for item in failures:
            lines.append(f"- {item.get('policy')}: {item.get('detail')}")
    else:
        lines.append('- 无')
    denied = [item for run in (report.get('runs') or {}).values()
              for item in (run.get('egress') or []) if item.get('decision') == 'denied']
    lines.append(f'- 出网拒绝记录：{len(denied)} 条（全部保留在 JSON）')
    return '\n'.join(lines) + '\n'


def run_pilot(events: Sequence[BusinessEvent], out_dir: str | Path, *,
              driver_factory: Callable[..., Any] = _driver_factory,
              budgets: model.Budget = DEFAULT_BUDGET) -> dict[str, Any]:
    if not events:
        raise ValueError('events 不能为空')
    events = tuple(BusinessEvent.from_dict(item.as_dict()) for item in events)
    ids = [item.event_id for item in events]
    if len(ids) != len(set(ids)):
        raise ValueError('event_id 不能重复')
    out_dir = Path(out_dir)
    started_at = time.strftime('%Y-%m-%dT%H:%M:%S%z')
    reports: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    with output_lock(out_dir):
        for event in events:
            event_failures: list[dict[str, Any]] = []
            runs: dict[str, dict[str, Any]] = {}
            for policy_name in POLICIES:
                run = _run_one(event, policy_name, artifacts_root=out_dir / 'acquisition',
                               driver_factory=driver_factory, budgets=budgets)
                runs[policy_name] = run
                if run.get('error'):
                    event_failures.append({'event_id': event.event_id, 'policy': policy_name,
                                           'detail': run['error']})
                trace = run.get('trace') or {}
                if trace.get('status') not in ('succeeded',):
                    event_failures.append({'event_id': event.event_id, 'policy': policy_name,
                                           'detail': f"{trace.get('status') or 'no_trace'}:"
                                                     f"{trace.get('stop_reason') or run.get('error') or 'unknown'}"})
            article = None
            captures: list[dict[str, Any]] = []
            pack_error = ''
            try:
                article, captures = _article_body(event, runs['adaptive'])
            except PilotError as exc:
                pack_error = str(exc)
                event_failures.append({'event_id': event.event_id, 'policy': 'adaptive',
                                       'detail': pack_error})
            failures.extend(event_failures)
            checks = _mechanical_checks(event, runs, article, captures)
            delivered = article is not None and all(item['passed'] for item in checks)
            report = {
                'schema': SCHEMA,
                'run_id': uuid.uuid4().hex,
                'started_at': started_at,
                'finished_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'),
                'event': event.as_dict(),
                'runs': runs,
                'summary': _summary(event, runs, article, delivered=delivered),
                'mechanical_checks': checks,
                'checks_passed': all(item['passed'] for item in checks),
                'human_review': [
                    '核对 article_body 是否为目标帖子正文，而非侧栏推荐或评论噪声',
                    '逐条核对帖子转述、第三方数据与作者判断的边界',
                    '确认引用、图片与发布位置的使用权限',
                    '在共享前端完成人工审核；自动检查通过不等于批准发布',
                ],
                'failures': event_failures,
                'conclusion': '真实公开页面上的动态取证机制试点；不等于事实核验或业务效果验证',
            }
            reports.append(report)
            atomic_write_json(out_dir / f'{event.event_id}-pilot.json', report)
            atomic_write_text(out_dir / f'{event.event_id}-pilot.md', _render_markdown(report))
            if delivered:
                folder = out_dir / event.event_id
                folder.mkdir(parents=True, exist_ok=True)
                adaptive = runs['adaptive']
                trace = adaptive.get('trace') or {}
                evidence_payload = {
                    'event': {k: getattr(event, k) for k in
                              ('event_id', 'url', 'title', 'source', 'published_at', 'objective')},
                    'article': article,
                    'acquisition': {
                        'schema': 'v4-business-acquisition-v0.1',
                        'pilot_run_id': report['run_id'],
                        'policy': 'adaptive',
                        'page_version': captures[0].get('page_version'),
                        'captures': captures,
                        'cost': trace.get('cost'),
                        'steps': trace.get('steps'),
                        'stop_reason': trace.get('stop_reason'),
                        'egress': adaptive.get('egress') or [],
                        'body_sha256': hashlib.sha256(article['body'].encode('utf-8')).hexdigest(),
                    },
                    'verification': {
                        'public_page_fetched': True,
                        'independent_fact_check': False,
                        'note': '正文来自动态浏览器 article_body 证据；帖子说法、第三方数据与作者判断均未独立核实。',
                    },
                }
                atomic_write_json(folder / 'evidence.json', evidence_payload)
            else:
                # A failed rerun must not leave an older success-looking pack that
                # downstream replay could silently consume.
                stale_evidence = out_dir / event.event_id / 'evidence.json'
                if stale_evidence.is_file():
                    stale_evidence.unlink()
            atomic_write_json(out_dir / 'summary.json', {
                'schema': 'v4-live-business-pack-v0.1',
                'events': [item_report['summary'] for item_report in reports],
            })
    return {'schema': SCHEMA, 'out': str(out_dir), 'reports': reports,
            'checks_passed': all(item['checks_passed'] for item in reports),
            'failures': failures}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='V4 真实 TapTap 业务事件动态取证试点')
    parser.add_argument('--events', required=True, help='冻结事件清单 JSON')
    parser.add_argument('--out', required=True, help='本地输出目录（不自动公开导出）')
    return parser


def main(argv: Any = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        events = load_events(args.events)
        result = run_pilot(events, args.out)
    except (OSError, ValueError, PilotError) as exc:
        print(f'试点失败: {type(exc).__name__}: {exc}', file=sys.stderr)
        return 2
    print(json.dumps({'out': result['out'], 'events': len(result['reports']),
                      'checks_passed': result['checks_passed'],
                      'failures': result['failures']}, ensure_ascii=False, indent=2))
    return 0 if result['checks_passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
