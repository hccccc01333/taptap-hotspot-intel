"""V4.39 旧链路冻结状态：只读核对，必要时安全执行。

    # 只读核对（默认）：打印 10 条链路状态，写 docs_local/evaluations/v4.39-legacy-status/status.json
    python -X utf8 scripts/v4_legacy_status.py

    # 机器可读输出
    python -X utf8 scripts/v4_legacy_status.py --json

    # 安全执行白名单动作（disable_scheduler / freeze_v3_writes）；--dry-run 只预览
    python -X utf8 scripts/v4_legacy_status.py --apply-safe --dry-run
    python -X utf8 scripts/v4_legacy_status.py --apply-safe

本脚本不会删除文件、不会修改 V3 数据库、不会持久化系统环境变量。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from migration.legacy_freeze import (  # noqa: E402
    DEFAULT_PLAN,
    DEFAULT_STATUS_FILE,
    DEFAULT_V3_DB,
    FreezeError,
    apply_safe_freezes,
    check_status,
    read_plan,
)

_STATUS_LABELS = {
    'satisfied': '已达成',
    'safe_to_apply': '可安全执行',
    'manual_review': '需人工确认',
    'no_safe_action': '无可自动执行',
}


def _configure_stdout() -> None:
    try:
        sys.stdout.reconfigure(encoding='utf-8')  # type: ignore[attr-defined]
    except (AttributeError, ValueError):  # pragma: no cover - 非 tty/旧环境
        pass


def _display_width(text: str) -> int:
    return sum(2 if ord(char) > 0x2E80 else 1 for char in text)


def _pad(text: str, width: int) -> str:
    return text + ' ' * max(0, width - _display_width(text))


def _print_report(status: dict[str, Any], execution: dict[str, Any] | None,
                  status_file: Path) -> None:
    checks = status['checks']
    print(f'V4.39 旧链路冻结状态  {status["checked_at"]}')
    print(f'计划：{status["plan"]["path"]}（{status["plan"]["count"]} 条链路）')
    print('')
    print('安全检查')
    for key, label in (('v3_task', 'V3 调度'), ('v4_task', 'V4 调度')):
        item = checks[key]
        mark = 'OK' if item['ok'] else '异常'
        print(f'  {label:8s} {item["name"]:20s} 当前 {item["state"]:9s} '
              f'期望 {item["expected"]:9s} {mark}')
    db = checks['v3_db']
    if db['unchanged']:
        live = db['live']
        print(f'  {"V3 库":8s} {db["path"]}')
        print(f'           size={live["size"]} mtime={live["mtime"]} '
              f'sha256={(live["sha256"] or "")[:16]}… 未变')
    else:
        print(f'  {"V3 库":8s} {db["path"]} 与基线不一致：{db["mismatches"]}')
    flag = checks['v3_delivery_frozen']
    print(f'  {"写权开关":8s} {flag["env_var"]}={"<未设置>" if flag["value"] is None else flag["value"]}'
          f'  enabled={flag["enabled"]}')
    print('')
    print('链路状态')
    for chain in status['chains']:
        status_text = f'{chain["status"]}（{_STATUS_LABELS.get(chain["status"], chain["status"])}）'
        print(f'  {_pad(chain["id"], 4)} {_pad(chain["capability"], 12)} '
              f'{_pad(status_text, 22)} {chain["disposition"]}')
    summary = status['summary']
    print('')
    print(f'汇总：共 {summary["total"]} 条 | 已达成 {summary["satisfied"]} | '
          f'可安全执行 {summary["safe_to_apply"]} | 需人工确认 {summary["manual_review"]} | '
          f'无可自动执行 {summary["no_safe_action"]}')
    print(f'安全检查 gate_ok={status["gate_ok"]}'
          + (f' blocked_by={status["blocked_by"]}' if status['blocked_by'] else ''))
    if execution is not None:
        print('')
        print(f'安全执行（dry_run={execution["dry_run"]}）')
        for item in execution['results']:
            print(f'  {item["action"]:18s} {item["result"]:20s} {item["detail"]}')
            instructions = item.get('instructions')
            if isinstance(instructions, dict):
                print(f'    启用：{instructions["session_powershell"]}'
                      f'   （当前会话生效，不持久化）')
                print(f'    验证：{instructions["verify"]}')
                print(f'    回滚：{instructions["rollback"]}')
        print(f'  已执行：{execution["applied"] or "无"} | 阻断：{execution["blocked"] or "无"}')
        guarantees = execution['guarantees']
        print(f'  保证：files_deleted={guarantees["files_deleted"]} '
              f'database_modified={guarantees["database_modified"]} '
              f'env_var_persisted={guarantees["env_var_persisted"]}')
    print('')
    print(f'状态文件：{status_file}')


def main(argv: Sequence[str] | None = None) -> int:
    _configure_stdout()
    parser = argparse.ArgumentParser(description='V4.39 旧链路冻结状态核对/安全执行')
    parser.add_argument('--json', action='store_true', help='只输出 JSON')
    parser.add_argument('--apply-safe', action='store_true',
                        help='执行白名单动作（disable_scheduler / freeze_v3_writes）')
    parser.add_argument('--dry-run', action='store_true', help='只预览，不实际执行')
    parser.add_argument('--plan', default=str(DEFAULT_PLAN), help='冻结计划路径')
    parser.add_argument('--db', default=str(DEFAULT_V3_DB), help='V3 库路径（只读指纹）')
    parser.add_argument('--out', default=str(DEFAULT_STATUS_FILE), help='status.json 输出路径')
    parser.add_argument('--no-hash', action='store_true', help='跳过 sha256（慢，默认计算）')
    args = parser.parse_args(argv)

    status_file = Path(args.out)
    if not status_file.is_absolute():
        status_file = ROOT / status_file

    try:
        plan = read_plan(args.plan, root=ROOT)
        status = check_status(plan, root=ROOT, db_path=args.db,
                              hash_db=not args.no_hash)
        execution: dict[str, Any] | None = None
        if args.apply_safe or args.dry_run:
            execution = apply_safe_freezes(
                plan, root=ROOT, db_path=args.db,
                hash_db=not args.no_hash,
                dry_run=bool(args.dry_run or not args.apply_safe))
            status['execution'] = {
                'applied_at': execution['applied_at'],
                'dry_run': execution['dry_run'],
                'applied': execution['applied'],
                'blocked': execution['blocked'],
                'results': execution['results'],
                'guarantees': execution['guarantees'],
            }
            if execution.get('status_after'):
                status['status_after'] = {
                    'gate_ok': execution['status_after']['gate_ok'],
                    'summary': execution['status_after']['summary'],
                }
        status['paths'] = {'plan': str(Path(plan['path'])),
                           'status_file': str(status_file),
                           'v3_db': args.db}

        status_file.parent.mkdir(parents=True, exist_ok=True)
        status_file.write_text(
            json.dumps(status, ensure_ascii=False, indent=2) + '\n',
            encoding='utf-8')
    except FreezeError as exc:
        print(f'核对失败：{exc}', file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(status, ensure_ascii=False, indent=2))
    else:
        _print_report(status, execution, status_file)
    return 0 if status['gate_ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
