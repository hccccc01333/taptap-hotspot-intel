r"""V4.27 运行调度：把 V4 端到端研究变成可重跑、可恢复、可观测的定时任务。

定位：``scripts/v4_e2e_run.py`` 只负责**一次**端到端运行；本模块负责**什么时候跑、
失败了怎么办、跑完留下什么证据**。它不重新实现研究循环，也不改变生产默认（仍是 V3）。

三条硬约束：

1. **状态先行**：每次尝试开始前先落盘 ``running``，进程崩溃后用 ``resume`` 恢复，
   已成功的任务不再执行（幂等）；
2. **失败分类**：超时/网络/限流/5xx 可重试，配置/凭证/非法输入不重试——不制造重试风暴；
3. **只读证据**：``metrics.json`` / ``health.md`` 只描述本状态文件里的调度结果，
   不代表研究质量，也不代替人工评审。

用法::

    python -X utf8 scripts/v4_runtime.py run --plan jobs.json --state state.json
    python -X utf8 scripts/v4_runtime.py resume --plan jobs.json --state state.json
    python -X utf8 scripts/v4_runtime.py status --state state.json
    python -X utf8 scripts/v4_runtime.py stop --state state.json --reason "回滚演练"
    python -X utf8 scripts/v4_runtime.py start --state state.json

    # 离线演练（假运行器，不联网）：
    python -X utf8 scripts/v4_runtime.py run --plan jobs.json --state state.json \
        --runner fake --fake-script fake.json --now 2026-12-04T16:00:00+08:00

退出码：0=本轮全部成功/跳过；1=存在最终失败或依赖阻塞；2=计划/状态无效；
3=还有待重试或未到期任务；4=调度器已停止（本次未执行任何任务）。
"""
from __future__ import annotations

import argparse
import hashlib
import heapq
import json
import math
import os
import re
import subprocess
import sys
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402

TZ = timezone(timedelta(hours=8))

SCHEMA_PLAN = 'v4-runtime-plan-v1'
SCHEMA_STATE = 'v4-runtime-state-v1'
SCHEMA_METRICS = 'v4-runtime-metrics-v1'
SCHEMA_TICK = 'v4-runtime-tick-v1'
SCHEMA_FAKE_SCRIPT = 'v4-runtime-fake-script-v1'
SCHEMA_STOP = 'v4-runtime-stop-v1'
SCHEMA_FAKE_ARTIFACT = 'v4-runtime-fake-e2e-v0.1'

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_TIMEOUT_SECONDS = 600.0
DEFAULT_BACKOFF_SECONDS = 30.0
DEFAULT_BACKOFF_FACTOR = 2.0
DEFAULT_BACKOFF_MAX_SECONDS = 1800.0
DEFAULT_MAX_CONCURRENCY = 1
MAX_ATTEMPTS_CAP = 10
MAX_CONCURRENCY_CAP = 16
MAX_TIMEOUT_SECONDS = 86400.0
DEFAULT_OUT_ROOT = 'data/v4/e2e'
DEFAULT_DELIVERY_DIR = 'data/v4/deliveries'
HISTORY_LIMIT = 25

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2
EXIT_PENDING = 3
EXIT_STOPPED = 4

JOB_STATUSES = frozenset({'pending', 'running', 'succeeded', 'failed',
                          'skipped', 'blocked', 'interrupted'})
TERMINAL_STATUSES = frozenset({'succeeded', 'failed', 'skipped', 'blocked'})
RUN_STATUSES = frozenset({'idle', 'running', 'waiting', 'completed', 'failed',
                          'stopped'})

RETRYABLE_KINDS = frozenset({'timeout', 'network', 'rate_limited',
                             'server_error', 'unavailable'})
NON_RETRYABLE_KINDS = frozenset({'config', 'auth', 'forbidden', 'quota',
                                 'invalid', 'not_found', 'blocked', 'unknown',
                                 'internal', 'interrupted', 'dependency'})
FAILURE_KINDS = RETRYABLE_KINDS | NON_RETRYABLE_KINDS

_TIMEOUT_TOKENS = ('timeout', 'timed out', '超时')
_NETWORK_TOKENS = ('connection', 'connectionerror', 'network', 'dns',
                   'name resolution', 'refused', 'unreachable', '网络')
_AUTH_TOKENS = ('401', 'unauthorized', 'invalid api key', 'api key', 'apikey',
                'api_key', 'api-key', 'credential', 'authentication',
                '凭证', '未配置', 'not configured')
_RATE_TOKENS = ('429', 'rate limit', 'too many requests', '限流')
_QUOTA_TOKENS = ('402', 'quota', 'insufficient balance', 'budget_exhausted',
                 '余额', '配额')
_BLOCKED_TOKENS = ('403', 'forbidden', 'blocked', '封禁')
_INVALID_TOKENS = ('400', '422', 'invalid', 'bad request', '参数')
_CONFIG_TOKENS = ('config', '配置', 'not found', 'missing', 'planerror')

_JOB_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$')


# --------------------------------------------------------------------------- 错误
class PlanError(ValueError):
    """计划文件不合法。"""


class StateError(ValueError):
    """状态文件不合法或与计划不匹配。"""


class FakeScriptError(ValueError):
    """假运行器脚本不合法。"""


# --------------------------------------------------------------------------- 时间
def now_tz() -> datetime:
    """默认时钟（东八区）。测试/演练可注入自己的时钟。"""
    return datetime.now(TZ)


def as_tz(value: datetime | str | None) -> datetime | None:
    """把带/不带时区的时间或 ISO 字符串归一化到东八区；无效返回 None。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).strip()
        if not text:
            return None
        try:
            # Python 3.11+ 的 fromisoformat 已支持结尾 Z。
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    return parsed.replace(tzinfo=TZ) if parsed.tzinfo is None else parsed.astimezone(TZ)


def iso(dt: datetime) -> str:
    return as_tz(dt).isoformat(timespec='seconds')  # type: ignore[union-attr]


def _parse_iso(text: Any) -> datetime | None:
    return as_tz(text) if isinstance(text, str) else None


def _new_run_id(now: datetime) -> str:
    return 'run-' + now.strftime('%Y%m%dT%H%M%S') + '-' + os.urandom(3).hex()


# --------------------------------------------------------------------------- 数值校验
def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _finite(value: Any) -> bool:
    return _is_number(value) and math.isfinite(float(value))


def _require(condition: Any, message: str) -> None:
    if not condition:
        raise PlanError(message)


def _positive(value: Any, name: str, *, maximum: float | None = None) -> float:
    _require(_finite(value) and float(value) > 0, f'{name} 必须为正的有限数')
    number = float(value)
    if maximum is not None:
        _require(number <= maximum, f'{name} 不能超过 {maximum:g}')
    return number


def _bounded_int(value: Any, name: str, *, low: int, high: int) -> int:
    _require(_is_int(value) and low <= value <= high,
             f'{name} 必须是 {low}..{high} 之间的整数')
    return int(value)


# --------------------------------------------------------------------------- 数据模型
@dataclass(frozen=True)
class RetryPolicy:
    """计划级默认值：最大尝试、超时、并发与指数退避。"""

    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY
    backoff_seconds: float = DEFAULT_BACKOFF_SECONDS
    backoff_factor: float = DEFAULT_BACKOFF_FACTOR
    backoff_max_seconds: float = DEFAULT_BACKOFF_MAX_SECONDS
    retryable_kinds: frozenset[str] = RETRYABLE_KINDS

    def as_dict(self) -> dict[str, Any]:
        return {
            'max_attempts': self.max_attempts,
            'timeout_seconds': self.timeout_seconds,
            'max_concurrency': self.max_concurrency,
            'backoff_seconds': self.backoff_seconds,
            'backoff_factor': self.backoff_factor,
            'backoff_max_seconds': self.backoff_max_seconds,
            'retryable_kinds': sorted(self.retryable_kinds),
        }


@dataclass(frozen=True)
class Job:
    """一个待执行的端到端任务。"""

    id: str
    title: str
    event_type: str = 'event'
    urls: tuple[str, ...] = ()
    planner: str = 'template'
    enabled: bool = True
    depends_on: tuple[str, ...] = ()
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    out: Path | None = None
    delivery_dir: Path | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            'id': self.id,
            'title': self.title,
            'event_type': self.event_type,
            'urls': list(self.urls),
            'planner': self.planner,
            'enabled': self.enabled,
            'depends_on': list(self.depends_on),
            'max_attempts': self.max_attempts,
            'timeout_seconds': self.timeout_seconds,
            'out': str(self.out) if self.out is not None else None,
            'delivery_dir': (str(self.delivery_dir)
                             if self.delivery_dir is not None else None),
        }


@dataclass(frozen=True)
class Plan:
    """校验通过的调度计划。``order`` 是拓扑序，保证依赖先跑。"""

    name: str
    path: str
    base_dir: Path
    policy: RetryPolicy
    out_root: Path
    delivery_dir: Path
    jobs: tuple[Job, ...]
    order: tuple[str, ...]
    digest: str

    def job(self, job_id: str) -> Job:
        for job in self.jobs:
            if job.id == job_id:
                return job
        raise KeyError(job_id)

    def as_dict(self) -> dict[str, Any]:
        return {'name': self.name, 'digest': self.digest,
                'jobs': [job.as_dict() for job in self.jobs],
                'policy': self.policy.as_dict(),
                'out_root': str(self.out_root),
                'delivery_dir': str(self.delivery_dir)}


@dataclass(frozen=True)
class JobResult:
    """运行器返回的统一结果。失败必须带可分类的 ``kind``。"""

    ok: bool
    kind: str = 'ok'
    error: str = ''
    elapsed_seconds: float = 0.0
    provider_calls: int = 0
    estimated_cost_cny: float = 0.0
    output_dir: str = ''
    artifacts: dict[str, str] = field(default_factory=dict)
    skipped: bool = False
    note: str = ''

    @classmethod
    def success(cls, **kwargs: Any) -> JobResult:
        return cls(ok=True, **kwargs)

    @classmethod
    def failure(cls, kind: str, error: str, **kwargs: Any) -> JobResult:
        return cls(ok=False, kind=kind, error=error, **kwargs)


@dataclass(frozen=True)
class JobContext:
    """传给运行器的只读上下文（不要在这里改状态文件）。"""

    job: Job
    attempt: int
    now: datetime
    run_id: str
    out_root: Path
    delivery_dir: Path
    state_dir: Path


Runner = Callable[[Job, JobContext], JobResult | Mapping[str, Any] | None]


# --------------------------------------------------------------------------- 计划校验
_DEFAULT_FIELDS = {'max_attempts', 'timeout_seconds', 'max_concurrency',
                   'backoff_seconds', 'backoff_factor', 'backoff_max_seconds',
                   'out_root', 'delivery_dir', 'retryable_kinds'}
_JOB_FIELDS = {'id', 'title', 'event_type', 'urls', 'planner', 'enabled',
               'depends_on', 'max_attempts', 'timeout_seconds', 'out',
               'delivery_dir'}
_PLAN_FIELDS = {'schema', 'name', 'defaults', 'jobs'}


def _resolve_path(base: Path, value: str) -> Path:
    candidate = Path(value).expanduser()
    return candidate if candidate.is_absolute() else (base / candidate).resolve()


def _string_list(value: Any, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        items = [item.strip() for item in value.split(',') if item.strip()]
    elif isinstance(value, (list, tuple)):
        items = []
        for item in value:
            _require(isinstance(item, str) and item.strip(),
                     f'{name} 的每一项都必须是非空字符串')
            items.append(item.strip())
    else:
        raise PlanError(f'{name} 必须是字符串或字符串数组')
    return tuple(items)


def _parse_policy(raw: Any) -> tuple[RetryPolicy, dict[str, Any]]:
    """解析 defaults；返回策略与其余路径配置。"""
    if raw is None:
        raw = {}
    _require(isinstance(raw, dict), 'defaults 必须是 JSON 对象')
    unknown = sorted(set(raw) - _DEFAULT_FIELDS)
    _require(not unknown, f'defaults 含未知字段：{", ".join(unknown)}')
    max_attempts = _bounded_int(raw.get('max_attempts', DEFAULT_MAX_ATTEMPTS),
                                'defaults.max_attempts', low=1,
                                high=MAX_ATTEMPTS_CAP)
    timeout_seconds = _positive(raw.get('timeout_seconds', DEFAULT_TIMEOUT_SECONDS),
                                'defaults.timeout_seconds',
                                maximum=MAX_TIMEOUT_SECONDS)
    max_concurrency = _bounded_int(
        raw.get('max_concurrency', DEFAULT_MAX_CONCURRENCY),
        'defaults.max_concurrency', low=1, high=MAX_CONCURRENCY_CAP)
    backoff_seconds = _positive(raw.get('backoff_seconds', DEFAULT_BACKOFF_SECONDS),
                                'defaults.backoff_seconds', maximum=MAX_TIMEOUT_SECONDS)
    backoff_factor = _positive(raw.get('backoff_factor', DEFAULT_BACKOFF_FACTOR),
                               'defaults.backoff_factor', maximum=100.0)
    _require(backoff_factor >= 1.0, 'defaults.backoff_factor 不能小于 1')
    backoff_max_seconds = _positive(
        raw.get('backoff_max_seconds', DEFAULT_BACKOFF_MAX_SECONDS),
        'defaults.backoff_max_seconds', maximum=MAX_TIMEOUT_SECONDS)
    _require(backoff_max_seconds >= backoff_seconds,
             'defaults.backoff_max_seconds 不能小于 backoff_seconds')
    kinds = raw.get('retryable_kinds')
    if kinds is None:
        retryable = RETRYABLE_KINDS
    else:
        _require(isinstance(kinds, (list, tuple)) and kinds,
                 'defaults.retryable_kinds 必须是非空字符串数组')
        normalized = set()
        for kind in kinds:
            _require(isinstance(kind, str) and kind in FAILURE_KINDS,
                     f'defaults.retryable_kinds 含未知失败类型：{kind!r}')
            normalized.add(kind)
        retryable = frozenset(normalized)
    policy = RetryPolicy(max_attempts=max_attempts,
                         timeout_seconds=timeout_seconds,
                         max_concurrency=max_concurrency,
                         backoff_seconds=backoff_seconds,
                         backoff_factor=backoff_factor,
                         backoff_max_seconds=backoff_max_seconds,
                         retryable_kinds=retryable)
    rest = {key: raw[key] for key in ('out_root', 'delivery_dir') if key in raw}
    return policy, rest


def _validate_job(raw: Any, index: int, policy: RetryPolicy,
                  base: Path) -> Job:
    label = f'jobs[{index}]'
    _require(isinstance(raw, dict), f'{label} 必须是 JSON 对象')
    unknown = sorted(set(raw) - _JOB_FIELDS)
    _require(not unknown, f'{label} 含未知字段：{", ".join(unknown)}')
    job_id = raw.get('id')
    _require(isinstance(job_id, str) and bool(_JOB_ID_RE.match(job_id)),
             f'{label}.id 缺失或格式不合法（字母数字开头，最长 64）')
    title = raw.get('title')
    _require(isinstance(title, str) and title.strip(), f'{label}.title 不能为空')
    event_type = raw.get('event_type', 'event')
    _require(isinstance(event_type, str) and event_type.strip(),
             f'{label}.event_type 必须是非空字符串')
    planner = raw.get('planner', 'template')
    _require(planner in ('template', 'auto', 'model'),
             f'{label}.planner 必须是 template/auto/model')
    enabled = raw.get('enabled', True)
    _require(isinstance(enabled, bool), f'{label}.enabled 必须是布尔值')
    depends_raw = raw.get('depends_on', [])
    _require(isinstance(depends_raw, (list, tuple)),
             f'{label}.depends_on 必须是字符串数组')
    depends: list[str] = []
    for dep in depends_raw:
        _require(isinstance(dep, str) and dep, f'{label}.depends_on 含非法项')
        depends.append(dep)
    _require(len(set(depends)) == len(depends),
             f'{label}.depends_on 不能重复')
    _require(job_id not in depends, f'{label} 不能依赖自己')
    max_attempts = _bounded_int(raw.get('max_attempts', policy.max_attempts),
                                f'{label}.max_attempts', low=1,
                                high=MAX_ATTEMPTS_CAP)
    timeout_seconds = _positive(raw.get('timeout_seconds', policy.timeout_seconds),
                                f'{label}.timeout_seconds',
                                maximum=MAX_TIMEOUT_SECONDS)
    urls = _string_list(raw.get('urls', []), f'{label}.urls')
    out = raw.get('out')
    _require(out is None or (isinstance(out, str) and out.strip()),
             f'{label}.out 必须是非空字符串')
    delivery = raw.get('delivery_dir')
    _require(delivery is None or (isinstance(delivery, str) and delivery.strip()),
             f'{label}.delivery_dir 必须是非空字符串')
    return Job(id=job_id, title=title.strip(), event_type=event_type.strip(),
               urls=urls, planner=planner, enabled=enabled,
               depends_on=tuple(depends), max_attempts=max_attempts,
               timeout_seconds=timeout_seconds,
               out=_resolve_path(base, out) if out else None,
               delivery_dir=(_resolve_path(base, delivery) if delivery else None))


def _topological_order(jobs: Sequence[Job]) -> tuple[str, ...]:
    index = {job.id: position for position, job in enumerate(jobs)}
    children: dict[str, list[str]] = {job.id: [] for job in jobs}
    indegree: dict[str, int] = {}
    for job in jobs:
        indegree[job.id] = len(job.depends_on)
        for dep in job.depends_on:
            children[dep].append(job.id)
    ready = [(index[job.id], job.id) for job in jobs if not job.depends_on]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        _, job_id = heapq.heappop(ready)
        order.append(job_id)
        for child in children[job_id]:
            indegree[child] -= 1
            if indegree[child] == 0:
                heapq.heappush(ready, (index[child], child))
    if len(order) != len(jobs):
        cyclic = sorted(job_id for job_id, degree in indegree.items() if degree > 0)
        raise PlanError(f'任务依赖存在环：{", ".join(cyclic)}')
    return tuple(order)


def _plan_digest(name: str, policy: RetryPolicy, jobs: Sequence[Job]) -> str:
    canonical = json.dumps({
        'schema': SCHEMA_PLAN,
        'name': name,
        'policy': policy.as_dict(),
        'jobs': [job.as_dict() for job in jobs],
    }, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    return 'sha256:' + hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:16]


def validate_plan(payload: Any, *, base_dir: Path | None = None,
                  path: str = '') -> Plan:
    """校验计划 JSON 并返回 :class:`Plan`；任何结构问题都抛 :class:`PlanError`。"""
    _require(isinstance(payload, dict), '计划必须是 JSON 对象')
    unknown = sorted(set(payload) - _PLAN_FIELDS)
    _require(not unknown, f'计划含未知字段：{", ".join(unknown)}')
    _require(payload.get('schema') == SCHEMA_PLAN,
             f'计划 schema 需为 {SCHEMA_PLAN}')
    base = Path(base_dir) if base_dir is not None else ROOT
    policy, extras = _parse_policy(payload.get('defaults'))
    raw_jobs = payload.get('jobs')
    _require(isinstance(raw_jobs, list), 'jobs 必须是数组')
    _require(bool(raw_jobs), '计划至少需要一个任务')
    jobs = [_validate_job(raw, index, policy, base)
            for index, raw in enumerate(raw_jobs)]
    ids = [job.id for job in jobs]
    duplicates = sorted({job_id for job_id in ids if ids.count(job_id) > 1})
    _require(not duplicates, f'任务 id 重复：{", ".join(duplicates)}')
    known = set(ids)
    for job in jobs:
        missing = [dep for dep in job.depends_on if dep not in known]
        _require(not missing,
                 f'任务 {job.id} 依赖了不存在的任务：{", ".join(missing)}')
    order = _topological_order(jobs)
    out_root = _resolve_path(base, str(extras.get('out_root', DEFAULT_OUT_ROOT)))
    delivery_dir = _resolve_path(
        base, str(extras.get('delivery_dir', DEFAULT_DELIVERY_DIR)))
    name = payload.get('name', Path(path).stem if path else 'v4-plan')
    _require(isinstance(name, str) and name.strip(), 'name 必须是非空字符串')
    return Plan(name=name.strip(), path=str(path), base_dir=base,
                policy=policy, out_root=out_root, delivery_dir=delivery_dir,
                jobs=tuple(jobs), order=order,
                digest=_plan_digest(name.strip(), policy, jobs))


def load_plan(path: str | Path) -> Plan:
    plan_path = Path(path)
    try:
        text = plan_path.read_text(encoding='utf-8-sig')
    except OSError as error:
        raise PlanError(f'计划文件不可读：{plan_path}（{error}）') from error
    try:
        payload = json.loads(text)
    except ValueError as error:
        raise PlanError(f'计划不是合法 JSON：{plan_path}（{error}）') from error
    return validate_plan(payload, base_dir=plan_path.resolve().parent,
                         path=str(plan_path))


# --------------------------------------------------------------------------- 状态
def _job_state(job: Job | None, *, job_id: str) -> dict[str, Any]:
    return {
        'status': 'pending',
        'attempts': 0,
        'max_attempts': job.max_attempts if job is not None else None,
        'last_error': None,
        'last_error_kind': None,
        'next_run_at': None,
        'started_at': None,
        'finished_at': None,
        'elapsed_seconds': 0.0,
        'elapsed_seconds_total': 0.0,
        'provider_calls': 0,
        'estimated_cost_cny': 0.0,
        'run_id': None,
        'result': None,
        'history': [],
        'orphan': False,
        'skip_reason': None,
    }


def new_state(plan: Plan, *, now: datetime, plan_path: str | Path | None = None) -> dict[str, Any]:
    """全新状态：所有任务 pending，调度器开启。"""
    stamp = iso(now)
    return {
        'schema': SCHEMA_STATE,
        'updated_at': stamp,
        'plan': {
            'path': (str(plan_path) if plan_path is not None else plan.path),
            'name': plan.name,
            'digest': plan.digest,
            'jobs': len(plan.jobs),
        },
        'scheduler': {
            'enabled': True,
            'stopped_at': None,
            'stopped_reason': '',
            'started_at': stamp,
        },
        'run': {
            'run_id': _new_run_id(now),
            'status': 'idle',
            'ticks': 0,
            'recoveries': 0,
            'pid': None,
            'started_at': None,
            'updated_at': stamp,
            'finished_at': None,
        },
        'jobs': {job.id: _job_state(job, job_id=job.id) for job in plan.jobs},
    }


def _normalize_entry(job_id: str, raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise StateError(f'状态文件中的任务 {job_id} 必须是 JSON 对象')
    entry = _job_state(None, job_id=job_id)
    entry.update(raw)
    status = entry.get('status')
    if status not in JOB_STATUSES:
        raise StateError(f'任务 {job_id} 的状态非法：{status!r}')
    if not _is_int(entry.get('attempts')) or entry['attempts'] < 0:
        raise StateError(f'任务 {job_id} 的 attempts 必须是非负整数')
    max_attempts = entry.get('max_attempts')
    if max_attempts is not None and (not _is_int(max_attempts) or max_attempts < 1):
        raise StateError(f'任务 {job_id} 的 max_attempts 必须是正整数')
    if not _is_int(entry.get('provider_calls')) or entry['provider_calls'] < 0:
        raise StateError(f'任务 {job_id} 的 provider_calls 必须是非负整数')
    if not _finite(entry.get('elapsed_seconds')) or entry['elapsed_seconds'] < 0:
        raise StateError(f'任务 {job_id} 的 elapsed_seconds 必须是非负数')
    if not _finite(entry.get('elapsed_seconds_total')) or entry['elapsed_seconds_total'] < 0:
        raise StateError(f'任务 {job_id} 的 elapsed_seconds_total 必须是非负数')
    if not _finite(entry.get('estimated_cost_cny')) or entry['estimated_cost_cny'] < 0:
        raise StateError(f'任务 {job_id} 的 estimated_cost_cny 必须是非负数')
    if not isinstance(entry.get('history', []), list):
        raise StateError(f'任务 {job_id} 的 history 必须是数组')
    next_run = entry.get('next_run_at')
    if next_run is not None and _parse_iso(next_run) is None:
        raise StateError(f'任务 {job_id} 的 next_run_at 不是合法时间')
    return entry


def _normalize_state(payload: Any, path: str | Path) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise StateError(f'状态文件必须是 JSON 对象：{path}')
    if payload.get('schema') != SCHEMA_STATE:
        raise StateError(f'状态文件 schema 需为 {SCHEMA_STATE}：{path}')
    plan_info = payload.get('plan')
    if not isinstance(plan_info, dict) or not plan_info.get('digest'):
        raise StateError(f'状态文件缺少 plan.digest：{path}')
    jobs = payload.get('jobs')
    if not isinstance(jobs, dict) or not jobs:
        raise StateError(f'状态文件缺少 jobs：{path}')
    normalized_jobs = {job_id: _normalize_entry(job_id, entry)
                       for job_id, entry in jobs.items()}
    scheduler = payload.get('scheduler')
    if scheduler is None:
        scheduler = {'enabled': True}
    if not isinstance(scheduler, dict) or not isinstance(scheduler.get('enabled', True), bool):
        raise StateError(f'状态文件的 scheduler 段不合法：{path}')
    scheduler = {'enabled': scheduler.get('enabled', True),
                 'stopped_at': scheduler.get('stopped_at'),
                 'stopped_reason': scheduler.get('stopped_reason') or '',
                 'started_at': scheduler.get('started_at')}
    run = payload.get('run')
    if not isinstance(run, dict):
        raise StateError(f'状态文件的 run 段不合法：{path}')
    status = run.get('status', 'idle')
    if status not in RUN_STATUSES:
        raise StateError(f'状态文件 run.status 非法：{status!r}')
    run = {'run_id': run.get('run_id') or _new_run_id(now_tz()),
           'status': status,
           'ticks': run.get('ticks') if _is_int(run.get('ticks')) else 0,
           'recoveries': (run.get('recoveries')
                          if _is_int(run.get('recoveries')) else 0),
           'pid': run.get('pid'),
           'started_at': run.get('started_at'),
           'updated_at': run.get('updated_at'),
           'finished_at': run.get('finished_at')}
    return {'schema': SCHEMA_STATE,
            'updated_at': payload.get('updated_at') or iso(now_tz()),
            'plan': {'path': str(plan_info.get('path') or ''),
                     'name': str(plan_info.get('name') or ''),
                     'digest': str(plan_info['digest']),
                     'jobs': (plan_info.get('jobs')
                              if _is_int(plan_info.get('jobs')) else len(normalized_jobs))},
            'scheduler': scheduler,
            'run': run,
            'jobs': normalized_jobs}


def load_state(path: str | Path) -> dict[str, Any] | None:
    """读取状态；文件不存在返回 None，损坏/结构非法抛 :class:`StateError`。"""
    state_path = Path(path)
    if not state_path.exists():
        return None
    try:
        text = state_path.read_text(encoding='utf-8-sig')
    except OSError as error:
        raise StateError(f'状态文件不可读：{state_path}（{error}）') from error
    try:
        payload = json.loads(text)
    except ValueError as error:
        raise StateError(f'状态文件不是合法 JSON：{state_path}（{error}）') from error
    return _normalize_state(payload, state_path)


def save_state(path: str | Path, state: dict[str, Any], *, now: datetime | None = None) -> None:
    state['updated_at'] = iso(now or now_tz())
    state.setdefault('run', {})['updated_at'] = state['updated_at']
    atomic_write_json(Path(path), state)


def _archive_file(path: Path, label: str, now: datetime) -> Path:
    """把旧文件挪到 ``<name>.<label>-<时间>.bak``（移动而非复制，避免再次读到坏文件）。"""
    target = path.with_name(f'{path.name}.{label}-{now.strftime("%Y%m%dT%H%M%S")}.bak')
    try:
        path.replace(target)
    except OSError:
        try:
            target.write_bytes(path.read_bytes())
            path.unlink(missing_ok=True)
        except OSError:
            pass
    return target


def _history(entry: dict[str, Any], record: dict[str, Any]) -> None:
    history = entry.setdefault('history', [])
    history.append(record)
    if len(history) > HISTORY_LIMIT:
        del history[:-HISTORY_LIMIT]


# --------------------------------------------------------------------------- 失败分类
def classify_failure(reason: str = '', *, exit_code: int | None = None,
                     timed_out: bool = False) -> str:
    """把失败文本/退出码归入 :data:`FAILURE_KINDS`；未知错误按 ``unknown`` 不重试。"""
    if timed_out:
        return 'timeout'
    if exit_code is not None:
        if exit_code == 0:
            return 'ok'
        if exit_code in (2, 3):
            return 'config'
    text = (reason or '').lower()
    if any(token in text for token in _TIMEOUT_TOKENS):
        return 'timeout'
    if any(token in text for token in _NETWORK_TOKENS):
        return 'network'
    if any(token in text for token in _AUTH_TOKENS):
        return 'auth'
    if any(token in text for token in _RATE_TOKENS):
        return 'rate_limited'
    if any(token in text for token in _QUOTA_TOKENS):
        return 'quota'
    if any(token in text for token in _BLOCKED_TOKENS):
        return 'forbidden'
    if any(token in text for token in _CONFIG_TOKENS):
        return 'config'
    if any(token in text for token in _INVALID_TOKENS):
        return 'invalid'
    return 'unknown'


def is_retryable(kind: str) -> bool:
    """该失败类型是否允许重试（仍受任务级最大尝试次数约束）。"""
    return kind in RETRYABLE_KINDS


def backoff_delay(attempt: int, policy: RetryPolicy) -> float:
    """第 ``attempt`` 次失败后的退避秒数：base×factor^(n-1)，封顶 max。"""
    if attempt < 1:
        raise ValueError('attempt 必须从 1 开始')
    delay = policy.backoff_seconds * (policy.backoff_factor ** (attempt - 1))
    return round(min(delay, policy.backoff_max_seconds), 3)


def _normalize_kind(kind: Any) -> str:
    text = str(kind or '').strip()
    return text if text in FAILURE_KINDS else 'unknown'


def _coerce_result(raw: Any, elapsed: float) -> JobResult:
    if isinstance(raw, JobResult):
        result = raw
    elif raw is None:
        return JobResult.failure('internal', '运行器返回了 None', elapsed_seconds=elapsed)
    elif isinstance(raw, Mapping):
        ok = raw.get('ok')
        if ok is None:
            ok = str(raw.get('status') or '') in ('ok', 'succeeded', 'success', 'skipped')
        ok = bool(ok)
        skipped = bool(raw.get('skipped'))
        kind = raw.get('kind') or raw.get('error_kind') or ('ok' if ok else 'unknown')
        calls = raw.get('provider_calls', raw.get('calls', 0))
        cost = raw.get('estimated_cost_cny', raw.get('cost', 0.0))
        elapsed_value = raw.get('elapsed_seconds', raw.get('elapsed', 0.0))
        result = JobResult(
            ok=ok, kind='ok' if ok else _normalize_kind(kind),
            error=str(raw.get('error') or ''),
            elapsed_seconds=(float(elapsed_value)
                             if _finite(elapsed_value) and float(elapsed_value) >= 0
                             else 0.0),
            provider_calls=int(calls) if _is_int(calls) and calls >= 0 else 0,
            estimated_cost_cny=(float(cost)
                                if _finite(cost) and float(cost) >= 0 else 0.0),
            output_dir=str(raw.get('output_dir') or ''),
            artifacts=dict(raw.get('artifacts') or {}),
            skipped=skipped,
            note=str(raw.get('note') or ''),
        )
    else:
        return JobResult.failure(
            'internal', f'运行器返回了不支持的类型：{type(raw).__name__}',
            elapsed_seconds=elapsed)
    if not result.ok and result.kind not in FAILURE_KINDS:
        result = replace(result, kind='unknown')
    if result.elapsed_seconds <= 0:
        result = replace(result, elapsed_seconds=round(max(0.0, elapsed), 3))
    return result


def _result_from_exception(exc: BaseException, elapsed: float) -> JobResult:
    if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        kind = 'timeout'
    elif isinstance(exc, ConnectionError):
        kind = 'network'
    else:
        kind = classify_failure(f'{type(exc).__name__}: {exc}')
    return JobResult.failure(kind, f'{type(exc).__name__}: {exc}',
                             elapsed_seconds=round(max(0.0, elapsed), 3))


def _record_result(entry: dict[str, Any], result: JobResult) -> None:
    entry['provider_calls'] = int(entry.get('provider_calls') or 0) + result.provider_calls
    entry['estimated_cost_cny'] = round(
        float(entry.get('estimated_cost_cny') or 0.0) + result.estimated_cost_cny, 6)
    entry['elapsed_seconds'] = result.elapsed_seconds
    entry['elapsed_seconds_total'] = round(
        float(entry.get('elapsed_seconds_total') or 0.0) + result.elapsed_seconds, 3)
    entry['result'] = {
        'status': 'skipped' if (result.ok and result.skipped)
                  else 'succeeded' if result.ok else 'failed',
        'kind': result.kind,
        'error': result.error or None,
        'elapsed_seconds': result.elapsed_seconds,
        'provider_calls': result.provider_calls,
        'estimated_cost_cny': result.estimated_cost_cny,
        'output_dir': result.output_dir or None,
        'artifacts': dict(result.artifacts),
        'note': result.note or None,
    }


# --------------------------------------------------------------------------- 状态迁移
def _mark_running(entry: dict[str, Any], *, attempt: int, now: datetime,
                  run_id: str) -> None:
    entry['status'] = 'running'
    entry['attempts'] = attempt
    entry['started_at'] = iso(now)
    entry['finished_at'] = None
    entry['run_id'] = run_id
    _history(entry, {'event': 'started', 'attempt': attempt, 'at': iso(now),
                     'run_id': run_id})


def _mark_success(entry: dict[str, Any], *, now: datetime,
                  run_id: str) -> None:
    entry['status'] = 'succeeded'
    entry['finished_at'] = iso(now)
    entry['next_run_at'] = None
    entry['last_error'] = None
    entry['last_error_kind'] = None
    entry['skip_reason'] = None
    _history(entry, {'event': 'succeeded', 'attempt': entry['attempts'],
                     'at': iso(now), 'run_id': run_id})


def _mark_skipped_result(entry: dict[str, Any], *, now: datetime,
                         run_id: str) -> None:
    entry['status'] = 'skipped'
    entry['finished_at'] = iso(now)
    entry['next_run_at'] = None
    entry['skip_reason'] = 'runner'
    _history(entry, {'event': 'skipped', 'attempt': entry['attempts'],
                     'at': iso(now), 'run_id': run_id,
                     'reason': '运行器判定无需执行'})


def _mark_failure(entry: dict[str, Any], result: JobResult, *, now: datetime,
                  policy: RetryPolicy, job: Job, run_id: str) -> tuple[bool, float | None]:
    """记录失败；返回 (是否等待重试, 退避秒数)。"""
    kind = _normalize_kind(result.kind)
    attempts = int(entry.get('attempts') or 0)
    retryable = (is_retryable(kind)
                 and kind in policy.retryable_kinds
                 and attempts < job.max_attempts)
    entry['last_error'] = result.error or kind
    entry['last_error_kind'] = kind
    entry['finished_at'] = iso(now)
    if retryable:
        delay = backoff_delay(attempts, policy)
        entry['status'] = 'pending'
        entry['next_run_at'] = iso(now + timedelta(seconds=delay))
        _history(entry, {'event': 'failed', 'attempt': attempts, 'at': iso(now),
                         'kind': kind, 'error': entry['last_error'],
                         'retryable': True, 'next_run_at': entry['next_run_at'],
                         'run_id': run_id})
        return True, delay
    entry['status'] = 'failed'
    entry['next_run_at'] = None
    _history(entry, {'event': 'failed', 'attempt': attempts, 'at': iso(now),
                     'kind': kind, 'error': entry['last_error'],
                     'retryable': False, 'run_id': run_id})
    return False, None


def _recover_crashed_run(state: dict[str, Any], *, now: datetime) -> list[str]:
    """上一次进程崩溃：把遗留的 running 任务标成 interrupted，交给下一轮重排。"""
    if state['run'].get('status') != 'running':
        return []
    recovered: list[str] = []
    for job_id, entry in state['jobs'].items():
        if entry.get('status') != 'running':
            continue
        entry['status'] = 'interrupted'
        entry['last_error'] = '上一次运行中断（进程崩溃或被杀），未确认结果'
        entry['last_error_kind'] = 'interrupted'
        entry['finished_at'] = iso(now)
        _history(entry, {'event': 'interrupted', 'attempt': entry.get('attempts'),
                         'at': iso(now), 'reason': 'crash_recovery'})
        recovered.append(job_id)
    state['run']['status'] = 'idle'
    state['run']['recoveries'] = int(state['run'].get('recoveries') or 0) + 1
    return recovered


def _requeue_rows(state: dict[str, Any], plan: Plan, *, now: datetime) -> list[str]:
    """把 interrupted / 因依赖阻塞的任务重新排入 pending；重试次数用尽则判失败。"""
    requeued: list[str] = []
    for job in plan.jobs:
        entry = state['jobs'][job.id]
        status = entry.get('status')
        if status == 'interrupted':
            if int(entry.get('attempts') or 0) >= job.max_attempts:
                entry['status'] = 'failed'
                entry['last_error'] = (entry.get('last_error')
                                       or '中断后已达最大尝试次数')
                entry['last_error_kind'] = entry.get('last_error_kind') or 'interrupted'
                entry['next_run_at'] = None
                _history(entry, {'event': 'failed', 'at': iso(now),
                                 'kind': entry['last_error_kind'],
                                 'error': entry['last_error'],
                                 'retryable': False,
                                 'reason': 'interrupted_exhausted'})
            else:
                entry['status'] = 'pending'
                entry['next_run_at'] = None
                _history(entry, {'event': 'requeued', 'at': iso(now),
                                 'reason': 'interrupted'})
                requeued.append(job.id)
        elif status == 'blocked':
            if all(state['jobs'][dep].get('status') == 'succeeded'
                   for dep in job.depends_on):
                entry['status'] = 'pending'
                entry['next_run_at'] = None
                entry['last_error'] = None
                entry['last_error_kind'] = None
                _history(entry, {'event': 'requeued', 'at': iso(now),
                                 'reason': 'dependency_satisfied'})
                requeued.append(job.id)
        elif status == 'skipped' and job.enabled and entry.get('skip_reason') == 'disabled':
            entry['status'] = 'pending'
            entry['next_run_at'] = None
            entry['skip_reason'] = None
            _history(entry, {'event': 'requeued', 'at': iso(now),
                             'reason': 'job_enabled'})
            requeued.append(job.id)
    return requeued


def _dependency_state(state: dict[str, Any], job: Job) -> tuple[str, str | None]:
    """返回 ('ok'|'waiting'|'blocked', 触发原因的任务 id)。"""
    for dep in job.depends_on:
        status = state['jobs'][dep].get('status')
        if status == 'succeeded':
            continue
        if status in ('failed', 'blocked', 'skipped'):
            return 'blocked', dep
        return 'waiting', dep
    return 'ok', None


def _is_due(entry: dict[str, Any], now: datetime) -> bool:
    next_run = _parse_iso(entry.get('next_run_at'))
    return next_run is None or next_run <= now


def _mark_blocked(state: dict[str, Any], job: Job, dep: str, *, now: datetime) -> None:
    entry = state['jobs'][job.id]
    entry['status'] = 'blocked'
    entry['finished_at'] = iso(now)
    entry['next_run_at'] = None
    entry['last_error'] = f'依赖任务 {dep} 未成功（{state["jobs"][dep].get("status")}）'
    entry['last_error_kind'] = 'dependency'
    _history(entry, {'event': 'blocked', 'at': iso(now), 'dependency': dep,
                     'reason': entry['last_error']})


def _mark_disabled(state: dict[str, Any], job: Job, *, now: datetime) -> None:
    entry = state['jobs'][job.id]
    entry['status'] = 'skipped'
    entry['finished_at'] = iso(now)
    entry['next_run_at'] = None
    entry['last_error'] = None
    entry['last_error_kind'] = None
    entry['skip_reason'] = 'disabled'
    _history(entry, {'event': 'skipped', 'at': iso(now), 'reason': 'job_disabled'})


# --------------------------------------------------------------------------- 结果汇总
def _job_rows(state: dict[str, Any], plan: Plan) -> list[dict[str, Any]]:
    rows = []
    for job in plan.jobs:
        entry = state['jobs'][job.id]
        rows.append({
            'job_id': job.id,
            'title': job.title,
            'status': entry.get('status'),
            'attempts': int(entry.get('attempts') or 0),
            'max_attempts': job.max_attempts,
            'elapsed_seconds': round(float(entry.get('elapsed_seconds') or 0.0), 3),
            'provider_calls': int(entry.get('provider_calls') or 0),
            'estimated_cost_cny': round(
                float(entry.get('estimated_cost_cny') or 0.0), 6),
            'next_run_at': entry.get('next_run_at'),
            'last_error': entry.get('last_error'),
            'last_error_kind': entry.get('last_error_kind'),
            'depends_on': list(job.depends_on),
            'enabled': job.enabled,
        })
    return rows


def _exit_and_status(state: dict[str, Any], plan: Plan) -> tuple[str, int]:
    statuses = [state['jobs'][job.id].get('status') for job in plan.jobs]
    if any(status in ('failed', 'blocked') for status in statuses):
        return 'failed', EXIT_FAILED
    if any(status in ('pending', 'interrupted', 'running') for status in statuses):
        return 'degraded', EXIT_PENDING
    return 'ok', EXIT_OK


def build_metrics(state: dict[str, Any], plan: Plan, *, now: datetime,
                  status: str, exit_code: int, command: str, runner_kind: str,
                  tick: Mapping[str, Any], warnings: Sequence[str],
                  plan_path: str, state_path: str,
                  backoffs: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """把状态与本轮执行汇总成 ``metrics.json``（只描述调度结果）。"""
    rows = _job_rows(state, plan)
    counts: dict[str, int] = {name: 0 for name in JOB_STATUSES}
    for row in rows:
        counts[row['status']] = counts.get(row['status'], 0) + 1
    attempts_total = sum(row['attempts'] for row in rows)
    retries_total = sum(max(0, row['attempts'] - 1) for row in rows)
    elapsed_values = [row['elapsed_seconds'] for row in rows
                      if row['elapsed_seconds'] > 0]
    slowest = (max(rows, key=lambda row: row['elapsed_seconds'])
               if elapsed_values else None)
    cumulative_calls = sum(row['provider_calls'] for row in rows)
    cumulative_cost = round(sum(row['estimated_cost_cny'] for row in rows), 6)
    tick_calls = sum(item.get('provider_calls', 0)
                     for item in tick.get('results', []))
    tick_cost = round(sum(item.get('estimated_cost_cny', 0.0)
                          for item in tick.get('results', [])), 6)
    failures = [{'job_id': row['job_id'], 'status': row['status'],
                 'kind': row['last_error_kind'], 'attempts': row['attempts'],
                 'error': row['last_error']}
                for row in rows if row['status'] in ('failed', 'blocked')]
    pending = [{'job_id': row['job_id'], 'next_run_at': row['next_run_at'],
                'last_error': row['last_error'], 'attempts': row['attempts']}
               for row in rows if row['status'] == 'pending']
    return {
        'schema': SCHEMA_METRICS,
        'generated_at': iso(now),
        'command': command,
        'status': status,
        'exit_code': exit_code,
        'run_id': state['run'].get('run_id'),
        'tick': int(state['run'].get('ticks') or 0),
        'runner': {'kind': runner_kind, 'live': runner_kind == 'subprocess'},
        'plan': {'path': plan_path, 'name': plan.name, 'digest': plan.digest,
                 'jobs': len(plan.jobs)},
        'state': {'path': state_path,
                  'scheduler_enabled': bool(state['scheduler'].get('enabled', True)),
                  'run_status': state['run'].get('status'),
                  'recoveries': int(state['run'].get('recoveries') or 0)},
        'totals': {'jobs': len(rows), **counts},
        'attempts': {'total': attempts_total, 'retries_total': retries_total,
                     'this_tick': len(tick.get('executed', []))},
        'durations': {
            'tick_wall_seconds': round(float(tick.get('wall_seconds') or 0.0), 3),
            'tick_attempt_seconds': round(
                float(tick.get('attempt_seconds') or 0.0), 3),
            'attempt_seconds_total': round(
                sum(float(state['jobs'][item.id].get('elapsed_seconds_total') or 0.0)
                    for item in plan.jobs), 3),
            'mean_attempt_seconds': (round(sum(elapsed_values) / len(elapsed_values), 3)
                                     if elapsed_values else 0.0),
            'slowest_job': slowest['job_id'] if slowest else None,
        },
        'providers': {
            'tick_calls': tick_calls,
            'tick_estimated_cost_cny': tick_cost,
            'cumulative_calls': cumulative_calls,
            'cumulative_estimated_cost_cny': cumulative_cost,
            'by_job': [{'job_id': row['job_id'], 'calls': row['provider_calls'],
                        'estimated_cost_cny': row['estimated_cost_cny']}
                       for row in rows],
        },
        'retries': {'backoff_policy': plan.policy.as_dict(),
                    'scheduled': list(backoffs)},
        'failures': failures,
        'pending': pending,
        'executed': list(tick.get('executed', [])),
        'succeeded_this_tick': list(tick.get('succeeded', [])),
        'failed_this_tick': list(tick.get('failed', [])),
        'recovered': list(tick.get('recovered', [])),
        'jobs': rows,
        'warnings': list(warnings),
        'note': ('调度指标只描述本次状态文件里的执行结果，不代表研究质量、'
                 '事实正确率或业务效果；失败与待重试任务原样保留。'),
    }


def render_health(metrics: Mapping[str, Any]) -> str:
    """生成人读的 ``health.md``。"""
    status = str(metrics.get('status') or 'unknown')
    headline = {'ok': '正常', 'degraded': '待重试 / 部分完成',
                'failed': '存在失败', 'stopped': '调度已停止'}.get(status, status)
    totals = metrics.get('totals') or {}
    providers = metrics.get('providers') or {}
    durations = metrics.get('durations') or {}
    lines = [
        '# V4 运行调度健康报告',
        '',
        f'- 结论：**{headline}**（status={status}，exit_code={metrics.get("exit_code")}）',
        f'- 生成时间：{metrics.get("generated_at")}',
        (f'- 运行：{metrics.get("run_id")} · 第 {metrics.get("tick")} 轮 · '
         f'运行器 {metrics.get("runner", {}).get("kind")}'),
        (f'- 调度器：'
         f'{"开启" if (metrics.get("state") or {}).get("scheduler_enabled") else "已停止"}'),
        (f'- 计划：{metrics.get("plan", {}).get("name")} '
         f'({metrics.get("plan", {}).get("digest")})'),
        '',
        '## 汇总',
        '',
        '| 指标 | 值 |',
        '| --- | --- |',
        f'| 任务总数 | {totals.get("jobs", 0)} |',
        (f'| 成功 / 失败 / 阻塞 / 跳过 | {totals.get("succeeded", 0)} / '
         f'{totals.get("failed", 0)} / {totals.get("blocked", 0)} / '
         f'{totals.get("skipped", 0)} |'),
        (f'| 待重试 / 中断 / 运行中 | {totals.get("pending", 0)} / '
         f'{totals.get("interrupted", 0)} / {totals.get("running", 0)} |'),
        f'| 本轮执行 | {len(metrics.get("executed") or [])} 个 |',
        (f'| 累计尝试 / 重试 | {(metrics.get("attempts") or {}).get("total", 0)} / '
         f'{(metrics.get("attempts") or {}).get("retries_total", 0)} |'),
        (f'| 本轮 / 累计 provider 调用 | {providers.get("tick_calls", 0)} / '
         f'{providers.get("cumulative_calls", 0)} |'),
        (f'| 本轮 / 累计估算成本（元） | {providers.get("tick_estimated_cost_cny", 0)} / '
         f'{providers.get("cumulative_estimated_cost_cny", 0)} |'),
        (f'| 本轮 / 累计尝试耗时（秒） | {durations.get("tick_attempt_seconds", 0)} / '
         f'{durations.get("attempt_seconds_total", 0)} |'),
        '',
        '## 任务',
        '',
        '| 任务 | 状态 | 尝试 | 耗时(s) | provider | 成本(元) | 下次运行 | 最后错误 |',
        '| --- | --- | --- | --- | --- | --- | --- | --- |',
    ]
    for row in metrics.get('jobs') or []:
        error = (row.get('last_error') or '-').replace('|', '/')
        if len(error) > 60:
            error = error[:57] + '...'
        lines.append(
            f"| {row['job_id']} | {row['status']} | {row['attempts']}/{row['max_attempts']} "
            f"| {row['elapsed_seconds']} | {row['provider_calls']} "
            f"| {row['estimated_cost_cny']} | {row.get('next_run_at') or '-'} | {error} |")
    lines += ['', '## 告警', '']
    warnings = list(metrics.get('warnings') or [])
    lines += [f'- {item}' for item in warnings] if warnings else ['- 无']
    lines += ['', '## 下一步', '']
    if status == 'stopped':
        lines += [('- 调度器已停止：确认回滚/恢复默认 V3 后，用 '
                   '`python -X utf8 scripts/v4_runtime.py start --state <state.json>` 恢复。')]
    elif (metrics.get('pending') or []):
        lines += [('- 还有待重试任务：到点后运行 '
                   '`python -X utf8 scripts/v4_runtime.py resume --plan <plan> '
                   '--state <state.json>`。')]
    elif status == 'failed':
        lines += [('- 存在不可重试失败：按 `last_error_kind` 人工处理后，用 resume 继续；'
                   '已成功任务不会重复执行。')]
    else:
        lines += ['- 本轮无待办；下一轮由外部计划任务（cron/Windows 计划任务）触发。']
    lines += ['', '## 边界', '',
              '- 只描述本状态文件的调度结果，不代表研究质量、事实正确率或业务效果；',
              '- 没有常驻进程、没有告警推送、没有跨进程锁；同一状态文件不要并发运行；',
              '- health 不替代人工评审，也不会自动发布任何交付。', '']
    return '\n'.join(lines)


# --------------------------------------------------------------------------- 运行器
class FakeRunner:
    """离线假运行器：按 ``fake-script`` 的 outcomes 依次返回成功/失败。

    仅供演练与测试；产物标记 ``fake=true``，不得当作研究证据。
    """

    kind = 'fake'

    def __init__(self, script: Mapping[str, Any] | None = None):
        self.script = normalize_fake_script(script or {})
        self.calls: list[tuple[str, int]] = []

    def __call__(self, job: Job, context: JobContext) -> JobResult:
        self.calls.append((job.id, context.attempt))
        spec = self.script.get(job.id, {})
        outcomes = list(spec.get('outcomes') or ['ok'])
        index = min(max(context.attempt, 1), len(outcomes)) - 1
        outcome = outcomes[index]
        calls = int(spec.get('provider_calls', 2))
        cost = float(spec.get('estimated_cost_cny', 0.01))
        elapsed = float(spec.get('elapsed_seconds', 0.05))
        manifest_path = context.out_root / job.id / 'e2e.json'
        payload = {
            'schema': SCHEMA_FAKE_ARTIFACT,
            'at': iso(context.now),
            'event_id': job.id,
            'status': 'ok' if outcome == 'ok' else 'failed',
            'fake': True,
            'run_id': context.run_id,
            'attempt': context.attempt,
            'input': {'title': job.title, 'event_type': job.event_type,
                      'urls': list(job.urls), 'planner': job.planner},
            'provider': {'calls': calls, 'estimated_cost_cny': cost},
            'note': '离线假运行器产物；不是真实研究，不得作为交付证据。',
        }
        atomic_write_json(manifest_path, payload)
        if outcome == 'ok':
            return JobResult.success(elapsed_seconds=elapsed,
                                     provider_calls=calls,
                                     estimated_cost_cny=cost,
                                     output_dir=str(manifest_path.parent),
                                     artifacts={'manifest': str(manifest_path)})
        if outcome == 'raise':
            raise RuntimeError(f'假运行器注入异常：{job.id}')
        return JobResult.failure(
            outcome if outcome in FAILURE_KINDS else 'unknown',
            f'假运行器注入失败：{outcome}', elapsed_seconds=elapsed,
            provider_calls=calls, estimated_cost_cny=cost,
            output_dir=str(manifest_path.parent),
            artifacts={'manifest': str(manifest_path)})


class SubprocessRunner:
    """生产运行器：调用 ``scripts/v4_e2e_run.py``，从 ``e2e.json`` 读取 provider 指标。"""

    kind = 'subprocess'

    def __init__(self, *, python: str | None = None, root: Path | None = None,
                 grace_seconds: float = 30.0):
        self.python = python or sys.executable
        self.root = Path(root) if root is not None else ROOT
        self.grace_seconds = grace_seconds

    def build_command(self, job: Job, context: JobContext) -> list[str]:
        out_root = context.out_root
        command = [
            self.python, '-X', 'utf8', str(self.root / 'scripts' / 'v4_e2e_run.py'),
            '--title', job.title,
            '--event-type', job.event_type,
            '--event-id', job.id,
            '--out', str(out_root),
            '--delivery-dir', str(context.delivery_dir),
            '--planner', job.planner,
            '--timeout', str(job.timeout_seconds),
        ]
        if job.urls:
            command.extend(['--urls', ','.join(job.urls)])
        return command

    def __call__(self, job: Job, context: JobContext) -> JobResult:
        started = time.monotonic()
        command = self.build_command(job, context)
        try:
            proc = subprocess.run(
                command, cwd=str(self.root), capture_output=True, text=True,
                encoding='utf-8', errors='replace', check=False,
                timeout=job.timeout_seconds + self.grace_seconds)
        except subprocess.TimeoutExpired:
            elapsed = time.monotonic() - started
            return JobResult.failure('timeout', '端到端运行超过外层时限',
                                     elapsed_seconds=round(elapsed, 3))
        except OSError as error:
            elapsed = time.monotonic() - started
            return JobResult.failure('config', f'无法启动端到端运行：{error}',
                                     elapsed_seconds=round(elapsed, 3))
        elapsed = time.monotonic() - started
        manifest_path = context.out_root / job.id / 'e2e.json'
        manifest: dict[str, Any] = {}
        try:
            if manifest_path.is_file():
                payload = json.loads(manifest_path.read_text(encoding='utf-8-sig'))
                manifest = payload if isinstance(payload, dict) else {}
        except (OSError, ValueError):
            manifest = {}
        provider = manifest.get('provider') if isinstance(manifest.get('provider'), dict) else {}
        calls = provider.get('calls') if _is_int(provider.get('calls')) else 0
        cost = provider.get('estimated_cost_cny')
        cost_value = float(cost) if _finite(cost) and float(cost) >= 0 else 0.0
        output_dir = str(manifest_path.parent) if manifest_path.parent.is_dir() else ''
        if proc.returncode == 0 and manifest.get('status') == 'ok':
            return JobResult.success(
                elapsed_seconds=round(elapsed, 3), provider_calls=int(calls),
                estimated_cost_cny=cost_value, output_dir=output_dir,
                artifacts={'manifest': str(manifest_path)} if manifest else {},
                note='真实端到端运行（未发布）')
        research = manifest.get('research') if isinstance(manifest.get('research'), dict) else {}
        text = ' '.join(str(part or '') for part in (
            proc.stderr[-2000:], proc.stdout[-1000:], research.get('error'),
            research.get('stderr')))
        timed_out = str(research.get('error') or '').lower() == 'timeout'
        kind = classify_failure(text, exit_code=proc.returncode,
                                timed_out=timed_out)
        if kind == 'ok':
            kind = 'unknown'
        return JobResult.failure(
            kind, f'端到端退出码 {proc.returncode}：{(text.strip() or "无错误输出")[:500]}',
            elapsed_seconds=round(elapsed, 3), provider_calls=int(calls),
            estimated_cost_cny=cost_value, output_dir=output_dir,
            artifacts={'manifest': str(manifest_path)} if manifest else {})


def normalize_fake_script(payload: Any) -> dict[str, dict[str, Any]]:
    """校验假运行器脚本：``{job_id: {outcomes: [...], provider_calls, ...}}``。"""
    if payload is None:
        return {}
    if not isinstance(payload, Mapping):
        raise FakeScriptError('fake-script 必须是 JSON 对象')
    body: Any = payload.get('jobs', payload)
    if not isinstance(body, Mapping):
        raise FakeScriptError('fake-script.jobs 必须是 JSON 对象')
    allowed_outcomes = FAILURE_KINDS | {'ok', 'raise'}
    normalized: dict[str, dict[str, Any]] = {}
    for job_id, spec in body.items():
        if not isinstance(job_id, str) or not job_id:
            raise FakeScriptError('fake-script 的任务 id 必须是非空字符串')
        if spec is None:
            spec = {}
        if not isinstance(spec, Mapping):
            raise FakeScriptError(f'fake-script[{job_id}] 必须是 JSON 对象')
        outcomes = spec.get('outcomes') or ['ok']
        if not isinstance(outcomes, (list, tuple)) or not outcomes:
            raise FakeScriptError(f'fake-script[{job_id}].outcomes 必须是非空数组')
        for outcome in outcomes:
            if not isinstance(outcome, str) or outcome not in allowed_outcomes:
                raise FakeScriptError(
                    f'fake-script[{job_id}] 含未知结果：{outcome!r}')
        normalized[job_id] = {
            'outcomes': list(outcomes),
            'provider_calls': (int(spec['provider_calls'])
                               if _is_int(spec.get('provider_calls')) else 2),
            'estimated_cost_cny': (float(spec['estimated_cost_cny'])
                                   if _finite(spec.get('estimated_cost_cny')) else 0.01),
            'elapsed_seconds': (float(spec['elapsed_seconds'])
                                if _finite(spec.get('elapsed_seconds')) else 0.05),
        }
    return normalized


def load_fake_script(path: str | Path | None) -> dict[str, dict[str, Any]]:
    if path is None:
        return {}
    script_path = Path(path)
    try:
        payload = json.loads(script_path.read_text(encoding='utf-8-sig'))
    except OSError as error:
        raise FakeScriptError(f'fake-script 不可读：{script_path}（{error}）') from error
    except ValueError as error:
        raise FakeScriptError(f'fake-script 不是合法 JSON：{script_path}（{error}）') from error
    return normalize_fake_script(payload)


# --------------------------------------------------------------------------- 执行一轮
def _invoke(runner: Runner, job: Job, context: JobContext) -> tuple[JobResult, float]:
    started = time.monotonic()
    try:
        raw = runner(job, context)
    except Exception as error:  # noqa: BLE001 - 运行器失败要分类，不能杀整轮
        elapsed = time.monotonic() - started
        return _result_from_exception(error, elapsed), elapsed
    elapsed = time.monotonic() - started
    return _coerce_result(raw, elapsed), elapsed


def run_tick(plan: Plan, state_path: str | Path, runner: Runner, *,
             clock: Callable[[], datetime] = now_tz,
             now: datetime | str | None = None,
             mode: str = 'run',
             max_concurrency: int | None = None,
             out_root: str | Path | None = None,
             delivery_dir: str | Path | None = None,
             out_dir: str | Path | None = None,
             metrics_path: str | Path | None = None,
             health_path: str | Path | None = None,
             force_reset_state: bool = False,
             allow_plan_change: bool = False,
             runner_kind: str | None = None) -> dict[str, Any]:
    """执行一个调度轮次（每个任务最多一次），返回可 JSON 序列化的报告。

    ``mode='resume'`` 要求状态文件已存在；两种模式都会先做崩溃恢复。
    ``now`` 用于离线演练/测试注入固定时钟；生产不传，使用 ``clock``。
    """
    if mode not in ('run', 'resume'):
        raise ValueError("mode 只能是 'run' 或 'resume'")
    tick_now = as_tz(now) if now is not None else as_tz(clock())
    if tick_now is None:
        raise ValueError('无法得到有效的当前时间')
    state_path = Path(state_path)
    out_dir_path = Path(out_dir) if out_dir is not None else state_path.parent
    metrics_file = (Path(metrics_path) if metrics_path is not None
                    else out_dir_path / 'metrics.json')
    health_file = (Path(health_path) if health_path is not None
                   else out_dir_path / 'health.md')
    effective_root = (Path(out_root).resolve() if out_root is not None
                      else plan.out_root)
    effective_delivery = (Path(delivery_dir).resolve() if delivery_dir is not None
                          else plan.delivery_dir)
    limit = (plan.policy.max_concurrency if max_concurrency is None
             else _bounded_int(max_concurrency, 'max_concurrency', low=1,
                               high=MAX_CONCURRENCY_CAP))

    warnings: list[str] = []
    archived: str | None = None
    if force_reset_state and state_path.exists():
        archived = str(_archive_file(state_path, 'reset', tick_now))
        warnings.append(f'已归档旧状态文件（--reset-state）：{archived}')

    state = load_state(state_path)
    if state is None:
        if mode == 'resume':
            raise StateError(f'没有可恢复的状态文件：{state_path}（先运行 run）')
        state = new_state(plan, now=tick_now, plan_path=plan.path)
        warnings.append('新建状态文件，全部任务从 pending 开始')
    else:
        plan_changed = state['plan'].get('digest') != plan.digest
        if plan_changed and not allow_plan_change:
            raise StateError(
                '计划内容与状态文件不一致（digest 变化）；确认后加 --allow-plan-change '
                '继续，或用 --reset-state 重新开始')
        if plan_changed:
            warnings.append('计划 digest 已变化，状态按允许变更继续（已成功任务不重跑）')
        state['plan'].update({'path': plan.path, 'name': plan.name,
                              'digest': plan.digest, 'jobs': len(plan.jobs)})

    for job in plan.jobs:
        if job.id not in state['jobs']:
            state['jobs'][job.id] = _job_state(job, job_id=job.id)
            warnings.append(f'计划新增任务 {job.id}，按 pending 排入')
        else:
            state['jobs'][job.id]['max_attempts'] = job.max_attempts
    plan_ids = {job.id for job in plan.jobs}
    orphans = sorted(set(state['jobs']) - plan_ids)
    if orphans:
        warnings.append(f'状态文件中存在计划外任务（保留不动）：{", ".join(orphans)}')

    recovered = _recover_crashed_run(state, now=tick_now)
    if recovered:
        warnings.append(f'检测到上次运行中断，已回收任务：{", ".join(recovered)}')

    if not state['scheduler'].get('enabled', True):
        reason = state['scheduler'].get('stopped_reason') or '未记录原因'
        warnings.append(f'调度器已停止（{reason}），本轮未执行任何任务')
        state['run'].update({'status': 'stopped', 'pid': None,
                             'finished_at': iso(tick_now)})
        report = _finish_tick(
            plan, state, state_path=state_path, tick_now=tick_now,
            command=mode, runner_kind=runner_kind or getattr(runner, 'kind', 'custom'),
            exit_code=EXIT_STOPPED, status='stopped', warnings=warnings,
            tick={'executed': [], 'succeeded': [], 'failed': [], 'recovered': recovered,
                  'wall_seconds': 0.0, 'attempt_seconds': 0.0, 'results': []},
            backoffs=[], metrics_file=metrics_file, health_file=health_file,
            archived=archived)
        return report

    requeued = _requeue_rows(state, plan, now=tick_now)
    if requeued:
        warnings.append(f'重新排入任务：{", ".join(requeued)}')

    state['run']['status'] = 'running'
    state['run']['ticks'] = int(state['run'].get('ticks') or 0) + 1
    state['run']['pid'] = os.getpid()
    state['run']['started_at'] = state['run'].get('started_at') or iso(tick_now)
    state['run']['finished_at'] = None
    run_id = str(state['run'].get('run_id') or _new_run_id(tick_now))
    state['run']['run_id'] = run_id
    save_state(state_path, state, now=tick_now)

    tick_started = time.monotonic()
    executed: list[str] = []
    succeeded: list[str] = []
    failed: list[str] = []
    results: list[dict[str, Any]] = []
    backoffs: list[dict[str, Any]] = []
    inflight: dict[Future[Any], tuple[Job, int, float]] = {}

    def record(job: Job, attempt: int, outcome: JobResult) -> None:
        entry = state['jobs'][job.id]
        _record_result(entry, outcome)
        results.append({'job_id': job.id, 'ok': outcome.ok, 'kind': outcome.kind,
                        'provider_calls': outcome.provider_calls,
                        'estimated_cost_cny': outcome.estimated_cost_cny,
                        'elapsed_seconds': outcome.elapsed_seconds})
        if outcome.ok and outcome.skipped:
            _mark_skipped_result(entry, now=tick_now, run_id=run_id)
        elif outcome.ok:
            _mark_success(entry, now=tick_now, run_id=run_id)
            succeeded.append(job.id)
        else:
            retrying, delay = _mark_failure(entry, outcome, now=tick_now,
                                            policy=plan.policy, job=job,
                                            run_id=run_id)
            failed.append(job.id)
            if retrying and delay is not None:
                backoffs.append({'job_id': job.id, 'attempt': attempt,
                                 'delay_seconds': delay,
                                 'next_run_at': entry['next_run_at'],
                                 'kind': entry['last_error_kind']})
                warnings.append(
                    f'任务 {job.id} 第 {attempt} 次失败（{entry["last_error_kind"]}），'
                    f'{delay:g}s 后重试（{entry["next_run_at"]}）')
            elif is_retryable(entry['last_error_kind']) and attempt >= job.max_attempts:
                warnings.append(
                    f'任务 {job.id} 达到最大尝试次数 {job.max_attempts}，判定失败')
            else:
                warnings.append(
                    f'任务 {job.id} 失败且不重试（{entry["last_error_kind"]}）：'
                    f'{entry["last_error"][:160]}')

    with ThreadPoolExecutor(max_workers=limit) as pool:
        while True:
            ready: list[Job] = []
            for job in plan.jobs:
                entry = state['jobs'][job.id]
                if entry.get('status') != 'pending':
                    continue
                if not job.enabled:
                    _mark_disabled(state, job, now=tick_now)
                    warnings.append(f'任务 {job.id} 已禁用，标记 skipped')
                    continue
                if int(entry.get('attempts') or 0) >= job.max_attempts:
                    entry['status'] = 'failed'
                    entry['next_run_at'] = None
                    entry['last_error'] = entry.get('last_error') or '已达最大尝试次数'
                    entry['last_error_kind'] = entry.get('last_error_kind') or 'unknown'
                    _history(entry, {'event': 'failed', 'at': iso(tick_now),
                                     'reason': 'attempts_exhausted'})
                    warnings.append(f'任务 {job.id} 尝试次数已达上限，判定失败')
                    continue
                dependency, dep = _dependency_state(state, job)
                if dependency == 'blocked':
                    _mark_blocked(state, job, dep or '?', now=tick_now)
                    warnings.append(
                        f'任务 {job.id} 因依赖 {dep} 未成功而阻塞')
                    continue
                if dependency == 'waiting':
                    continue
                if not _is_due(entry, tick_now):
                    continue
                ready.append(job)

            slots = limit - len(inflight)
            if inflight and (slots <= 0 or not ready):
                done, _ = wait(list(inflight), return_when=FIRST_COMPLETED)
                for future in done:
                    job, attempt, _ = inflight.pop(future)
                    try:
                        outcome, _used = future.result()
                    except Exception as error:  # noqa: BLE001 - 兜底，不让线程异常吞掉整轮
                        outcome = _result_from_exception(error, 0.0)
                    record(job, attempt, outcome)
                    save_state(state_path, state, now=tick_now)
                continue
            if ready:
                for job in ready[:slots]:
                    entry = state['jobs'][job.id]
                    attempt = int(entry.get('attempts') or 0) + 1
                    _mark_running(entry, attempt=attempt, now=tick_now, run_id=run_id)
                    executed.append(job.id)
                    context = JobContext(
                        job=job, attempt=attempt, now=tick_now, run_id=run_id,
                        out_root=job.out or effective_root,
                        delivery_dir=job.delivery_dir or effective_delivery,
                        state_dir=state_path.parent)
                    inflight[pool.submit(_invoke, runner, job, context)] = (
                        job, attempt, time.monotonic())
                save_state(state_path, state, now=tick_now)
                continue
            break

    wall_seconds = round(time.monotonic() - tick_started, 3)
    status, exit_code = _exit_and_status(state, plan)
    state['run']['status'] = {'ok': 'completed', 'degraded': 'waiting',
                              'failed': 'failed'}[status]
    state['run']['pid'] = None
    state['run']['finished_at'] = iso(tick_now)
    attempt_seconds = round(sum(float(item.get('elapsed_seconds') or 0.0)
                                for item in results), 3)
    report = _finish_tick(
        plan, state, state_path=state_path, tick_now=tick_now, command=mode,
        runner_kind=runner_kind or getattr(runner, 'kind', 'custom'),
        exit_code=exit_code, status=status, warnings=warnings,
        tick={'executed': executed, 'succeeded': succeeded, 'failed': failed,
              'recovered': recovered, 'wall_seconds': wall_seconds,
              'attempt_seconds': attempt_seconds, 'results': results},
        backoffs=backoffs, metrics_file=metrics_file, health_file=health_file,
        archived=archived)
    return report


def _finish_tick(plan: Plan, state: dict[str, Any], *, state_path: Path,
                 tick_now: datetime, command: str, runner_kind: str,
                 exit_code: int, status: str, warnings: Sequence[str],
                 tick: Mapping[str, Any], backoffs: Sequence[Mapping[str, Any]],
                 metrics_file: Path, health_file: Path,
                 archived: str | None) -> dict[str, Any]:
    save_state(state_path, state, now=tick_now)
    metrics = build_metrics(
        state, plan, now=tick_now, status=status, exit_code=exit_code,
        command=command, runner_kind=runner_kind, tick=tick, warnings=warnings,
        plan_path=plan.path, state_path=str(state_path), backoffs=backoffs)
    atomic_write_json(metrics_file, metrics)
    atomic_write_text(health_file, render_health(metrics))
    report = {
        'schema': SCHEMA_TICK,
        'command': command,
        'status': status,
        'exit_code': exit_code,
        'run_id': state['run'].get('run_id'),
        'tick': int(state['run'].get('ticks') or 0),
        'plan_digest': plan.digest,
        'state_path': str(state_path),
        'metrics_path': str(metrics_file),
        'health_path': str(health_file),
        'executed': list(tick.get('executed', [])),
        'succeeded': list(tick.get('succeeded', [])),
        'failed': list(tick.get('failed', [])),
        'recovered': list(tick.get('recovered', [])),
        'backoffs': list(backoffs),
        'warnings': list(warnings),
        'archived_state': archived,
        'metrics': metrics,
        'note': ('一轮调度结果；失败、待重试与中断原样保留，不伪造成功。'),
    }
    return report


# --------------------------------------------------------------------------- 运维动作
def stop_scheduler(state_path: str | Path, *, now: datetime | str | None = None,
                   reason: str = '', clock: Callable[[], datetime] = now_tz) -> dict[str, Any]:
    """停止开关：置 disabled、把在途任务标 interrupted、结束当前运行。"""
    tick_now = as_tz(now) if now is not None else as_tz(clock())
    if tick_now is None:
        raise ValueError('无法得到有效的当前时间')
    state = load_state(state_path)
    if state is None:
        raise StateError(f'状态文件不存在：{state_path}')
    interrupted: list[str] = []
    for job_id, entry in state['jobs'].items():
        if entry.get('status') != 'running':
            continue
        entry['status'] = 'interrupted'
        entry['last_error'] = f'调度停止：{reason or "人工停止"}'
        entry['last_error_kind'] = 'interrupted'
        entry['finished_at'] = iso(tick_now)
        _history(entry, {'event': 'interrupted', 'attempt': entry.get('attempts'),
                         'at': iso(tick_now), 'reason': reason or 'manual_stop'})
        interrupted.append(job_id)
    state['scheduler'].update({'enabled': False, 'stopped_at': iso(tick_now),
                               'stopped_reason': reason or '人工停止'})
    state['run'].update({'status': 'stopped', 'pid': None,
                         'finished_at': iso(tick_now)})
    save_state(Path(state_path), state, now=tick_now)
    return {'schema': SCHEMA_STOP, 'action': 'stop', 'state': str(state_path),
            'status': 'stopped', 'stopped_at': iso(tick_now),
            'reason': reason or '人工停止', 'interrupted': interrupted,
            'note': '调度器已关闭；run/resume 将拒绝执行任何任务，直到 start。'}


def start_scheduler(state_path: str | Path, *, now: datetime | str | None = None,
                    clock: Callable[[], datetime] = now_tz) -> dict[str, Any]:
    """恢复调度：重新排队 interrupted 任务（尝试次数用尽则判失败）。"""
    tick_now = as_tz(now) if now is not None else as_tz(clock())
    if tick_now is None:
        raise ValueError('无法得到有效的当前时间')
    state = load_state(state_path)
    if state is None:
        raise StateError(f'状态文件不存在：{state_path}')
    requeued: list[str] = []
    failed: list[str] = []
    for job_id, entry in state['jobs'].items():
        if entry.get('status') != 'interrupted':
            continue
        max_attempts = entry.get('max_attempts')
        limit = (max_attempts if _is_int(max_attempts) and max_attempts > 0
                 else MAX_ATTEMPTS_CAP)
        if int(entry.get('attempts') or 0) >= limit:
            entry['status'] = 'failed'
            failed.append(job_id)
        else:
            entry['status'] = 'pending'
            entry['next_run_at'] = None
            entry['finished_at'] = None
            _history(entry, {'event': 'requeued', 'at': iso(tick_now),
                             'reason': 'scheduler_started'})
            requeued.append(job_id)
    state['scheduler'].update({'enabled': True, 'stopped_at': None,
                               'stopped_reason': '',
                               'started_at': iso(tick_now)})
    state['run'].update({'status': 'idle', 'pid': None})
    save_state(Path(state_path), state, now=tick_now)
    return {'schema': SCHEMA_STOP, 'action': 'start', 'state': str(state_path),
            'status': 'enabled', 'started_at': iso(tick_now),
            'requeued': requeued, 'failed': failed,
            'note': '调度器已恢复；下一轮 run/resume 继续未完成任务。'}


def status_report(state: Mapping[str, Any]) -> str:
    """人读的状态快照（不需要计划文件）。"""
    scheduler = state.get('scheduler') or {}
    run = state.get('run') or {}
    plan = state.get('plan') or {}
    scheduler_text = ('开启' if scheduler.get('enabled', True)
                      else f'已停止（{scheduler.get("stopped_reason") or "未记录原因"}）')
    lines = ['# V4 调度状态', '',
             f'- 计划：{plan.get("name") or "-"}（{plan.get("digest")}）',
             f'- 调度器：{scheduler_text}',
             (f'- 运行：{run.get("status")} · 第 {run.get("ticks", 0)} 轮 · '
              f'崩溃恢复 {run.get("recoveries", 0)} 次'),
             '',
             '| 任务 | 状态 | 尝试 | 下次运行 | 最后错误 |',
             '| --- | --- | --- | --- | --- |']
    for job_id, entry in sorted(state.get('jobs', {}).items()):
        error = (entry.get('last_error') or '-').replace('|', '/')
        lines.append(f'| {job_id} | {entry.get("status")} | {entry.get("attempts", 0)} '
                     f'| {entry.get("next_run_at") or "-"} | {error[:80]} |')
    lines += ['', '> 状态文件是调度记忆；删除它等于忘记哪些任务已经成功。']
    return '\n'.join(lines)


# --------------------------------------------------------------------------- CLI
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='v4_runtime.py', description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True, metavar='命令')

    def add_run_args(target: argparse.ArgumentParser) -> None:
        target.add_argument('--plan', required=True, help='调度计划 JSON')
        target.add_argument('--state', required=True, help='状态文件 JSON')
        target.add_argument('--runner', choices=('subprocess', 'fake'),
                            default='subprocess',
                            help='运行器：subprocess=真实 e2e（默认）；fake=离线假运行器')
        target.add_argument('--fake-script', default=None,
                            help='假运行器的结果脚本 JSON（仅 --runner fake）')
        target.add_argument('--max-concurrency', type=int, default=None,
                            help='覆盖计划里的有限并发上限')
        target.add_argument('--out-root', default=None,
                            help='覆盖任务输出根目录（默认取计划 out_root）')
        target.add_argument('--delivery-dir', default=None,
                            help='覆盖交付目录（默认取计划 delivery_dir）')
        target.add_argument('--out-dir', default=None,
                            help='metrics.json / health.md 输出目录（默认状态文件目录）')
        target.add_argument('--now', default=None,
                            help='注入当前时间（ISO 8601，仅供离线演练/测试）')
        target.add_argument('--reset-state', action='store_true',
                            help='归档旧状态文件后重新开始（用于坏状态）')
        target.add_argument('--allow-plan-change', action='store_true',
                            help='计划 digest 变化时仍继续（已成功任务不重跑）')
        target.add_argument('--json', action='store_true', help='输出机器可读 JSON')

    run_parser = sub.add_parser('run', help='执行一个调度轮次（状态缺失时新建）')
    add_run_args(run_parser)
    resume_parser = sub.add_parser('resume', help='从既有状态继续（崩溃恢复/待重试）')
    add_run_args(resume_parser)

    status_parser = sub.add_parser('status', help='查看状态快照')
    status_parser.add_argument('--state', required=True)
    status_parser.add_argument('--json', action='store_true')

    stop_parser = sub.add_parser('stop', help='停止调度（回滚/演练用）')
    stop_parser.add_argument('--state', required=True)
    stop_parser.add_argument('--reason', default='', help='停止原因（写入状态）')
    stop_parser.add_argument('--now', default=None)
    stop_parser.add_argument('--json', action='store_true')

    start_parser = sub.add_parser('start', help='恢复调度（重新排队中断任务）')
    start_parser.add_argument('--state', required=True)
    start_parser.add_argument('--now', default=None)
    start_parser.add_argument('--json', action='store_true')
    return parser


def _make_runner(args: argparse.Namespace) -> Runner:
    if args.runner == 'fake':
        return FakeRunner(load_fake_script(args.fake_script))
    if args.fake_script:
        raise FakeScriptError('--fake-script 只能与 --runner fake 一起使用')
    return SubprocessRunner()


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command in ('run', 'resume'):
            plan = load_plan(args.plan)
            runner = _make_runner(args)
            report = run_tick(
                plan, args.state, runner, mode=args.command, now=args.now,
                max_concurrency=args.max_concurrency, out_root=args.out_root,
                delivery_dir=args.delivery_dir, out_dir=args.out_dir,
                force_reset_state=args.reset_state,
                allow_plan_change=args.allow_plan_change,
                runner_kind=getattr(runner, 'kind', 'custom'))
            if args.json:
                print(json.dumps(report, ensure_ascii=False, indent=2))
            else:
                metrics = report['metrics']
                totals = metrics['totals']
                print(f"[{args.command}] 状态 {report['status']} · "
                      f"退出码 {report['exit_code']} · 第 {report['tick']} 轮 · "
                      f"执行 {len(report['executed'])} 个")
                print(f"[{args.command}] 成功 {totals['succeeded']} · "
                      f"失败 {totals['failed']} · 阻塞 {totals['blocked']} · "
                      f"跳过 {totals['skipped']} · 待重试 {totals['pending']}")
                print(f"[{args.command}] provider {metrics['providers']['cumulative_calls']} 次 · "
                      f"估算 ${metrics['providers']['cumulative_estimated_cost_cny']} 元")
                for warning in report['warnings']:
                    print(f"[warn] {warning}")
                print(f"[{args.command}] metrics: {report['metrics_path']}")
                print(f"[{args.command}] health: {report['health_path']}")
            return int(report['exit_code'])
        if args.command == 'status':
            state = load_state(args.state)
            if state is None:
                raise StateError(f'状态文件不存在：{args.state}')
            if args.json:
                print(json.dumps(state, ensure_ascii=False, indent=2))
            else:
                print(status_report(state))
            return EXIT_OK
        if args.command == 'stop':
            result = stop_scheduler(args.state, now=args.now, reason=args.reason)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return EXIT_OK
        if args.command == 'start':
            result = start_scheduler(args.state, now=args.now)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return EXIT_OK
        parser.error(f'未知命令：{args.command}')
        return EXIT_CONFIG
    except (PlanError, StateError, FakeScriptError, ValueError) as error:
        print(f'[error] {error}', file=sys.stderr)
        return EXIT_CONFIG
    except KeyboardInterrupt:
        print('[interrupt] 已停止；状态文件保留了 running 任务，下次 resume 会先回收。',
              file=sys.stderr)
        return 130


if __name__ == '__main__':
    raise SystemExit(main())
