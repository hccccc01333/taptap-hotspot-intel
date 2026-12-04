"""V4.39 迁移期「重复链路冻结」状态核对与安全执行。

只做两件事：

1. **核对**（只读）：读 ``migration/legacy_freeze.json``，查 ``ArkIntelScheduler``
   （V3，应为 Disabled）与 ``ArkIntelV4Daily``（V4，应为 Ready）两条计划任务，
   对比 V3 库 ``data/v3/agent.sqlite3`` 的大小 / mtime / sha256 是否未变，
   并读取 ``V3_DELIVERY_FROZEN`` 开关（``agent_v3/freeze.py``）。
2. **安全执行**：只允许 ``disable_scheduler`` / ``freeze_v3_writes`` 两类可回滚动作。

本模块的硬约束（代码层面保证，不靠人工记忆）：

- 不删除任何文件，不调用 ``os.remove`` / ``unlink`` / ``shutil.rmtree``；
- 不打开、不写入 V3 数据库（只 ``os.stat`` + 分块读哈希）；
- ``freeze_v3_writes`` 只生成启用命令与说明，**不持久化**系统环境变量；
- ``disable_scheduler`` 只改任务状态（``Disable-ScheduledTask``），可
  ``Enable-ScheduledTask`` 原路回滚，且 V4 未 Ready 时拒绝执行。

命令行入口见 ``scripts/v4_legacy_status.py``。

    from migration.legacy_freeze import read_plan, check_status
    plan = read_plan('migration/legacy_freeze.json')
    status = check_status(plan)
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

PLAN_SCHEMA_PREFIX = 'v4-legacy-freeze-plan'
STATUS_SCHEMA = 'v4-legacy-freeze-status-v0.1'
APPLY_SCHEMA = 'v4-legacy-freeze-apply-v0.1'

TZ = timezone(timedelta(hours=8))

V3_TASK = 'ArkIntelScheduler'
V4_TASK = 'ArkIntelV4Daily'
V3_TASK_EXPECTED = 'Disabled'
V4_TASK_EXPECTED = 'Ready'
READY_STATES = ('Ready', 'Running')

ENV_FLAG = 'V3_DELIVERY_FROZEN'
TRUTHY = ('1', 'true', 'yes', 'on', 'enabled')

#: 唯一允许自动执行的两类动作；其余一律人工确认。
SAFE_ACTIONS = ('disable_scheduler', 'freeze_v3_writes')

#: 每条链路可安全执行的动作白名单。未列出的链路 = 没有可自动执行的动作。
ACTIONS_BY_CHAIN: dict[str, tuple[str, ...]] = {
    'D4': ('freeze_v3_writes',),
    'D8': ('disable_scheduler',),
}

DEFAULT_PLAN = Path('migration/legacy_freeze.json')
DEFAULT_STATUS_DIR = Path('docs_local/evaluations/v4.39-legacy-status')
DEFAULT_STATUS_FILE = DEFAULT_STATUS_DIR / 'status.json'
DEFAULT_V3_DB = Path('data/v3/agent.sqlite3')

#: 2026-12-04 基线指纹：库未变才允许停 V3 调度 / 收紧写权。
DEFAULT_V3_DB_BASELINE: dict[str, Any] = {
    'size': 607186944,
    'mtime': '2026-12-03T20:49:53+08:00',
    'sha256': ('6caae69d0250ab931dc3ab6ae5cc531c'
               'e318be84af23626a60e01be85342d654'),
}

_DESTRUCTIVE_TOKENS = frozenset({
    'delete', 'deleted', 'remove', 'removed', 'rm', 'rmdir', 'del',
    'drop', 'truncate', 'wipe', 'purge', 'unlink', 'vacuum', 'erase',
    'shred', 'destroy', 'clean', 'cleanup',
})

_TASK_NAME_RE = re.compile(r'^[A-Za-z0-9_.\-]{1,64}$')

_STATE_ALIASES = {
    'ready': 'Ready',
    'running': 'Running',
    'disabled': 'Disabled',
    'queued': 'Queued',
    'unknown': 'Unknown',
    'notfound': 'NotFound',
    'not found': 'NotFound',
    'missing': 'NotFound',
}

_FREEZE_GUARANTEES = {
    'files_deleted': 0,
    'database_modified': False,
    'env_var_persisted': False,
    'destructive_actions_allowed': False,
}


# --------------------------------------------------------------------------
# 异常
# --------------------------------------------------------------------------


class FreezeError(RuntimeError):
    """冻结核对/执行过程中的错误。"""


class PlanError(FreezeError):
    """冻结计划本身不合法（不存在、坏 JSON、声明删数据等）。"""


class UnsafeAction(FreezeError):
    """请求的动作不在可回滚白名单内，或前置条件不满足。"""


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------


def _now(moment: datetime | None = None) -> str:
    moment = moment or datetime.now(TZ)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=TZ)
    return moment.astimezone(TZ).isoformat(timespec='seconds')


def is_truthy(value: Any) -> bool:
    """与 ``agent_v3/freeze.py`` 一致的开关判定。"""
    return str(value if value is not None else '').strip().lower() in TRUTHY


def freeze_flag_enabled(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return is_truthy(source.get(ENV_FLAG))


def _destructive_tokens(text: str) -> set[str]:
    tokens = {item for item in re.split(r'[^a-z0-9]+', str(text).lower()) if item}
    return tokens & _DESTRUCTIVE_TOKENS


def _validate_task_name(name: str) -> str:
    if not _TASK_NAME_RE.match(str(name or '')):
        raise FreezeError(f'非法的计划任务名：{name!r}')
    return str(name)


def _resolve(base: Path, value: str | os.PathLike[str] | None, default: Path) -> Path:
    candidate = Path(value) if value is not None else default
    if not candidate.is_absolute():
        candidate = base / candidate
    return candidate


# --------------------------------------------------------------------------
# 1. 计划读取
# --------------------------------------------------------------------------


def read_plan(
    path: str | os.PathLike[str] = DEFAULT_PLAN,
    *,
    root: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """读取并校验冻结计划，返回归一化后的计划（含每条链路的 disposition/action）。

    坏计划一律抛 :class:`PlanError`；声明 ``delete_data: true`` 的计划会被拒绝加载，
    因此本工具的输入面里不存在“删数据”的语义。
    """
    base = Path(root) if root is not None else ROOT
    plan_path = _resolve(base, path, DEFAULT_PLAN)
    if not plan_path.is_file():
        raise PlanError(f'冻结计划不存在：{plan_path}')
    try:
        text = plan_path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        raise PlanError(f'冻结计划读取失败：{exc}') from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PlanError(f'冻结计划不是合法 JSON：{exc}') from exc
    return _validate_plan(raw, plan_path)


def _validate_plan(raw: Any, plan_path: Path) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise PlanError('冻结计划顶层必须是 JSON 对象')
    schema = raw.get('schema')
    if not isinstance(schema, str) or not schema.startswith(PLAN_SCHEMA_PREFIX):
        raise PlanError(f'冻结计划 schema 不匹配：{schema!r}')
    raw_chains = raw.get('chains')
    if not isinstance(raw_chains, list) or not raw_chains:
        raise PlanError('冻结计划必须包含非空 chains 列表')

    chains: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw_chains, start=1):
        if not isinstance(item, dict):
            raise PlanError(f'第 {index} 条链路不是对象')
        chain_id = item.get('id')
        if not isinstance(chain_id, str) or not chain_id.strip():
            raise PlanError(f'第 {index} 条链路缺少 id')
        chain_id = chain_id.strip()
        if chain_id in seen:
            raise PlanError(f'链路 id 重复：{chain_id}')
        seen.add(chain_id)
        for key in ('capability', 'disposition', 'action'):
            value = item.get(key)
            if not isinstance(value, str) or not value.strip():
                raise PlanError(f'链路 {chain_id} 缺少 {key}')
        if 'delete_data' not in item:
            raise PlanError(f'链路 {chain_id} 缺少 delete_data 声明')
        if item.get('delete_data') is not False:
            raise PlanError(
                f'链路 {chain_id} 声明 delete_data={item.get("delete_data")!r}，'
                '本工具不允许删除任何数据，拒绝加载该计划')
        action = item['action'].strip()
        unsafe = _destructive_tokens(action)
        if unsafe:
            raise UnsafeAction(
                f'链路 {chain_id} 的 action={action!r} 含破坏性语义 {sorted(unsafe)}，拒绝加载')
        safe_actions = tuple(ACTIONS_BY_CHAIN.get(chain_id, ()))
        unknown = [name for name in safe_actions if name not in SAFE_ACTIONS]
        if unknown:  # 白名单自检：模块自身配置错了也不允许执行
            raise UnsafeAction(f'链路 {chain_id} 配置了非白名单动作 {unknown}')
        chains.append({
            'id': chain_id,
            'capability': item['capability'].strip(),
            'disposition': item['disposition'].strip(),
            'action': action,
            'v3': item.get('v3'),
            'v4': item.get('v4'),
            'delete_data': False,
            'note': item.get('note') or '',
            'safe_actions': list(safe_actions),
            'status': 'unchecked',
        })

    return {
        'schema': schema,
        'generated_at': raw.get('generated_at'),
        'scope': raw.get('scope') or '',
        'path': str(plan_path),
        'chains': chains,
        'count': len(chains),
    }


# --------------------------------------------------------------------------
# 2. V3 库指纹（只 stat + 分块读哈希，绝不打开写）
# --------------------------------------------------------------------------


def fingerprint_file(
    path: str | os.PathLike[str],
    *,
    hash_file: bool = True,
    chunk_size: int = 1 << 20,
) -> dict[str, Any]:
    """返回文件的大小 / mtime / sha256 指纹；只读。"""
    target = Path(path)
    stat = target.stat()
    digest = None
    if hash_file:
        hasher = hashlib.sha256()
        with target.open('rb') as handle:
            for block in iter(lambda: handle.read(chunk_size), b''):
                hasher.update(block)
        digest = hasher.hexdigest()
    return {
        'path': str(target),
        'exists': True,
        'size': stat.st_size,
        'mtime': _now(datetime.fromtimestamp(stat.st_mtime, TZ)),
        'sha256': digest,
    }


def compare_fingerprint(
    live: Mapping[str, Any] | None,
    baseline: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """比对实时指纹与基线，返回 ``{'unchanged': bool, 'mismatches': [...]}``。"""
    live = dict(live or {})
    baseline = dict(baseline or {})
    mismatches: list[dict[str, Any]] = []
    if not live.get('exists'):
        return {
            'unchanged': False,
            'mismatches': [{
                'field': 'exists',
                'expected': True,
                'actual': False,
                'detail': 'V3 库不存在（本工具不会创建/删除它）',
            }],
        }
    for field in ('size', 'mtime', 'sha256'):
        expected = baseline.get(field)
        actual = live.get(field)
        if expected is None or actual is None:
            continue
        if field == 'mtime':
            expected = _now(datetime.fromisoformat(str(expected)))
            actual = _now(datetime.fromisoformat(str(actual)))
        if str(expected) != str(actual):
            mismatches.append({
                'field': field,
                'expected': expected if field != 'sha256' else str(expected)[:16] + '…',
                'actual': actual if field != 'sha256' else str(actual)[:16] + '…',
                'detail': f'{field} 与基线不一致',
            })
    return {'unchanged': not mismatches, 'mismatches': mismatches}


def check_db_unchanged(
    *,
    root: str | os.PathLike[str] | None = None,
    db_path: str | os.PathLike[str] | None = None,
    baseline: Mapping[str, Any] | None = None,
    hash_file: bool = True,
) -> dict[str, Any]:
    """核对 V3 库相对基线未变（大小 / mtime / sha256）。"""
    base = Path(root) if root is not None else ROOT
    target = _resolve(base, db_path, DEFAULT_V3_DB)
    expect = dict(DEFAULT_V3_DB_BASELINE if baseline is None else baseline)
    try:
        live = fingerprint_file(target, hash_file=hash_file)
    except FileNotFoundError:
        live = {'path': str(target), 'exists': False, 'size': None,
                'mtime': None, 'sha256': None}
    except OSError as exc:
        raise FreezeError(f'V3 库指纹读取失败：{exc}') from exc
    result = compare_fingerprint(live, expect)
    return {
        'path': str(target),
        'live': live,
        'baseline': expect,
        'unchanged': result['unchanged'],
        'mismatches': result['mismatches'],
    }


# --------------------------------------------------------------------------
# 3. 计划任务状态
# --------------------------------------------------------------------------


def normalize_task_state(raw: Any) -> str:
    """把 ``Get-ScheduledTask`` 的 State（枚举/中文/缺失）归一成标准字符串。"""
    if raw is None:
        return 'NotFound'
    if isinstance(raw, Mapping):
        raw = raw.get('state', raw.get('State'))
    text = str(raw).strip()
    if not text:
        return 'Unknown'
    return _STATE_ALIASES.get(text.lower(), 'Unknown')


def _task_query_script(names: Sequence[str]) -> str:
    quoted = ', '.join("'" + name + "'" for name in names)
    return (
        "$ErrorActionPreference='SilentlyContinue'; $out=@(); "
        f"foreach ($n in @({quoted})) {{ "
        "$t = Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue; "
        "if ($t) { $out += [pscustomobject]@{ name = $n; state = [string]$t.State } } "
        "else { $out += [pscustomobject]@{ name = $n; state = 'NotFound' } } }; "
        'ConvertTo-Json -InputObject @($out) -Compress'
    )


def _run_powershell(script: str, *, timeout: float = 30.0) -> str:
    """执行 PowerShell 片段；只用于查询/切换计划任务状态。"""
    import subprocess

    last_error: Any = None
    for exe in ('powershell.exe', 'powershell', 'pwsh'):
        try:
            proc = subprocess.run(
                [exe, '-NoProfile', '-NonInteractive', '-Command', script],
                capture_output=True, text=True, encoding='utf-8',
                errors='replace', timeout=timeout, check=False,
            )
        except FileNotFoundError as exc:
            last_error = exc
            continue
        except OSError as exc:
            raise FreezeError(f'无法调用 {exe}：{exc}') from exc
        if proc.returncode == 0:
            return proc.stdout
        last_error = FreezeError(
            f'{exe} 退出码 {proc.returncode}：{(proc.stderr or "").strip()[:300]}')
    raise FreezeError(f'PowerShell 不可用，无法查询计划任务：{last_error}')


def _parse_task_output(raw: Any, names: Sequence[str]) -> dict[str, dict[str, Any]]:
    if raw is None:
        rows: list[Any] = []
    elif isinstance(raw, Mapping):
        rows = [{'name': key, 'state': value} for key, value in raw.items()]
    elif isinstance(raw, (list, tuple)):
        rows = list(raw)
    else:
        text = str(raw).strip()
        if not text:
            rows = []
        else:
            try:
                data = json.loads(text)
            except json.JSONDecodeError as exc:
                raise FreezeError(f'计划任务查询结果不是 JSON：{exc}') from exc
            rows = data if isinstance(data, list) else [data]

    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        name = row.get('name') or row.get('Name') or row.get('TaskName')
        if not name:
            continue
        name = str(name)
        state = normalize_task_state(row.get('state', row.get('State')))
        found[name] = {'name': name, 'state': state, 'exists': state != 'NotFound'}

    result: dict[str, dict[str, Any]] = {}
    for name in names:
        result[name] = found.get(name, {'name': name, 'state': 'NotFound',
                                        'exists': False})
    return result


def query_scheduled_tasks(
    names: Sequence[str],
    *,
    runner: Callable[[Sequence[str]], Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """查询计划任务状态；``runner`` 可注入（测试用），默认走 PowerShell。"""
    checked = [_validate_task_name(name) for name in names]
    raw = runner(checked) if runner is not None else _run_powershell(
        _task_query_script(checked))
    return _parse_task_output(raw, checked)


def set_task_enabled(
    name: str,
    enabled: bool,
    *,
    powershell: Callable[..., str] | None = None,
) -> str:
    """启用/停用计划任务（只改状态，不删任务、不改触发器）。"""
    _validate_task_name(name)
    verb = 'Enable-ScheduledTask' if enabled else 'Disable-ScheduledTask'
    script = (
        "$ErrorActionPreference='Stop'; "
        f"{verb} -TaskName '{name}' | Out-Null; 'ok'"
    )
    runner = powershell or _run_powershell
    try:
        return runner(script)
    except FreezeError:
        raise
    except Exception as exc:  # pragma: no cover - 防御：外层统一成 FreezeError
        raise FreezeError(f'{verb} 失败：{exc}') from exc


# --------------------------------------------------------------------------
# 4. 状态核对
# --------------------------------------------------------------------------


def _task_check(state: str, expected: str) -> dict[str, Any]:
    return {
        'state': state,
        'expected': expected,
        'ok': state == expected,
        'ready': state in READY_STATES,
        'exists': state != 'NotFound',
    }


def _action_state(action: str, checks: Mapping[str, Any]) -> tuple[str, str]:
    """某个安全动作当前处于什么状态。返回 (status, detail)。"""
    if action == 'disable_scheduler':
        task = checks['v3_task']
        if task['ok']:
            return 'satisfied', f'{V3_TASK} 已是 Disabled'
        if task['state'] in READY_STATES:
            return 'safe_to_apply', (
                f'{V3_TASK} 当前 {task["state"]}，可用 Disable-ScheduledTask 停用'
                '（不删任务，可 Enable-ScheduledTask 回滚）')
        if task['state'] == 'NotFound':
            return 'manual_review', '计划任务不存在；不自动创建也不删除，需人工确认'
        return 'manual_review', f'未知任务状态 {task["state"]}，需人工确认'
    if action == 'freeze_v3_writes':
        flag = checks['v3_delivery_frozen']
        if flag['enabled']:
            return 'satisfied', f'{ENV_FLAG} 已启用'
        return 'safe_to_apply', (
            f'{ENV_FLAG} 未启用；可在 V3 进程环境里设置该变量'
            '（本工具只输出命令与说明，不持久化系统环境变量）')
    return 'manual_review', f'未定义的安全动作：{action}'


def _evaluate_chain(
    chain: Mapping[str, Any],
    checks: Mapping[str, Any],
) -> tuple[str, dict[str, Any]]:
    safe = tuple(chain.get('safe_actions') or ())
    if not safe:
        if chain.get('action') == 'review':
            return 'manual_review', {}
        return 'no_safe_action', {}
    states: list[str] = []
    evidence: dict[str, Any] = {}
    for action in safe:
        state, detail = _action_state(action, checks)
        states.append(state)
        evidence[action] = detail
    if all(state == 'satisfied' for state in states):
        status = 'satisfied'
    elif 'safe_to_apply' in states:
        status = 'safe_to_apply'
    else:
        status = 'manual_review'
    return status, evidence


def check_status(
    plan: Mapping[str, Any] | str | os.PathLike[str] | None = None,
    *,
    root: str | os.PathLike[str] | None = None,
    tasks: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    db_path: str | os.PathLike[str] | None = None,
    db_baseline: Mapping[str, Any] | None = None,
    hash_db: bool = True,
    task_runner: Callable[[Sequence[str]], Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """核对 10 条链路的真实状态与四项安全检查。

    参数全部可注入，因此测试不需要真实的计划任务或 607 MB 生产库：

    - ``plan``：:func:`read_plan` 的返回值，或计划文件路径；
    - ``tasks``：``{任务名: 状态}`` 预取值（跳过 PowerShell）；
    - ``env``：环境变量映射（默认 ``os.environ``）；
    - ``db_path`` / ``db_baseline`` / ``hash_db``：V3 库指纹比对配置。
    """
    base = Path(root) if root is not None else ROOT
    if plan is None:
        plan_data = read_plan(DEFAULT_PLAN, root=base)
    elif isinstance(plan, Mapping):
        plan_data = dict(plan)
        if 'chains' not in plan_data:
            raise PlanError('check_status 需要 read_plan 的返回值（缺少 chains）')
    else:
        plan_data = read_plan(plan, root=base)

    environment = os.environ if env is None else env
    if tasks is None:
        task_states = query_scheduled_tasks((V3_TASK, V4_TASK), runner=task_runner)
    else:
        task_states = {
            name: {
                'name': name,
                'state': normalize_task_state(tasks.get(name)),
                'exists': normalize_task_state(tasks.get(name)) != 'NotFound',
            }
            for name in (V3_TASK, V4_TASK)
        }

    v3_task = _task_check(task_states[V3_TASK]['state'], V3_TASK_EXPECTED)
    v3_task['name'] = V3_TASK
    v4_task = _task_check(task_states[V4_TASK]['state'], V4_TASK_EXPECTED)
    v4_task['name'] = V4_TASK

    db = check_db_unchanged(
        root=base, db_path=db_path, baseline=db_baseline, hash_file=hash_db)

    flag = {
        'env_var': ENV_FLAG,
        'value': environment.get(ENV_FLAG),
        'enabled': is_truthy(environment.get(ENV_FLAG)),
    }

    checks: dict[str, Any] = {
        'v3_task': v3_task,
        'v4_task': v4_task,
        'v3_db': db,
        'v3_delivery_frozen': flag,
    }
    gate_ok = bool(v3_task['ok'] and v4_task['ok'] and db['unchanged'])
    blocked_by = [
        name for name, passed in (
            ('v3_task', v3_task['ok']),
            ('v4_task', v4_task['ok']),
            ('v3_db', db['unchanged']),
        ) if not passed
    ]

    chains: list[dict[str, Any]] = []
    for chain in plan_data['chains']:
        item = dict(chain)
        status, evidence = _evaluate_chain(chain, checks)
        item['status'] = status
        item['executed'] = status == 'satisfied'
        item['evidence'] = evidence
        item['reversible'] = _reversible_commands(chain.get('safe_actions') or [])
        chains.append(item)

    counts = {
        status: sum(1 for chain in chains if chain['status'] == status)
        for status in ('satisfied', 'safe_to_apply', 'manual_review',
                       'no_safe_action')
    }
    summary = {
        'total': len(chains),
        **counts,
        'safe_to_apply_ids': [c['id'] for c in chains
                              if c['status'] == 'safe_to_apply'],
        'satisfied_ids': [c['id'] for c in chains if c['status'] == 'satisfied'],
        'manual_review_ids': [c['id'] for c in chains
                             if c['status'] == 'manual_review'],
        'no_safe_action_ids': [c['id'] for c in chains
                               if c['status'] == 'no_safe_action'],
    }

    return {
        'schema': STATUS_SCHEMA,
        'checked_at': _now(now),
        'plan': {
            'path': plan_data.get('path'),
            'schema': plan_data.get('schema'),
            'generated_at': plan_data.get('generated_at'),
            'scope': plan_data.get('scope'),
            'count': plan_data.get('count', len(chains)),
        },
        'checks': checks,
        'gate_ok': gate_ok,
        'blocked_by': blocked_by,
        'chains': chains,
        'summary': summary,
        'constants': {
            'v3_task': V3_TASK,
            'v4_task': V4_TASK,
            'env_flag': ENV_FLAG,
            'safe_actions': list(SAFE_ACTIONS),
        },
    }


# --------------------------------------------------------------------------
# 5. 安全执行
# --------------------------------------------------------------------------


def freeze_write_instructions() -> dict[str, Any]:
    """V3 写权冻结的启用命令与说明（只生成，不执行、不持久化）。"""
    return {
        'env_var': ENV_FLAG,
        'persisted': False,
        'scope': '仅对当前 V3 进程/会话生效；不写注册表、不写系统环境变量',
        'reason': '自动持久化系统环境变量无法安全回滚，故本工具只给命令',
        'session_powershell': f'$env:{ENV_FLAG} = "1"',
        'session_cmd': f'set {ENV_FLAG}=1',
        'python_in_process': (
            f'import os; os.environ["{ENV_FLAG}"] = "1"'),
        'verify': (
            'python -X utf8 -c "from agent_v3.freeze import delivery_frozen; '
            'print(delivery_frozen())"'),
        'rollback': (
            f'Remove-Item Env:{ENV_FLAG} -ErrorAction SilentlyContinue   # 或 set {ENV_FLAG}='),
        'effect': ('设置后 agent_v3.save_material / save_assessments 直接拒绝写入，'
                   '研究/情报读取不受影响'),
    }


def _reversible_commands(actions: Sequence[str]) -> list[str]:
    commands: list[str] = []
    for action in actions:
        if action == 'disable_scheduler':
            commands.append(f'Enable-ScheduledTask -TaskName {V3_TASK}')
        elif action == 'freeze_v3_writes':
            commands.append(f'Remove-Item Env:{ENV_FLAG} -ErrorAction SilentlyContinue')
    return commands


def _known_actions(plan_data: Mapping[str, Any]) -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = {}
    for chain in plan_data['chains']:
        for action in chain.get('safe_actions') or []:
            mapping.setdefault(action, []).append(chain['id'])
    return mapping


def _disable_scheduler(
    *,
    dry_run: bool,
    task_state: str,
    task_runner: Callable[[Sequence[str]], Any] | None,
    powershell: Callable[..., str] | None,
    blocked_reason: str | None = None,
) -> dict[str, Any]:
    base = {
        'action': 'disable_scheduler',
        'target': V3_TASK,
        'reversible': f'Enable-ScheduledTask -TaskName {V3_TASK}',
        'deleted': False,
        'database_modified': False,
    }
    if task_state == 'Disabled':
        return {**base, 'result': 'already_disabled', 'applied': False,
                'detail': f'{V3_TASK} 已是 Disabled，无需操作'}
    if blocked_reason:
        return {**base, 'result': 'blocked', 'applied': False,
                'detail': blocked_reason}
    if task_state == 'NotFound':
        return {**base, 'result': 'blocked', 'applied': False,
                'detail': '计划任务不存在；不自动创建/删除，需人工确认'}
    if task_state not in READY_STATES:
        return {**base, 'result': 'blocked', 'applied': False,
                'detail': f'任务状态 {task_state} 不支持自动停用'}
    if dry_run:
        return {**base, 'result': 'would_disable', 'applied': False,
                'detail': f'preview：将执行 Disable-ScheduledTask -TaskName {V3_TASK}'}
    set_task_enabled(V3_TASK, False, powershell=powershell)
    observed = query_scheduled_tasks((V3_TASK,), runner=task_runner)[V3_TASK]['state']
    if observed == 'Disabled':
        return {**base, 'result': 'disabled', 'applied': True,
                'observed_state': observed,
                'detail': f'{V3_TASK} 已停用（任务保留，可 Enable-ScheduledTask 回滚）'}
    return {**base, 'result': 'disable_unverified', 'applied': False,
            'observed_state': observed,
            'detail': f'已下发停用命令，但复查状态为 {observed}，需人工确认'}


def _freeze_writes(*, enabled: bool) -> dict[str, Any]:
    instructions = freeze_write_instructions()
    return {
        'action': 'freeze_v3_writes',
        'target': ENV_FLAG,
        'result': 'already_enabled' if enabled else 'instruction_only',
        'applied': False,
        'persisted': False,
        'deleted': False,
        'database_modified': False,
        'reversible': f'Remove-Item Env:{ENV_FLAG}',
        'detail': (f'{ENV_FLAG} 已启用' if enabled else
                   '只输出启用命令与说明；未修改系统环境变量，未写注册表'),
        'instructions': instructions,
    }


def apply_safe_freezes(
    plan: Mapping[str, Any] | str | os.PathLike[str] | None = None,
    *,
    actions: Sequence[str] | None = None,
    dry_run: bool = False,
    root: str | os.PathLike[str] | None = None,
    tasks: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    task_runner: Callable[[Sequence[str]], Any] | None = None,
    powershell: Callable[..., str] | None = None,
    db_path: str | os.PathLike[str] | None = None,
    db_baseline: Mapping[str, Any] | None = None,
    hash_db: bool = False,
    verify_after: bool | None = None,
    strict: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    """只执行 ``disable_scheduler`` / ``freeze_v3_writes`` 两类可回滚动作。

    - 不删文件、不改数据库、不持久化环境变量（``guarantees`` 字段逐项记账）；
    - ``disable_scheduler`` 前置条件：V4 任务 Ready/Running、V3 库未变；否则 ``blocked``；
    - ``freeze_v3_writes`` 只生成说明；``applied`` 恒为 False；
    - ``strict=True`` 时，出现 ``blocked`` 结果抛 :class:`UnsafeAction`。
    """
    base = Path(root) if root is not None else ROOT
    plan_data = read_plan(DEFAULT_PLAN, root=base) if plan is None else (
        dict(plan) if isinstance(plan, Mapping) else read_plan(plan, root=base))
    if 'chains' not in plan_data:
        raise PlanError('apply_safe_freezes 需要 read_plan 的返回值（缺少 chains）')

    before = check_status(
        plan_data, root=base, tasks=tasks, env=env, db_path=db_path,
        db_baseline=db_baseline, hash_db=hash_db, task_runner=task_runner,
        now=now,
    )
    checks = before['checks']
    v3_state = checks['v3_task']['state']

    known = _known_actions(plan_data)
    if actions is None:
        requested = [name for name in SAFE_ACTIONS if name in known]
    else:
        requested = []
        for action in actions:
            if action not in SAFE_ACTIONS:
                raise UnsafeAction(
                    f'动作 {action!r} 不在可回滚白名单 {list(SAFE_ACTIONS)} 内')
            if action not in known:
                raise UnsafeAction(
                    f'动作 {action!r} 没有任何链路声明，计划中不存在该动作')
            requested.append(action)

    results: list[dict[str, Any]] = []
    blocked_reason: str | None = None
    if not checks['v4_task']['ready']:
        blocked_reason = (
            f'{V4_TASK} 不是 Ready（当前 {checks["v4_task"]["state"]}），'
            '按计划不在 V4 调度就绪前停 V3')
    elif not checks['v3_db']['unchanged']:
        blocked_reason = 'V3 库指纹与基线不一致，先人工核对再停调度'

    for action in requested:
        chain_ids = known.get(action, [])
        if action == 'disable_scheduler':
            item = _disable_scheduler(
                dry_run=dry_run, task_state=v3_state,
                task_runner=task_runner, powershell=powershell,
                blocked_reason=blocked_reason)
        else:
            item = _freeze_writes(enabled=checks['v3_delivery_frozen']['enabled'])
        item['chains'] = chain_ids
        item['dry_run'] = bool(dry_run)
        results.append(item)
        if item['result'] == 'disabled':
            v3_state = 'Disabled'

    blocked = [item for item in results if item['result'] == 'blocked']
    applied = [item for item in results if item['applied']]
    instructions = [
        {'chain': item['chains'], 'action': item['action'],
         'persisted': False, 'commands': item.get('instructions')}
        for item in results if item['action'] == 'freeze_v3_writes'
    ]

    status_after: dict[str, Any] | None = None
    should_verify = verify_after if verify_after is not None else not dry_run
    if should_verify:
        after_tasks = query_scheduled_tasks(
            (V3_TASK, V4_TASK), runner=task_runner)
        status_after = check_status(
            plan_data, root=base,
            tasks={name: row['state'] for name, row in after_tasks.items()},
            env=env, db_path=db_path, db_baseline=db_baseline,
            hash_db=hash_db, task_runner=task_runner,
            now=now,
        )

    report = {
        'schema': APPLY_SCHEMA,
        'applied_at': _now(now),
        'dry_run': bool(dry_run),
        'plan': {'path': plan_data.get('path'),
                 'count': plan_data.get('count', len(plan_data['chains']))},
        'before': {
            'gate_ok': before['gate_ok'],
            'blocked_by': before['blocked_by'],
            'v3_task': checks['v3_task'],
            'v4_task': checks['v4_task'],
            'v3_db_unchanged': checks['v3_db']['unchanged'],
            'v3_delivery_frozen': checks['v3_delivery_frozen']['enabled'],
        },
        'results': results,
        'applied': [item['action'] for item in applied],
        'blocked': [item['action'] for item in blocked],
        'instructions': instructions,
        'guarantees': dict(_FREEZE_GUARANTEES),
        'status_after': status_after,
    }
    if strict and blocked:
        raise UnsafeAction(
            '安全执行被阻断：' + '；'.join(item['detail'] for item in blocked))
    return report


__all__ = [
    'ACTIONS_BY_CHAIN',
    'APPLY_SCHEMA',
    'DEFAULT_PLAN',
    'DEFAULT_STATUS_DIR',
    'DEFAULT_STATUS_FILE',
    'DEFAULT_V3_DB',
    'DEFAULT_V3_DB_BASELINE',
    'ENV_FLAG',
    'FreezeError',
    'PlanError',
    'SAFE_ACTIONS',
    'STATUS_SCHEMA',
    'TZ',
    'UnsafeAction',
    'V3_TASK',
    'V4_TASK',
    'apply_safe_freezes',
    'check_db_unchanged',
    'check_status',
    'compare_fingerprint',
    'fingerprint_file',
    'freeze_flag_enabled',
    'freeze_write_instructions',
    'is_truthy',
    'normalize_task_state',
    'query_scheduled_tasks',
    'read_plan',
    'set_task_enabled',
]
