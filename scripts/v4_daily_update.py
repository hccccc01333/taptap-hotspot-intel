"""V4.29 每日内容更新：线索 → 端到端研究 → 公开导出。

个人项目的每日链路，不做常驻服务：一条命令串起已有脚本，由 Windows 计划任务
每天唤起一次，跑完即退出；崩了下一轮重来，不需要守护进程。

流程（串行，不并发）::

    config/v4_daily.json
        └─ 每条线索 → scripts/v4_e2e_run.py（子进程，带超时）
        └─ 线索跑完后 → scripts/export_v4_deliveries_public.py
                      → scripts/export_v4_showcase.py
        └─ 运行清单 → docs_local/evaluations/v4.29-daily-<date>/run.json

纪律（与仓库既有脚本一致）：

- 单条线索失败不中断其他线索；失败原样记录，不伪造交付、不猜结果；
- 不自动发布：交付仍是 ``draft`` / ``needs_review``，导出只是生成公开静态文件；
- ``--dry-run`` 只打印计划，不执行子进程、不写文件；
- 没有跨进程锁：同一时间只应有一个实例（计划任务用 IgnoreNew 串行触发）；
- 成本上限是**估算值**（沿用 e2e 清单的搜索/抓取/OCR 价目），达到 ``budget_cny``
  后不再启动新线索；估算缺失时不会触发。

用法::

    python -X utf8 scripts/v4_daily_update.py --dry-run
    python -X utf8 scripts/v4_daily_update.py
    python -X utf8 scripts/v4_daily_update.py --limit 1 --date 20261204
    python -X utf8 scripts/v4_daily_update.py --config config/v4_daily.json --json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.delivery_review import is_safe_event_id  # noqa: E402
from context.file_io import atomic_write_json  # noqa: E402

TZ = timezone(timedelta(hours=8))
CONFIG_SCHEMA = 'v4-daily-config-v0.1'
RUN_SCHEMA = 'v4.29-daily-run-v0.1'

E2E_SCRIPT = Path('scripts/v4_e2e_run.py')
EXPORTS: tuple[tuple[str, Path], ...] = (
    ('public_deliveries', Path('scripts/export_v4_deliveries_public.py')),
    ('showcase', Path('scripts/export_v4_showcase.py')),
)

EVENT_TYPES = ('collab', 'patch', 'event', 'controversy', 'industry')
PLANNERS = ('template', 'auto', 'model')

DEFAULT_TIMEOUT_SECONDS = 600.0
DEFAULT_BUDGET_CNY = 0.5
EXPORT_TIMEOUT_SECONDS = 300.0
TIMEOUT_MARGIN_SECONDS = 60.0

DEFAULT_OUT_ROOT = ROOT / 'docs_local' / 'evaluations'
DEFAULT_E2E_ROOT = ROOT / 'data' / 'v4' / 'e2e'
DEFAULT_DELIVERY_DIR = ROOT / 'data' / 'v4' / 'deliveries'
DEFAULT_CONFIG_PATH = ROOT / 'config' / 'v4_daily.json'

CONFIG_KEYS = {'schema', 'planner', 'timeout_seconds', 'budget_cny', 'clues'}
CLUE_KEYS = {'title', 'urls', 'url', 'event_type', 'event_id', 'note'}


class ConfigError(ValueError):
    """配置文件缺失、不是合法 JSON 或字段不合法。"""


@dataclass(frozen=True)
class Clue:
    """一条已校验的线索。"""

    index: int
    title: str
    urls: tuple[str, ...]
    event_type: str
    event_id: str
    note: str = ''


@dataclass(frozen=True)
class Config:
    """已校验的每日配置。"""

    path: Path
    digest: str
    clues: tuple[Clue, ...]
    schema: str = CONFIG_SCHEMA
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    planner: str = 'template'
    budget_cny: float = DEFAULT_BUDGET_CNY


@dataclass(frozen=True)
class Options:
    """一次运行解析后的路径与参数（测试可全部指到临时目录）。"""

    date: str
    run_dir: Path
    out_dir: Path
    delivery_dir: Path
    python: str = sys.executable
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
    planner: str = 'template'
    limit: int | None = None
    script_root: Path = ROOT
    cwd: Path = ROOT


@dataclass(frozen=True)
class ClueStep:
    """一条待执行线索及其命令。"""

    clue: Clue
    command: tuple[str, ...]
    timeout_seconds: float


@dataclass(frozen=True)
class ExportStep:
    """一次导出及其命令。"""

    name: str
    command: tuple[str, ...]
    timeout_seconds: float


@dataclass(frozen=True)
class Plan:
    """dry-run 打印、正式执行共用的计划。"""

    config: Config
    options: Options
    clues: tuple[ClueStep, ...]
    exports: tuple[ExportStep, ...]
    skipped_by_limit: int = 0


@dataclass
class CommandResult:
    """子进程结果；测试用假运行器直接构造。"""

    command: list[str] = field(default_factory=list)
    returncode: int = 0
    stdout: str = ''
    stderr: str = ''
    elapsed_seconds: float = 0.0
    timed_out: bool = False


Runner = Callable[[Sequence[str], float], CommandResult]


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


def load_config(path: str | Path) -> Config:
    """读配置文件并校验；坏配置抛 ``ConfigError``（CLI 退出码 2）。"""
    path = Path(path)
    try:
        text = path.read_text(encoding='utf-8')
    except OSError as exc:
        raise ConfigError(f'读取配置失败：{path}（{type(exc).__name__}: {exc}）') from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise ConfigError(f'配置不是合法 JSON：{path}（{exc}）') from exc
    digest = 'sha256:' + hashlib.sha256(text.encode('utf-8')).hexdigest()
    return parse_config(payload, path=path, digest=digest)


def parse_config(payload: Any, *, path: str | Path = DEFAULT_CONFIG_PATH,
                 digest: str = '') -> Config:
    """校验配置对象；不接受未知字段（防拼写错误）。"""
    if not isinstance(payload, dict):
        raise ConfigError('配置根必须是 JSON 对象')
    unknown = set(payload) - CONFIG_KEYS
    if unknown:
        raise ConfigError(f'未知配置字段：{sorted(unknown)}')
    schema = payload.get('schema', CONFIG_SCHEMA)
    if schema != CONFIG_SCHEMA:
        raise ConfigError(f'schema 必须是 {CONFIG_SCHEMA}（收到 {schema!r}）')

    timeout = payload.get('timeout_seconds', DEFAULT_TIMEOUT_SECONDS)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ConfigError('timeout_seconds 必须是数字')
    if not 0 < float(timeout) <= 86400:
        raise ConfigError('timeout_seconds 必须在 (0, 86400] 之间')

    budget = payload.get('budget_cny', DEFAULT_BUDGET_CNY)
    if isinstance(budget, bool) or not isinstance(budget, (int, float)):
        raise ConfigError('budget_cny 必须是数字')
    if float(budget) < 0:
        raise ConfigError('budget_cny 不能为负数（0 表示不限制）')

    planner = payload.get('planner', 'template')
    if planner not in PLANNERS:
        raise ConfigError(f'planner 必须是 {PLANNERS} 之一（收到 {planner!r}）')

    raw_clues = payload.get('clues')
    if not isinstance(raw_clues, list) or not raw_clues:
        raise ConfigError('clues 必须是非空数组')

    clues: list[Clue] = []
    seen: set[str] = set()
    for index, item in enumerate(raw_clues, 1):
        clue = _parse_clue(item, index=index)
        if clue.event_id in seen:
            raise ConfigError(f'event_id 重复：{clue.event_id}（第 {index} 条线索）')
        seen.add(clue.event_id)
        clues.append(clue)
    return Config(path=Path(path), digest=digest, clues=tuple(clues),
                  schema=str(schema), timeout_seconds=float(timeout),
                  planner=str(planner), budget_cny=float(budget))


def _parse_clue(item: Any, *, index: int) -> Clue:
    if not isinstance(item, dict):
        raise ConfigError(f'第 {index} 条线索必须是 JSON 对象')
    unknown = set(item) - CLUE_KEYS
    if unknown:
        raise ConfigError(f'第 {index} 条线索有未知字段：{sorted(unknown)}')

    title = item.get('title')
    title = title.strip() if isinstance(title, str) else ''
    if not title:
        raise ConfigError(f'第 {index} 条线索缺少非空 title')

    raw_urls = item.get('urls', item.get('url'))
    urls = _normalize_urls(raw_urls, index=index)
    if not urls:
        raise ConfigError(f'第 {index} 条线索至少需要一个 https:// 来源 URL')
    for url in urls:
        _validate_url(url, index=index)

    event_type = item.get('event_type', 'event')
    if not isinstance(event_type, str) or event_type not in EVENT_TYPES:
        raise ConfigError(
            f'第 {index} 条线索 event_type 必须是 {EVENT_TYPES} 之一'
            f'（收到 {event_type!r}）')

    raw_id = item.get('event_id')
    if raw_id is None or raw_id == '':
        event_id = derive_event_id(title, urls)
    elif not is_safe_event_id(raw_id):
        raise ConfigError(f'第 {index} 条线索 event_id 非法：{raw_id!r}')
    else:
        event_id = str(raw_id)

    note = item.get('note', '')
    if note is not None and not isinstance(note, str):
        raise ConfigError(f'第 {index} 条线索 note 必须是字符串')
    return Clue(index=index, title=title, urls=urls, event_type=str(event_type),
                event_id=event_id, note=(note or '').strip())


def _normalize_urls(raw: Any, *, index: int) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        values: list[Any] = [raw]
    elif isinstance(raw, list):
        values = list(raw)
    else:
        raise ConfigError(f'第 {index} 条线索 urls 必须是字符串或字符串数组')
    urls: list[str] = []
    for value in values:
        if not isinstance(value, str):
            raise ConfigError(f'第 {index} 条线索 urls 里有非字符串：{value!r}')
        text = value.strip()
        if text:
            urls.append(text)
    return tuple(urls)


def _validate_url(url: str, *, index: int) -> None:
    if any(char.isspace() for char in url):
        raise ConfigError(f'第 {index} 条线索 URL 不能含空白：{url!r}')
    parsed = urlparse(url)
    if parsed.scheme.lower() != 'https' or not parsed.netloc:
        raise ConfigError(
            f'第 {index} 条线索 URL 必须是 https:// 开头的完整地址：{url!r}')


def derive_event_id(title: str, urls: Sequence[str]) -> str:
    """标题+来源的稳定短 id：同一线索重跑覆盖同一交付目录，不会越堆越多。"""
    seed = '\n'.join((title, *urls))
    return 'daily_' + hashlib.sha256(seed.encode('utf-8')).hexdigest()[:10]


# ---------------------------------------------------------------------------
# 计划
# ---------------------------------------------------------------------------


def prepare(config_path: str | Path, *, date: str | None = None,
            run_dir: str | Path | None = None,
            out_dir: str | Path | None = None,
            delivery_dir: str | Path | None = None,
            limit: int | None = None,
            timeout_seconds: float | None = None,
            planner: str | None = None,
            python: str | None = None,
            script_root: Path = ROOT) -> Plan:
    """读配置并生成计划；不创建目录、不执行任何命令。"""
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int)
                              or limit < 1):
        raise ValueError('limit 必须是正整数')
    config = load_config(config_path)

    date_text = _check_date(date or datetime.now(TZ).strftime('%Y%m%d'))
    timeout = config.timeout_seconds if timeout_seconds is None else float(timeout_seconds)
    if not 0 < timeout <= 86400:
        raise ValueError('timeout 必须在 (0, 86400] 秒之间')
    planner_name = config.planner if planner is None else planner
    if planner_name not in PLANNERS:
        raise ValueError(f'planner 必须是 {PLANNERS} 之一')

    options = Options(
        date=date_text,
        run_dir=Path(run_dir) if run_dir else DEFAULT_OUT_ROOT / f'v4.29-daily-{date_text}',
        out_dir=Path(out_dir) if out_dir else DEFAULT_E2E_ROOT / date_text,
        delivery_dir=Path(delivery_dir) if delivery_dir else DEFAULT_DELIVERY_DIR,
        python=python or sys.executable,
        timeout_seconds=timeout,
        planner=planner_name,
        limit=limit,
        script_root=script_root,
    )
    selected = config.clues if limit is None else config.clues[:limit]
    skipped = len(config.clues) - len(selected)
    clue_steps = tuple(
        ClueStep(clue=clue,
                 command=tuple(_clue_command(clue, options)),
                 timeout_seconds=round(timeout + TIMEOUT_MARGIN_SECONDS, 3))
        for clue in selected)
    export_steps = tuple(
        ExportStep(name=name, command=tuple(_export_command(script, options)),
                   timeout_seconds=EXPORT_TIMEOUT_SECONDS)
        for name, script in EXPORTS)
    return Plan(config=config, options=options, clues=clue_steps,
                exports=export_steps, skipped_by_limit=skipped)


def _check_date(value: str) -> str:
    text = str(value or '').strip()
    if not re.fullmatch(r'\d{8}', text):
        raise ValueError(f'date 必须是 YYYYMMDD：{value!r}')
    try:
        datetime.strptime(text, '%Y%m%d')
    except ValueError as exc:
        raise ValueError(f'date 不是有效日期：{value!r}') from exc
    return text


def _clue_command(clue: Clue, options: Options) -> list[str]:
    command = [
        options.python, '-X', 'utf8',
        str(options.script_root / E2E_SCRIPT),
        '--title', clue.title,
        '--event-type', clue.event_type,
        '--event-id', clue.event_id,
        '--out', str(options.out_dir),
        '--delivery-dir', str(options.delivery_dir),
        '--planner', options.planner,
        '--timeout', f'{options.timeout_seconds:g}',
    ]
    if clue.urls:
        command.extend(['--urls', ','.join(clue.urls)])
    return command


def _export_command(script: Path, options: Options) -> list[str]:
    return [options.python, '-X', 'utf8', str(options.script_root / script)]


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------


def run_command(command: Sequence[str], timeout: float, *, cwd: Path = ROOT) -> CommandResult:
    """真实子进程（UTF-8、捕获输出、超时不抛异常）；失败归一成 CommandResult。"""
    command = list(command)
    started = time.monotonic()
    try:
        proc = subprocess.run(command, check=False, cwd=str(cwd), capture_output=True,
                              text=True, encoding='utf-8', errors='replace',
                              timeout=timeout)
        return CommandResult(command=command, returncode=proc.returncode,
                             stdout=proc.stdout or '', stderr=proc.stderr or '',
                             elapsed_seconds=round(time.monotonic() - started, 3))
    except subprocess.TimeoutExpired as exc:
        return CommandResult(command=command, returncode=-1,
                             stdout=_as_text(exc.stdout), stderr=_as_text(exc.stderr),
                             elapsed_seconds=round(time.monotonic() - started, 3),
                             timed_out=True)
    except OSError as exc:
        return CommandResult(command=command, returncode=-2, stderr=f'{type(exc).__name__}: {exc}',
                             elapsed_seconds=round(time.monotonic() - started, 3))


def execute(plan: Plan, *, runner: Runner | None = None,
            stream: Any = None) -> dict[str, Any]:
    """按计划串行执行线索与导出，写 run.json；单条失败继续。"""
    out = sys.stdout if stream is None else stream
    if runner is None:
        runner = partial(run_command, cwd=plan.options.cwd)

    run_dir = plan.options.run_dir
    run_dir.mkdir(parents=True, exist_ok=True)
    report = _new_report(plan)
    _write_report(run_dir, report)

    for step in plan.clues:
        budget = plan.config.budget_cny
        used = _used_cost(report)
        if budget > 0 and used >= budget:
            report['skipped'].append({'index': step.clue.index, 'title': step.clue.title,
                                      'event_id': step.clue.event_id,
                                      'reason': 'budget_cny'})
            _emit(out, f'[skip] {step.clue.title}：已达成本上限 {budget:g} 元（估算 {used:g} 元）')
            continue
        entry = _run_clue(step, plan, runner)
        report['clues'].append(entry)
        _refresh_totals(report)
        _write_report(run_dir, report)
        _emit(out, _clue_line(entry))

    for step in plan.exports:
        entry = _run_export(step, runner)
        report['exports'].append(entry)
        _refresh_totals(report)
        _write_report(run_dir, report)
        _emit(out, _export_line(entry))

    report['finished_at'] = _timestamp()
    report['status'] = _overall_status(report)
    _refresh_totals(report)
    _write_report(run_dir, report)
    return report


def _run_clue(step: ClueStep, plan: Plan, runner: Runner) -> dict[str, Any]:
    result = _call_runner(runner, step.command, step.timeout_seconds)
    payload = _json_from_stdout(result.stdout)
    manifest_path = Path(plan.options.out_dir) / step.clue.event_id / 'e2e.json'
    manifest = _read_json(manifest_path)

    provider: dict[str, Any] = manifest.get('provider') or {}
    if not isinstance(provider, dict):
        provider = {}
    if not provider and isinstance(payload.get('provider'), dict):
        provider = payload['provider']
    cost = provider.get('estimated_cost_cny')
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        cost = None

    status, error = 'ok', None
    if result.timed_out:
        status = 'failed'
        error = f'超时：{step.timeout_seconds:g}s 内未完成'
    elif (result.returncode != 0 or payload.get('status') == 'failed'
          or manifest.get('status') == 'failed'):
        status = 'failed'
        error = _error_summary(result=result, payload=payload, manifest=manifest,
                               timeout=step.timeout_seconds)

    delivery = payload.get('delivery') or (manifest.get('delivery') or {}).get('status')
    return {
        'index': step.clue.index,
        'event_id': step.clue.event_id,
        'title': step.clue.title,
        'event_type': step.clue.event_type,
        'urls': list(step.clue.urls),
        'status': status,
        'exit_code': result.returncode,
        'timed_out': result.timed_out,
        'elapsed_seconds': result.elapsed_seconds or 0.0,
        'estimated_cost_cny': cost,
        'provider_calls': provider.get('calls'),
        'delivery': delivery,
        'facts': payload.get('facts'),
        'e2e_manifest': _pretty(manifest_path) if manifest_path.is_file() else None,
        'command': _display_command(step.command),
        'error': error,
        'note': step.clue.note or None,
        'stdout_tail': _tail(result.stdout) if status != 'ok' else None,
        'stderr_tail': _tail(result.stderr),
    }


def _run_export(step: ExportStep, runner: Runner) -> dict[str, Any]:
    result = _call_runner(runner, step.command, step.timeout_seconds)
    status = 'ok' if result.returncode == 0 and not result.timed_out else 'failed'
    error = None
    if status == 'failed':
        if result.timed_out:
            error = f'超时：{step.timeout_seconds:g}s 内未完成'
        else:
            error = _first_nonempty(_first_line(result.stderr),
                                    f'退出码 {result.returncode}')
    return {
        'name': step.name,
        'status': status,
        'exit_code': result.returncode,
        'timed_out': result.timed_out,
        'elapsed_seconds': result.elapsed_seconds or 0.0,
        'command': _display_command(step.command),
        'stdout_tail': _tail(result.stdout),
        'stderr_tail': _tail(result.stderr),
        'error': error,
    }


def _call_runner(runner: Runner, command: Sequence[str], timeout: float) -> CommandResult:
    started = time.monotonic()
    try:
        return runner(command, timeout)
    except Exception as exc:  # noqa: BLE001 - 子进程层兜底：记一条失败，不中断整轮
        return CommandResult(command=list(command), returncode=-2,
                             stderr=f'{type(exc).__name__}: {exc}',
                             elapsed_seconds=round(time.monotonic() - started, 3))


def _new_report(plan: Plan) -> dict[str, Any]:
    options = plan.options
    report: dict[str, Any] = {
        'schema': RUN_SCHEMA,
        'started_at': _timestamp(),
        'finished_at': None,
        'date': options.date,
        'status': 'running',
        'config': {'path': _pretty(plan.config.path), 'schema': plan.config.schema,
                   'digest': plan.config.digest,
                   'clues_in_config': len(plan.config.clues)},
        'options': {'planner': options.planner,
                    'timeout_seconds': options.timeout_seconds,
                    'limit': options.limit,
                    'budget_cny': plan.config.budget_cny},
        'run_dir': _pretty(options.run_dir),
        'out_dir': _pretty(options.out_dir),
        'delivery_dir': _pretty(options.delivery_dir),
        'planned_clues': len(plan.clues),
        'skipped_by_limit': plan.skipped_by_limit,
        'clues': [],
        'exports': [],
        'skipped': [],
        'totals': {},
        'note': '每日内容更新清单；单条失败不中断，失败原样记录，不自动发布。',
    }
    _refresh_totals(report)
    return report


def _refresh_totals(report: dict[str, Any]) -> None:
    clues = report.get('clues') or []
    exports = report.get('exports') or []
    costs = [entry['estimated_cost_cny'] for entry in clues
             if isinstance(entry.get('estimated_cost_cny'), (int, float))]
    elapsed = sum(float(entry.get('elapsed_seconds') or 0.0)
                  for entry in [*clues, *exports])
    report['totals'] = {
        'planned': report.get('planned_clues', 0),
        'executed': len(clues),
        'ok': sum(1 for entry in clues if entry.get('status') == 'ok'),
        'failed': sum(1 for entry in clues if entry.get('status') != 'ok'),
        'skipped_by_limit': report.get('skipped_by_limit', 0),
        'skipped_by_budget': sum(1 for item in report.get('skipped') or []
                                 if item.get('reason') == 'budget_cny'),
        'exports_ok': sum(1 for entry in exports if entry.get('status') == 'ok'),
        'exports_failed': sum(1 for entry in exports if entry.get('status') != 'ok'),
        'elapsed_seconds': round(elapsed, 3),
        'estimated_cost_cny': round(sum(costs), 4) if costs else None,
    }


def _used_cost(report: dict[str, Any]) -> float:
    costs = [entry['estimated_cost_cny'] for entry in report.get('clues') or []
             if isinstance(entry.get('estimated_cost_cny'), (int, float))]
    return round(sum(costs), 4) if costs else 0.0


def _overall_status(report: dict[str, Any]) -> str:
    clues = report.get('clues') or []
    if not clues:
        return 'failed'
    clue_ok = sum(1 for entry in clues if entry.get('status') == 'ok')
    export_ok = all(entry.get('status') == 'ok' for entry in report.get('exports') or [])
    budget_skipped = any(item.get('reason') == 'budget_cny'
                         for item in report.get('skipped') or [])
    if clue_ok == len(clues) and export_ok and not budget_skipped:
        return 'ok'
    return 'degraded' if clue_ok else 'failed'


# ---------------------------------------------------------------------------
# 输出与工具
# ---------------------------------------------------------------------------


def print_plan(plan: Plan, stream: Any = None) -> None:
    """dry-run：只描述将要发生什么，不执行、不写文件。"""
    out = sys.stdout if stream is None else stream
    options = plan.options
    config = plan.config
    _emit(out, f'[dry-run] 配置：{_pretty(config.path)}'
               f'（schema={config.schema}，digest={config.digest[:19]}…）')
    _emit(out, f'[dry-run] 运行清单：{_pretty(options.run_dir / "run.json")}')
    _emit(out, f'[dry-run] e2e 输出：{_pretty(options.out_dir)}'
               f'；交付目录：{_pretty(options.delivery_dir)}')
    budget = '不限制' if config.budget_cny <= 0 else f'{config.budget_cny:g} 元（估算）'
    _emit(out, f'[dry-run] 线索：{len(plan.clues)} 条待执行 / '
               f'配置 {len(config.clues)} 条；因 --limit 跳过 {plan.skipped_by_limit} 条；'
               f'成本上限：{budget}')
    for number, step in enumerate(plan.clues, 1):
        clue = step.clue
        _emit(out, f'  {number}. {clue.title}')
        _emit(out, f'     event_id={clue.event_id}  event_type={clue.event_type}  '
                   f'子进程超时={step.timeout_seconds:g}s')
        for url in clue.urls:
            _emit(out, f'     url: {url}')
        if clue.note:
            _emit(out, f'     备注：{clue.note}')
        _emit(out, f'     $ {_display_command(step.command)}')
    _emit(out, '[dry-run] 线索跑完后依次导出（导出失败不影响清单落盘）：')
    for step in plan.exports:
        _emit(out, f'     $ {_display_command(step.command)}')
    _emit(out, '[dry-run] 未执行任何子进程，未写入任何文件。')


def _clue_line(entry: dict[str, Any]) -> str:
    cost = entry.get('estimated_cost_cny')
    cost_text = f'，估算 {cost:g} 元' if isinstance(cost, (int, float)) else ''
    line = (f"[{entry['index']}] {entry['title']} → {entry['status']}"
            f"（{entry['elapsed_seconds']:g}s{cost_text}）")
    if entry.get('error'):
        line += f'；{entry["error"]}'
    return line


def _export_line(entry: dict[str, Any]) -> str:
    line = f"[export] {entry['name']} → {entry['status']}（{entry['elapsed_seconds']:g}s）"
    if entry.get('error'):
        line += f'；{entry["error"]}'
    return line


def _write_report(run_dir: Path, report: dict[str, Any]) -> None:
    atomic_write_json(run_dir / 'run.json', report)


def _error_summary(*, result: CommandResult, payload: dict[str, Any],
                   manifest: dict[str, Any], timeout: float) -> str:
    if result.timed_out:
        return f'超时：{timeout:g}s 内未完成'
    research = manifest.get('research') if isinstance(manifest.get('research'), dict) else {}
    candidates = (
        payload.get('error'),
        research.get('error'),
        manifest.get('error'),
        _first_line(result.stderr),
    )
    return _first_nonempty(*candidates) or f'退出码 {result.returncode}'


def _json_from_stdout(text: str) -> dict[str, Any]:
    """e2e 把清单打成一行 JSON；容忍子进程混入别的前缀输出。"""
    text = (text or '').strip()
    try:
        value = json.loads(text)
        return value if isinstance(value, dict) else {}
    except ValueError:
        start, end = text.find('{'), text.rfind('}')
        if start >= 0 and end > start:
            try:
                value = json.loads(text[start:end + 1])
                return value if isinstance(value, dict) else {}
            except ValueError:
                return {}
    return {}


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _as_text(value: Any) -> str:
    if value is None:
        return ''
    if isinstance(value, bytes):
        return value.decode('utf-8', 'replace')
    return str(value)


def _first_line(text: str) -> str:
    for line in (text or '').splitlines():
        if line.strip():
            return line.strip()
    return ''


def _first_nonempty(*values: Any) -> str:
    for value in values:
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text[:500]
    return ''


def _tail(text: str, limit: int = 600) -> str | None:
    text = (text or '').strip()
    return text[-limit:] if text else None


def _timestamp() -> str:
    return datetime.now(TZ).isoformat(timespec='seconds')


def _pretty(path: Path) -> str:
    """仓库内路径显示成相对 POSIX 路径；临时目录保持绝对路径。"""
    path = Path(path)
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except (ValueError, OSError):
        return str(path)


def _display_command(command: Sequence[str]) -> str:
    """给人和 run.json 看的命令：解释器显示为 python，仓库内路径尽量相对。"""
    parts: list[str] = []
    for index, raw in enumerate(command):
        text = str(raw)
        if index == 0 and Path(text).name.lower().startswith('python'):
            text = 'python'
        elif text.startswith(str(ROOT)):
            text = _pretty(Path(text))
        if not text or any(char.isspace() for char in text):
            text = '"' + text.replace('"', '\\"') + '"'
        parts.append(text)
    return ' '.join(parts)


def _emit(stream: Any, text: str) -> None:
    try:
        print(text, file=stream, flush=True)
    except (OSError, ValueError):  # pythonw / 已关闭的日志句柄：不影响运行
        pass


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='V4.29 每日内容更新（线索 → e2e → 公开导出）')
    parser.add_argument('--config', default=str(DEFAULT_CONFIG_PATH),
                        help='配置文件（默认 config/v4_daily.json）')
    parser.add_argument('--dry-run', action='store_true',
                        help='只打印计划，不执行子进程、不写文件')
    parser.add_argument('--limit', type=int, default=None, help='最多执行多少条线索（默认全部）')
    parser.add_argument('--date', default=None, help='运行日期 YYYYMMDD（默认今天，UTC+08）')
    parser.add_argument('--timeout', type=float, default=None,
                        help='单条线索的研究超时秒数（默认取配置）')
    parser.add_argument('--planner', choices=PLANNERS, default=None,
                        help='规划器（默认取配置，默认 template）')
    parser.add_argument('--out-root', default=None,
                        help=f'运行清单根目录（默认 {_pretty(DEFAULT_OUT_ROOT)}）')
    parser.add_argument('--out', dest='out_dir', default=None,
                        help='e2e 输出目录（默认 data/v4/e2e/<date>）')
    parser.add_argument('--delivery-dir', default=None,
                        help='交付目录（默认 data/v4/deliveries）')
    parser.add_argument('--python', default=sys.executable, help='调子进程用的解释器')
    parser.add_argument('--json', action='store_true',
                        help='运行结束后把完整 run.json 打到 stdout')
    args = parser.parse_args(argv)

    try:
        date = (_check_date(args.date) if args.date
                else datetime.now(TZ).strftime('%Y%m%d'))
        out_root = _resolve(args.out_root) or DEFAULT_OUT_ROOT
        plan = prepare(args.config, date=date,
                       run_dir=out_root / f'v4.29-daily-{date}',
                       out_dir=_resolve(args.out_dir),
                       delivery_dir=_resolve(args.delivery_dir),
                       limit=args.limit, timeout_seconds=args.timeout,
                       planner=args.planner, python=args.python)
    except (ConfigError, ValueError) as exc:
        print(f'配置/参数错误：{exc}', file=sys.stderr)
        return 2

    if args.dry_run:
        print_plan(plan)
        return 0

    report = execute(plan)
    totals = report['totals']
    print(f"状态：{report['status']}；线索 {totals['executed']} 条"
          f"（ok {totals['ok']} / failed {totals['failed']}）"
          f"；导出 ok {totals['exports_ok']} / failed {totals['exports_failed']}"
          f"；清单：{_pretty(plan.options.run_dir / 'run.json')}")
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['status'] == 'ok' else 1


def _resolve(value: str | None) -> Path | None:
    """CLI 相对路径按仓库根解析（与在哪个目录敲命令无关）。"""
    if not value:
        return None
    path = Path(value)
    return path if path.is_absolute() else ROOT / path


if __name__ == '__main__':
    raise SystemExit(main())
