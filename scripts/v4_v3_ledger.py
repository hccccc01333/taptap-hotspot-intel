"""V4.36 V3 游戏 topic 继承台账：把「继承了多少、剩下为什么没继承」落成文件。

读 V3 库（只读）+ 全部 takeover state，对**候选池里的每一个** V3 游戏 topic
输出一条状态，写：

- ``ledger.json``：机器可读的逐条台账（含判定依据、state 文件、坏数据记录）；
- ``report.md``：人读报告（口径、计数、逐条清单、边界）。

只读、不联网、不改 V3。用法::

    python -X utf8 scripts/v4_v3_ledger.py
    python -X utf8 scripts/v4_v3_ledger.py --json
    python -X utf8 scripts/v4_v3_ledger.py --pool ""      # 从库里枚举游戏渠道 topic
    python -X utf8 scripts/v4_v3_ledger.py --state a.json --state b.json

退出码：``0`` 正常（有 pending 也算正常，台账就是把 pending 列出来）；
``2`` 配置/输入不可用（库或候选池不存在、参数非法），不产生任何写入。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402
from migration.v3_ledger import (  # noqa: E402
    LEDGER_SCHEMA,
    STATUS_EXCLUDED_DUPLICATE,
    STATUS_EXCLUDED_UNSUPPORTED,
    STATUS_INHERITED,
    STATUS_LABELS,
    STATUS_PENDING,
    STATUSES,
    Ledger,
    LedgerError,
    build_ledger,
    read_pool_file,
)

TZ = timezone(timedelta(hours=8))
SCHEMA = LEDGER_SCHEMA

DEFAULT_DB = ROOT / 'data' / 'v3' / 'agent.sqlite3'
DEFAULT_POOL = ROOT / 'docs_local' / 'v3_game_candidates.json'
DEFAULT_OUT = ROOT / 'docs_local' / 'evaluations' / 'v4.36-v3-ledger'
DEFAULT_STATE_GLOB = 'docs_local/evaluations/v4.34-takeover-*/state.json'

EXIT_OK = 0
EXIT_CONFIG = 2

#: 控制台最多逐条打印多少条 pending；完整清单始终在 ledger.json 里。
PRINT_PENDING_LIMIT = 20
#: report.md 每张表最多列多少行（宽口径枚举时避免报告变成几万行）。
REPORT_TABLE_LIMIT = 200

#: 受保护的 V3 生产目录：台账产物绝不写进去。
PROTECTED_ROOT = ROOT / 'data' / 'v3'


def _resolved(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def assert_safe_out(path: str | Path) -> Path:
    """拒绝把台账写进 ``data/v3``（包含 V3 生产库本身）。"""
    target = _resolved(path)
    protected = _resolved(PROTECTED_ROOT)
    if target == protected or _is_within(target, protected):
        raise LedgerError(f'拒绝写入 V3 生产目录：{target}')
    return target


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec='seconds')


def db_fingerprint(db_path: str | Path) -> dict[str, Any]:
    """库的大小/修改时间：只读运行前后一致，才能说「没改 V3」。"""
    path = Path(db_path)
    try:
        stat = path.stat()
    except OSError:
        return {'path': str(path), 'exists': False}
    return {'path': str(path), 'exists': True, 'size': stat.st_size,
            'mtime_ns': stat.st_mtime_ns}


def same_fingerprint(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    return all(before.get(key) == after.get(key)
               for key in ('exists', 'size', 'mtime_ns'))


def discover_states(explicit: Sequence[str], *, root: Path = ROOT) -> list[Path]:
    """显式给的 state 优先；否则按既定目录通配，排序保证可复现。"""
    if explicit:
        return [Path(item) for item in explicit]
    return sorted(root.glob(DEFAULT_STATE_GLOB))


def _fmt_int(value: Any) -> str:
    return f'{int(value):,}'


def _md_cell(text: str, limit: int = 72) -> str:
    value = ' '.join(str(text or '').split())
    if len(value) > limit:
        value = value[:limit - 1] + '…'
    return value.replace('|', '\\|')


def _state_label(path_text: str) -> str:
    """``…/v4.34-takeover-batch3/state.json`` → ``v4.34-takeover-batch3/state.json``。"""
    path = Path(str(path_text or ''))
    if not str(path):
        return ''
    return f'{path.parent.name}/{path.name}' if path.parent.name else path.name


def _platform_counts(rows: Sequence[Any]) -> list[tuple[str, int]]:
    counts: dict[str, int] = {}
    for row in rows:
        platform = str(getattr(row, 'platform', '') or '-')
        counts[platform] = counts.get(platform, 0) + 1
    return sorted(counts.items(), key=lambda item: (-item[1], item[0]))


def _url_mismatches(ledger: Ledger) -> list[Any]:
    return [row for row in ledger.by_status(STATUS_INHERITED)
            if row.evidence.get('url_matches_state') is False]


def build_report(ledger: Ledger, *, db_before: Mapping[str, Any],
                 db_after: Mapping[str, Any], generated_at: str) -> str:
    counts = ledger.counts()
    unchanged = same_fingerprint(db_before, db_after)
    lines: list[str] = []
    add = lines.append

    add('# V4.36 V3 继承台账（自动生成）')
    add('')
    add(f'- 生成时间：{generated_at}')
    add(f'- V3 数据库：`{db_before.get("path")}`（只读 mode=ro，'
        f'{_fmt_int(db_before.get("size") or 0)} 字节）')
    add(f'- 运行前后 V3 库：{"未变化" if unchanged else "**已变化，需要核对**"}')
    pool_note = (f'`{ledger.pool_path or "-"}`（{ledger.pool_size} 条）'
                 if ledger.pool_size else '未指定候选池：按 game_only 从库里枚举')
    add(f'- 候选池：{pool_note}')
    read_states = [info for info in ledger.states if info.get('entries') or info.get('error')]
    add(f'- takeover state：{len(read_states)} 个文件，'
        f'{_fmt_int(sum(int(info.get("entries") or 0) for info in read_states))} 条 entries，'
        f'{_fmt_int(sum(int(info.get("ok") or 0) for info in read_states))} 条 ok')
    if ledger.errors:
        add(f'- 坏数据/异常记录：{len(ledger.errors)} 条（明细见 ledger.json `errors`）')
    add('')
    add('## 状态计数')
    add('')
    add('| 状态 | 含义 | 条数 |')
    add('| --- | --- | ---: |')
    for status in STATUSES:
        add(f'| `{status}` | {STATUS_LABELS.get(status, "")} | {counts.get(status, 0)} |')
    add(f'| **合计** | 候选池逐条 | **{counts.get("total", 0)}** |')
    add('')
    add('口径：一条候选只落一个状态。判定顺序是「已继承 → 视频页排除 → URL 重复排除 → 待处理」，'
        '所以计数相加等于候选池总数，不会同一行被算两次。')
    add('')
    if ledger.rows:
        add('| 状态 | 渠道分布 |')
        add('| --- | --- |')
        for status in STATUSES:
            rows = ledger.by_status(status)
            if not rows:
                add(f'| `{status}` | 0 条 |')
                continue
            spread = '、'.join(f'{name} {count}' for name, count in _platform_counts(rows))
            add(f'| `{status}` | {spread} |')
        add('')

    add(f'## 已继承（{counts.get(STATUS_INHERITED, 0)} 条）')
    add('')
    inherited = ledger.by_status(STATUS_INHERITED)
    if inherited:
        add('| topic_id | 标题 | 证据 | facts | state 文件 |')
        add('| --- | --- | --- | --- | --- |')
        for row in inherited[:REPORT_TABLE_LIMIT]:
            facts = row.evidence.get('state_facts') or '-'
            state = _state_label(str(row.evidence.get('state_path') or '')) or '-'
            add(f'| `{row.topic_id}` | {_md_cell(row.title)} | {_md_cell(row.url, 56)} | '
                f'{facts} | {state} |')
        if len(inherited) > REPORT_TABLE_LIMIT:
            add('')
            add(f'> 只列前 {REPORT_TABLE_LIMIT} 条，其余 {len(inherited) - REPORT_TABLE_LIMIT} 条见 '
                '`ledger.json`。')
    else:
        add('无。')
    add('')

    add(f'## 排除·不支持（{counts.get(STATUS_EXCLUDED_UNSUPPORTED, 0)} 条）')
    add('')
    unsupported = ledger.by_status(STATUS_EXCLUDED_UNSUPPORTED)
    if unsupported:
        add('| topic_id | 标题 | URL | V3 正文长度 | 原因 |')
        add('| --- | --- | --- | ---: | --- |')
        for row in unsupported[:REPORT_TABLE_LIMIT]:
            add(f'| `{row.topic_id}` | {_md_cell(row.title)} | {_md_cell(row.url, 56)} | '
                f'{int(row.evidence.get("body_len") or 0)} | '
                f'{_md_cell(row.evidence.get("detail", ""))} |')
        if len(unsupported) > REPORT_TABLE_LIMIT:
            add('')
            add(f'> 只列前 {REPORT_TABLE_LIMIT} 条，其余 {len(unsupported) - REPORT_TABLE_LIMIT} 条'
                '见 `ledger.json`。')
    else:
        add('无。')
    add('')

    add(f'## 排除·URL 重复（{counts.get(STATUS_EXCLUDED_DUPLICATE, 0)} 条）')
    add('')
    duplicates = ledger.by_status(STATUS_EXCLUDED_DUPLICATE)
    if duplicates:
        add('| topic_id | 标题 | URL | 与谁重复 |')
        add('| --- | --- | --- | --- |')
        for row in duplicates[:REPORT_TABLE_LIMIT]:
            add(f'| `{row.topic_id}` | {_md_cell(row.title)} | {_md_cell(row.url, 56)} | '
                f'{_md_cell(row.evidence.get("detail", ""))} |')
        if len(duplicates) > REPORT_TABLE_LIMIT:
            add('')
            add(f'> 只列前 {REPORT_TABLE_LIMIT} 条，其余 {len(duplicates) - REPORT_TABLE_LIMIT} 条'
                '见 `ledger.json`。')
    else:
        add('无。')
    add('')

    add(f'## 待处理 pending（{counts.get(STATUS_PENDING, 0)} 条）')
    add('')
    pending = ledger.pending()
    if pending:
        add('| topic_id | 标题 | URL | 平台 | 原因 |')
        add('| --- | --- | --- | --- | --- |')
        for row in pending[:REPORT_TABLE_LIMIT]:
            add(f'| `{row.topic_id}` | {_md_cell(row.title)} | {_md_cell(row.url, 56)} | '
                f'{_md_cell(row.platform, 20)} | {_md_cell(row.evidence.get("detail", ""))} |')
        if len(pending) > REPORT_TABLE_LIMIT:
            add('')
            add(f'> 只列前 {REPORT_TABLE_LIMIT} 条，其余 {len(pending) - REPORT_TABLE_LIMIT} 条见 '
                '`ledger.json`。')
    else:
        add('无：候选池里没有既没继承、又不是视频/重复的条目。')
    add('')

    mismatches = _url_mismatches(ledger)
    add('## 交叉核对')
    add('')
    add(f'- 已继承条目的「state 记录 URL」与「V3 代表证据 URL」不一致：{len(mismatches)} 条'
        f'（归一化后比较；不一致不影响继承结论，但说明 state 记的是另一条证据）')
    for row in mismatches[:REPORT_TABLE_LIMIT]:
        add(f'  - `{row.topic_id}`：state `{_md_cell(row.evidence.get("state_url", ""))}`；'
            f'V3 代表证据 `{_md_cell(row.url)}`')
    if len(mismatches) > REPORT_TABLE_LIMIT:
        add(f'  - … 其余 {len(mismatches) - REPORT_TABLE_LIMIT} 条见 `ledger.json`')
    add(f'- 候选池 topic 在 V3 快照里查不到：'
        f'{sum(1 for item in ledger.errors if item.get("kind") == "topic_missing")} 条')
    add(f'- 坏 state / 坏条目：'
        f'{sum(1 for item in ledger.errors if str(item.get("kind", "")).startswith("bad_"))} 条')
    add('')
    add('## 边界')
    add('')
    add('1. 台账只覆盖**候选池**里的 V3 游戏 topic，不是 V3 全库（3.2 万 topic / 9.4 万 evidence）'
        '的继承结论；池外的游戏 topic 仍是未审计状态。')
    add('2. `inherited` 只表示「V4 接管 state 里 status=ok」，**不等于**交付通过：'
        '接管产物仍是 `needs_review`，人工评审不在台账范围内。')
    add('3. `excluded_unsupported` 是**明确不接管**（视频页没有可取证的文章正文，V3 侧多为空正文'
        '或一句简介），不是失败，也不伪造事实；如果以后接入视频转写，这批要重新评估。')
    add('4. 视频/重复判定只看 URL 与证据类型，可复核但不做跳转解析；短链、登录墙等'
        '边界情况会落到 `pending`，由人确认。')
    add('5. 本轮只读 V3、只读 state、不联网；库的 size/mtime 前后一致是本机证据，'
        '不等价于全文件哈希。')
    add('')
    return '\n'.join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='V4.36 V3 游戏 topic 继承台账（只读 V3 + 本地 state，不联网）')
    parser.add_argument('--db', default=str(DEFAULT_DB), help='V3 数据库（只读打开）')
    parser.add_argument('--state', action='append', default=[],
                        help='takeover state 文件（可重复；默认自动发现 v4.34-takeover-*）')
    parser.add_argument('--pool', default=str(DEFAULT_POOL),
                        help='候选池 JSON；传空串表示不传池、按 game_only 从库里枚举')
    parser.add_argument('--out', default=str(DEFAULT_OUT), help='输出目录')
    parser.add_argument('--json', action='store_true', help='只输出一个 JSON 对象')
    return parser


def _print_summary(ledger: Ledger, *, db_before: Mapping[str, Any],
                   db_after: Mapping[str, Any], ledger_path: Path,
                   report_path: Path, generated_at: str) -> None:
    counts = ledger.counts()
    print(f'V4.36 V3 继承台账 · {generated_at}')
    print(f'V3 数据库：{db_before.get("path")}'
          f'（只读 mode=ro，{_fmt_int(db_before.get("size") or 0)} 字节；'
          f'运行后{"未变化" if same_fingerprint(db_before, db_after) else "已变化！"}）')
    if ledger.pool_size:
        print(f'候选池：{ledger.pool_path}（{ledger.pool_size} 条）')
    else:
        print('候选池：未指定（按 game_only 从库里枚举）')
    print('state：' + ('；'.join(
        f'{_state_label(str(info.get("path") or ""))} {info.get("entries", 0)} 条'
        f'/{info.get("ok", 0)} ok' for info in ledger.states if info.get('entries')) or '无'))
    print(f'状态计数：' + '，'.join(f'{status}={counts.get(status, 0)}' for status in STATUSES)
          + f'（合计 {counts.get("total", 0)}）')
    pending = ledger.pending()
    if pending:
        print(f'待处理 {len(pending)} 条：')
        for row in pending[:PRINT_PENDING_LIMIT]:
            print(f'  - {row.topic_id}  {row.title[:48]}  '
                  f'[{row.evidence.get("detail", "")}]')
        if len(pending) > PRINT_PENDING_LIMIT:
            print(f'  … 还有 {len(pending) - PRINT_PENDING_LIMIT} 条，完整清单见 ledger.json')
    else:
        print('待处理：无')
    if ledger.errors:
        print(f'坏数据/异常：{len(ledger.errors)} 条（明细见 ledger.json）')
    print(f'台账：{ledger_path}')
    print(f'报告：{report_path}')


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    db_path = Path(args.db)
    if not db_path.is_file():
        print(f'拒绝运行：V3 数据库不存在：{db_path}', file=sys.stderr)
        return EXIT_CONFIG

    pool: list[str] | None = None
    if args.pool:
        try:
            pool = read_pool_file(args.pool)
        except LedgerError as exc:
            print(f'拒绝运行：{exc}', file=sys.stderr)
            return EXIT_CONFIG
        if not pool:
            print(f'拒绝运行：候选池为空：{args.pool}', file=sys.stderr)
            return EXIT_CONFIG

    state_paths = discover_states(args.state)
    missing_states = [str(path) for path in state_paths if not Path(path).is_file()]
    if missing_states:
        print(f'拒绝运行：state 文件不存在：{", ".join(missing_states)}', file=sys.stderr)
        return EXIT_CONFIG
    try:
        out_dir = assert_safe_out(args.out)
    except LedgerError as exc:
        print(f'拒绝运行：{exc}', file=sys.stderr)
        return EXIT_CONFIG

    generated_at = _now()
    db_before = db_fingerprint(db_path)
    try:
        ledger = build_ledger(db_path, [str(path) for path in state_paths],
                              game_only=True, pool=pool)
    except LedgerError as exc:
        print(f'台账构建失败：{exc}', file=sys.stderr)
        return EXIT_CONFIG
    db_after = db_fingerprint(db_path)
    ledger.pool_path = str(args.pool) if pool is not None else ''
    ledger.generated_at = generated_at

    out_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = out_dir / 'ledger.json'
    report_path = out_dir / 'report.md'
    payload = ledger.as_dict()
    payload['database_readonly'] = {'before': dict(db_before), 'after': dict(db_after),
                                    'unchanged': same_fingerprint(db_before, db_after)}
    try:
        atomic_write_json(ledger_path, payload)
        atomic_write_text(report_path, build_report(
            ledger, db_before=db_before, db_after=db_after,
            generated_at=generated_at))
    except OSError as exc:
        print(f'写台账失败：{exc}', file=sys.stderr)
        return EXIT_CONFIG

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _print_summary(ledger, db_before=db_before, db_after=db_after,
                       ledger_path=ledger_path, report_path=report_path,
                       generated_at=generated_at)
    return EXIT_OK


if __name__ == '__main__':
    raise SystemExit(main())
