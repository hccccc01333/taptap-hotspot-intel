"""V4.31 接管 V3 历史资产：只读 V3 → V4 研究线索 → V4 研究 + 交付。

这是「接管历史资产」的入口，不是数据搬迁：

1. 用 ``mode=ro`` 只读打开 ``data/v3/agent.sqlite3``，把 V3 的 topic/evidence 转成
   V4 研究线索（:mod:`migration.v3_bridge`）；
2. 对每条线索以**子进程**调用 ``scripts/v4_e2e_run.py``（超时、失败继续、预算守卫），
   由它走 V4 的 ``research.cli`` 研究与交付；
3. 把「已迁移 event_id、时间、结果」写进 V4 状态文件，把运行清单写到 ``--out`` 下。

边界：

- V3 数据库只读，绝不写 ``data/v3``；``--state`` / ``--out`` / ``--delivery-dir``
  落在 ``data/v3`` 下会直接拒绝运行；
- 失败原样记录、不伪造交付；``--resume`` 只跳过 ``status=ok`` 的 event_id；
- 预算守卫是「预检预留 + 事后汇总」，不是模型侧的硬上限（见文档「未接通点」）。

用法::

    python -X utf8 scripts/v4_takeover.py --dry-run --limit 20
    python -X utf8 scripts/v4_takeover.py --limit 5 --budget-cny 0.5 --resume ^
        --state docs_local/evaluations/v4.31-v3-takeover/takeover-state.json ^
        --out data/v4/takeover/20261204 --delivery-dir data/v4/deliveries
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json  # noqa: E402
from migration.v3_bridge import (  # noqa: E402
    BridgeError,
    Candidate,
    CandidateScan,
    StateError,
    load_done,
    load_entries,
    record_entry,
    save_state,
    scan_candidates,
)

TZ = timezone(timedelta(hours=8))
SCHEMA = 'v4.31-v3-takeover-v0.1'

#: 受保护的 V3 生产目录：任何写路径落在它下面都拒绝。
PROTECTED_ROOT = ROOT / 'data' / 'v3'
DEFAULT_DB = PROTECTED_ROOT / 'agent.sqlite3'
DEFAULT_RUNNER = ROOT / 'scripts' / 'v4_e2e_run.py'
DEFAULT_STATE = ROOT / 'docs_local' / 'evaluations' / 'v4.31-v3-takeover' / 'takeover-state.json'
DEFAULT_DELIVERY_DIR = ROOT / 'data' / 'v4' / 'deliveries'

#: 外层子进程超时 = 内层研究超时 + 这个宽限，避免内层刚超时就被外层杀掉。
OUTER_TIMEOUT_GRACE = 120.0

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2
EXIT_BUDGET = 3


class UnsafePathError(RuntimeError):
    """写路径落在 V3 生产目录：拒绝运行，而不是“小心一点”。"""


def _resolved(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def assert_safe_write_path(path: str | Path, *,
                           protected_root: Path = PROTECTED_ROOT) -> Path:
    """拒绝把状态/输出/交付写进 ``data/v3``（含 V3 生产库本身）。"""
    target = _resolved(path)
    protected = _resolved(protected_root)
    if target == protected or is_within(target, protected):
        raise UnsafePathError(f'拒绝写入 V3 生产目录：{target}')
    return target


def assert_existing_file(path: str | Path, label: str) -> Path:
    target = _resolved(path)
    if not target.is_file():
        raise UnsafePathError(f'{label} 不存在：{target}')
    return target


def db_fingerprint(db_path: str | Path) -> dict[str, Any]:
    """记录 V3 库的大小/修改时间，用来证明本次运行没有改它（不哈希 600 MB）。"""
    path = Path(db_path)
    try:
        stat = path.stat()
    except OSError:
        return {'path': str(path), 'exists': False}
    return {'path': str(path), 'exists': True, 'size': stat.st_size,
            'mtime_ns': stat.st_mtime_ns}


def same_fingerprint(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    keys = ('exists', 'size', 'mtime_ns')
    return all(before.get(key) == after.get(key) for key in keys)


class BudgetTracker:
    """预检预留 + 实际成本累计；估算不是承诺，超支会如实体现在 ``spent`` 里。"""

    def __init__(self, limit_cny: float, estimate_cny: float,
                 spent_cny: float = 0.0) -> None:
        if float(limit_cny) < 0:
            raise ValueError(f'预算不能为负：{limit_cny!r}')
        if float(estimate_cny) < 0:
            raise ValueError(f'单条预留不能为负：{estimate_cny!r}')
        self.limit = float(limit_cny)
        self.estimate = float(estimate_cny)
        self.spent = float(spent_cny)

    def can_run(self) -> bool:
        return self.spent + self.estimate <= self.limit + 1e-9

    def charge(self, actual_cny: float | None) -> float:
        """记一次实际成本；成本未知（超时/崩溃）按预留计，宁可高估不低估。"""
        cost = self.estimate if actual_cny is None else float(actual_cny)
        if cost < 0:
            cost = 0.0
        self.spent += cost
        return cost

    def reserve(self) -> float:
        """dry-run 只在计划里预留，不产生任何真实动作。"""
        self.spent += self.estimate
        return self.estimate

    def remaining(self) -> float:
        return max(0.0, self.limit - self.spent)


def plan_actions(candidates: Sequence[Candidate], *, done: set[str],
                 budget: BudgetTracker) -> list[dict[str, Any]]:
    """dry-run 用的确定性计划：跳过已完成 → 预算是否够 → 运行。"""
    plan: list[dict[str, Any]] = []
    for candidate in candidates:
        if candidate.event_id in done:
            action = 'skip_done'
        elif not budget.can_run():
            action = 'stop_budget'
        else:
            action = 'run'
            budget.reserve()
        plan.append({'candidate': candidate, 'action': action})
    return plan


def _json_from_stdout(text: str) -> dict[str, Any]:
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
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _cost_from(payload: Mapping[str, Any]) -> float | None:
    provider = payload.get('provider')
    if not isinstance(provider, Mapping):
        return None
    cost = provider.get('estimated_cost_cny')
    return float(cost) if isinstance(cost, (int, float)) else None


def run_candidate(candidate: Candidate, *, out_dir: str | Path,
                  delivery_dir: str | Path, runner: str | Path = DEFAULT_RUNNER,
                  python: str = sys.executable, event_type: str = 'event',
                  planner: str = 'template', timeout: float = 600.0,
                  subprocess_timeout: float | None = None,
                  cwd: str | Path = ROOT) -> dict[str, Any]:
    """对一条候选调用 ``scripts/v4_e2e_run.py``；失败/超时都返回结构化结果，不抛异常。"""
    runner_path = Path(runner)
    out_dir = Path(out_dir)
    delivery_dir = Path(delivery_dir)
    if not runner_path.is_file():
        return {'status': 'failed', 'returncode': None, 'cost_cny': None,
                'elapsed_s': 0.0, 'manifest': None, 'delivery': None, 'facts': None,
                'error': f'runner 不存在：{runner_path}', 'stdout': '', 'stderr': ''}
    cmd = [str(python), '-X', 'utf8', str(runner_path),
           f'--title={candidate.title}', f'--urls={candidate.url}',
           f'--event-type={event_type}', f'--event-id={candidate.event_id}',
           f'--out={out_dir}', f'--delivery-dir={delivery_dir}',
           f'--planner={planner}', f'--timeout={float(timeout)}']
    outer_limit = (float(subprocess_timeout) if subprocess_timeout is not None
                   else float(timeout) + OUTER_TIMEOUT_GRACE)
    outer_limit = max(1.0, outer_limit)
    started = time.monotonic()
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True,
                              encoding='utf-8', errors='replace', timeout=outer_limit)
    except subprocess.TimeoutExpired:
        return {'status': 'timeout', 'returncode': None, 'cost_cny': None,
                'elapsed_s': round(time.monotonic() - started, 2), 'manifest': None,
                'delivery': None, 'facts': None,
                'error': f'子进程超时（{outer_limit:.0f}s）', 'stdout': '', 'stderr': ''}
    except OSError as exc:
        return {'status': 'failed', 'returncode': None, 'cost_cny': None,
                'elapsed_s': round(time.monotonic() - started, 2), 'manifest': None,
                'delivery': None, 'facts': None,
                'error': f'{type(exc).__name__}: {exc}', 'stdout': '', 'stderr': ''}
    elapsed = round(time.monotonic() - started, 2)
    payload = _json_from_stdout(proc.stdout)
    manifest_path = out_dir / candidate.event_id / 'e2e.json'
    manifest = _read_json(manifest_path) if manifest_path.is_file() else {}
    cost = _cost_from(manifest)
    if cost is None:
        cost = _cost_from(payload)
    delivery = manifest.get('delivery') if isinstance(manifest.get('delivery'), Mapping) else {}
    status = 'ok' if proc.returncode == 0 else 'failed'
    error = ''
    if status != 'ok':
        stderr_tail = (proc.stderr or '').strip()[-500:]
        error = stderr_tail or f'退出码 {proc.returncode}'
    return {
        'status': status,
        'returncode': proc.returncode,
        'cost_cny': cost,
        'elapsed_s': elapsed,
        'manifest': str(manifest_path) if manifest_path.is_file() else None,
        'delivery': delivery.get('status') or payload.get('delivery') or '',
        'facts': payload.get('facts') or '',
        'stdout': (proc.stdout or '')[-2000:],
        'stderr': (proc.stderr or '')[-1000:],
        'error': error,
        'command': cmd,
    }


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec='seconds')


def _describe_db(fingerprint: Mapping[str, Any]) -> str:
    if not fingerprint.get('exists'):
        return f"{fingerprint.get('path')}（不存在）"
    size = int(fingerprint.get('size') or 0)
    mtime = datetime.fromtimestamp(
        int(fingerprint.get('mtime_ns') or 0) / 1e9, TZ).isoformat(timespec='seconds')
    return f"{fingerprint.get('path')}（{size:,} 字节，mtime {mtime}）"


class _Printer:
    """--json 时人读信息全部压掉，只在最后输出一个 JSON 对象。"""

    def __init__(self, as_json: bool) -> None:
        self.as_json = as_json

    def __call__(self, *parts: Any) -> None:
        if not self.as_json:
            print(*parts)

    def warn(self, *parts: Any) -> None:
        print(*parts, file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='V4.31 接管 V3 历史资产（只读 V3，写 V4 状态；不删除 V3）')
    parser.add_argument('--db', default=str(DEFAULT_DB), help='V3 数据库（只读打开）')
    parser.add_argument('--limit', type=int, default=20, help='最多挑多少条候选')
    parser.add_argument('--topic-id', action='append', default=[],
                        help='只接管指定 V3 topic_id（可重复）')
    parser.add_argument('--since', default=None,
                        help='可选：只看 topic.last_seen_at >= since 的线索（ISO 时间）')
    parser.add_argument('--budget-cny', type=float, default=0.5,
                        help='本次运行的成本上限（估算，默认 ¥0.5）')
    parser.add_argument('--est-cost-cny', type=float, default=0.05,
                        help='每条候选的预检成本预留（默认 ¥0.05）')
    parser.add_argument('--timeout', type=float, default=600.0,
                        help='单条候选的内层研究超时（秒）')
    parser.add_argument('--event-type', default='event',
                        help='传给 V4 的事件类型：collab/patch/event/controversy/industry')
    parser.add_argument('--planner', choices=('template', 'auto', 'model'),
                        default='template',
                        help='V4 规划器；template 零模型调用（默认），model 会产生 token 成本')
    parser.add_argument('--state', default=str(DEFAULT_STATE),
                        help='接管状态文件（记录已迁移 event_id/时间/结果）')
    parser.add_argument('--out', default='data/v4/takeover/' +
                        datetime.now(TZ).strftime('%Y%m%d'),
                        help='V4 研究/运行清单输出根目录')
    parser.add_argument('--delivery-dir', default=str(DEFAULT_DELIVERY_DIR),
                        help='V4 交付包目录（与 V4 默认入口同一个）')
    parser.add_argument('--runner', default=str(DEFAULT_RUNNER),
                        help='每条候选调用的子进程入口（默认 scripts/v4_e2e_run.py）')
    parser.add_argument('--dry-run', action='store_true',
                        help='只打印计划：不联网、不建目录、不写状态')
    parser.add_argument('--resume', action='store_true',
                        help='跳过状态文件里 status=ok 的 event_id')
    parser.add_argument('--json', action='store_true', help='输出机器可读结果')
    return parser


def _validate_args(args: argparse.Namespace) -> tuple[Path, Path, Path, Path]:
    db_path = assert_existing_file(args.db, 'V3 数据库')
    state_path = assert_safe_write_path(args.state)
    out_dir = assert_safe_write_path(args.out)
    delivery_dir = assert_safe_write_path(args.delivery_dir)
    return db_path, state_path, out_dir, delivery_dir


def _header(emit: Any, args: argparse.Namespace, *, db: Path, state: Path,
            out_dir: Path, delivery_dir: Path, scan: CandidateScan,
            state_summary: Mapping[str, int], budget: BudgetTracker) -> None:
    mode = 'dry-run（不联网、不写文件）' if args.dry_run else '真实运行'
    emit(f'V4.31 V3 资产接管 · {mode}')
    emit(f'V3 数据库：{_describe_db(db_fingerprint(db))}；只读 mode=ro')
    emit(f'候选：{len(scan.candidates)} 条'
         f'（扫描 {scan.scanned} 条；坏数据 {scan.skipped_total} 条；'
         f'since 之外 {scan.outside_since} 条）')
    if scan.skip_counts():
        emit(f'坏数据分类：{scan.skip_counts()}')
    emit(f'预算：¥{budget.limit:.2f}，预留 ¥{budget.estimate:.2f}/条，'
         f'剩余 ¥{budget.remaining():.2f}')
    emit(f'状态文件：{state}（已迁移 {state_summary.get("done", 0)} 条，'
         f'记录 {state_summary.get("entries", 0)} 条）')
    emit(f'输出目录：{out_dir}')
    emit(f'交付目录：{delivery_dir}')
    if not args.resume and state_summary.get('done'):
        emit(f'注意：未加 --resume，状态文件里已完成的 '
             f'{state_summary["done"]} 条会重跑并覆盖结果。')


def _print_plan(emit: Any, plan: Sequence[Mapping[str, Any]]) -> None:
    marks = {'run': 'run ', 'skip_done': '跳过', 'stop_budget': '预算'}
    for index, item in enumerate(plan, 1):
        candidate = item['candidate']
        emit(f'[{index:02d}] {marks[item["action"]]} {candidate.event_id}  '
             f'{candidate.title}  {candidate.url}')
    counts = {'run': 0, 'skip_done': 0, 'stop_budget': 0}
    for item in plan:
        counts[item['action']] = counts.get(item['action'], 0) + 1
    emit(f'计划：运行 {counts["run"]} 条，跳过已完成 {counts["skip_done"]} 条，'
         f'预算守卫停止 {counts["stop_budget"]} 条。')


def _payload_for_scan(scan: CandidateScan) -> dict[str, Any]:
    return scan.as_dict()


def _write_manifest(out_dir: Path, payload: Mapping[str, Any]) -> Path:
    path = out_dir / 'takeover.json'
    atomic_write_json(path, dict(payload))
    return path


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    emit = _Printer(bool(args.json))
    if args.limit < 0:
        print(f'--limit 不能为负：{args.limit}', file=sys.stderr)
        return EXIT_CONFIG
    if args.budget_cny < 0 or args.est_cost_cny < 0:
        print('--budget-cny / --est-cost-cny 不能为负', file=sys.stderr)
        return EXIT_CONFIG
    if args.timeout <= 0:
        print(f'--timeout 必须为正数：{args.timeout}', file=sys.stderr)
        return EXIT_CONFIG
    try:
        db_path, state_path, out_dir, delivery_dir = _validate_args(args)
    except UnsafePathError as exc:
        print(f'拒绝运行：{exc}', file=sys.stderr)
        return EXIT_CONFIG
    runner = _resolved(args.runner)
    if not args.dry_run and not runner.is_file():
        print(f'拒绝运行：runner 不存在：{runner}', file=sys.stderr)
        return EXIT_CONFIG

    try:
        entries = load_entries(state_path)
        done = load_done(state_path) if args.resume else set()
    except StateError as exc:
        print(f'状态文件不可用：{exc}', file=sys.stderr)
        return EXIT_CONFIG

    try:
        scan = scan_candidates(db_path, limit=args.limit, since=args.since,
                           topic_ids=args.topic_id)
    except (BridgeError, ValueError) as exc:
        print(f'候选扫描失败：{exc}', file=sys.stderr)
        return EXIT_CONFIG

    budget = BudgetTracker(args.budget_cny, args.est_cost_cny)
    state_summary = {'entries': len(entries),
                     'done': sum(1 for entry in entries.values()
                                 if str(entry.get('status') or '') == 'ok')}
    _header(emit, args, db=db_path, state=state_path, out_dir=out_dir,
            delivery_dir=delivery_dir, scan=scan, state_summary=state_summary,
            budget=budget)
    if not scan.candidates:
        emit('没有可用候选：本次不运行任何研究（不改 V3，也不写状态）。')
        if args.json:
            print(json.dumps({'schema': SCHEMA, 'at': _now(), 'dry_run': bool(args.dry_run),
                              'database': str(db_path), 'budget': {
                                  'limit_cny': budget.limit,
                                  'estimate_cny': budget.estimate,
                                  'spent_cny': 0.0, 'stopped': False},
                              'scan': _payload_for_scan(scan), 'results': [],
                              'note': '没有可用候选'}, ensure_ascii=False, indent=2))
        return EXIT_OK

    if args.dry_run:
        plan = plan_actions(scan.candidates, done=done, budget=budget)
        _print_plan(emit, plan)
        emit(f'dry-run：预计成本 ¥{budget.spent:.2f} / 预算 ¥{budget.limit:.2f}；'
             f'未创建目录、未写状态、未调用任何模型或网络。')
        if args.json:
            print(json.dumps({
                'schema': SCHEMA, 'at': _now(), 'dry_run': True,
                'database': str(db_path), 'state': str(state_path),
                'out': str(out_dir), 'delivery_dir': str(delivery_dir),
                'budget': {'limit_cny': budget.limit,
                           'estimate_cny': budget.estimate,
                           'projected_cny': round(budget.spent, 4),
                           'stopped': any(item['action'] == 'stop_budget'
                                          for item in plan)},
                'scan': _payload_for_scan(scan),
                'plan': [{'event_id': item['candidate'].event_id,
                          'action': item['action'],
                          'title': item['candidate'].title,
                          'url': item['candidate'].url}
                         for item in plan],
                'note': 'dry-run：不联网、不建目录、不写状态',
            }, ensure_ascii=False, indent=2))
        return EXIT_OK

    db_before = db_fingerprint(db_path)
    results: list[dict[str, Any]] = []
    failures = 0
    timeouts = 0
    resumed = 0
    stopped = False
    stopped_ids: list[str] = []
    total = len(scan.candidates)
    for index, candidate in enumerate(scan.candidates, 1):
        if candidate.event_id in done:
            resumed += 1
            emit(f'[{index}/{total}] 跳过 {candidate.event_id}（--resume：已完成）')
            continue
        if not budget.can_run():
            stopped = True
            stopped_ids = [item.event_id for item in scan.candidates[index - 1:]]
            emit(f'[{index}/{total}] 预算守卫停止：剩余 {len(stopped_ids)} 条未运行'
                 f'（已花 ¥{budget.spent:.4f} / ¥{budget.limit:.2f}）')
            break
        outcome = run_candidate(
            candidate, out_dir=out_dir, delivery_dir=delivery_dir,
            runner=runner, python=sys.executable, event_type=args.event_type,
            planner=args.planner, timeout=args.timeout)
        cost = budget.charge(outcome.get('cost_cny'))
        result = {
            'event_id': candidate.event_id,
            'title': candidate.title,
            'url': candidate.url,
            'status': outcome['status'],
            'cost_cny': round(cost, 6),
            'elapsed_s': outcome.get('elapsed_s'),
            'delivery': outcome.get('delivery') or '',
            'facts': outcome.get('facts') or '',
            'returncode': outcome.get('returncode'),
            'manifest': outcome.get('manifest'),
            'error': outcome.get('error') or '',
        }
        results.append(result)
        record_entry(entries, candidate, status=outcome['status'],
                     cost_cny=cost, result=result,
                     error=outcome.get('error') or '')
        try:
            save_state(state_path, entries, database=str(db_path),
                       out_dir=str(out_dir))
        except OSError as exc:
            print(f'状态文件写入失败（已运行的结果在 takeover.json 里）：{exc}',
                  file=sys.stderr)
        if outcome['status'] == 'ok':
            emit(f'[{index}/{total}] 成功 {candidate.event_id}  '
                 f'事实 {result["facts"] or "-"}  交付 {result["delivery"] or "-"}  '
                 f'成本 ¥{cost:.4f}  → {result["manifest"]}')
        else:
            if outcome['status'] == 'timeout':
                timeouts += 1
            failures += 1
            emit(f'[{index}/{total}] 失败 {candidate.event_id}（{outcome["status"]}）'
                 f'  {result["error"][:160]}')

    db_after = db_fingerprint(db_path)
    db_unchanged = same_fingerprint(db_before, db_after)
    manifest = {
        'schema': SCHEMA,
        'at': _now(),
        'dry_run': False,
        'database': {'path': str(db_path), 'mode': 'ro',
                     'before': db_before, 'after': db_after,
                     'unchanged': db_unchanged},
        'state': str(state_path),
        'out': str(out_dir),
        'delivery_dir': str(delivery_dir),
        'runner': str(runner),
        'input': {'limit': args.limit, 'since': args.since,
                  'event_type': args.event_type, 'planner': args.planner,
                  'timeout': args.timeout},
        'budget': {'limit_cny': budget.limit,
                   'estimate_cny': budget.estimate,
                   'spent_cny': round(budget.spent, 6),
                   'stopped': stopped,
                   'stopped_event_ids': stopped_ids},
        'scan': _payload_for_scan(scan),
        'results': results,
        'summary': {'attempted': len(results),
                    'ok': sum(1 for item in results if item['status'] == 'ok'),
                    'failed': failures - timeouts, 'timeout': timeouts,
                    'stopped_budget': len(stopped_ids),
                    'skipped_done': resumed},
        'db_unchanged': db_unchanged,
        'note': ('接管 V3 历史资产：只读 V3、写 V4 状态与交付；失败原样记录；'
                 '预算为估算口径，不是账单。'),
    }
    try:
        manifest_path = _write_manifest(out_dir, manifest)
    except OSError as exc:
        print(f'无法写接管清单（状态文件已保存）：{exc}', file=sys.stderr)
        return EXIT_CONFIG

    emit('')
    emit(f'完成：成功 {manifest["summary"]["ok"]} 条，失败 '
         f'{manifest["summary"]["failed"]} 条，超时 {timeouts} 条，'
         f'预算停止 {len(stopped_ids)} 条，跳过已完成 '
         f'{manifest["summary"]["skipped_done"]} 条。')
    emit(f'累计估算成本 ¥{budget.spent:.4f} / 预算 ¥{budget.limit:.2f}。')
    emit('V3 数据库未被修改。' if db_unchanged
         else '警告：V3 数据库大小/修改时间发生变化，请立即核对！')
    emit(f'接管清单：{manifest_path}')
    emit(f'状态文件：{state_path}')
    if args.json:
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
    if failures:
        return EXIT_FAILED
    if stopped:
        return EXIT_BUDGET
    return EXIT_OK


if __name__ == '__main__':
    raise SystemExit(main())
