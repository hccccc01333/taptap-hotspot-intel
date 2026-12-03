"""影子运行隔离检查：跑一次完整研究流水线，验证生产路径零改动。

它回答 V4.09 迁移的第一个安全问题：

> V4 研究链路在运行时，会不会碰到 V3 生产文件、共享前端产物或发布索引？

做法：运行前对受保护路径做文件快照（大小 + mtime），把流水线输出全部导向临时目录，
再快照对比。任何 added / removed / changed 都会报出来；同时确认产物只落在允许目录。

它**不启动 V3 生产链路**，也不证明业务等价——只证明文件系统层面的隔离边界。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402

TZ = timezone(timedelta(hours=8))
SCHEMA = 'v4-shadow-check-v0.1'

#: 默认受保护路径：V3 生产、共享前端、发布产物与既有交付索引。
DEFAULT_GUARDS = ('data/v3', 'webapp', 'spatial/public', 'data/v4/deliveries')


def snapshot(root: Path) -> dict[str, dict[str, int]]:
    """记录目录下每个文件的大小与 mtime；目录不存在时返回空。"""
    result: dict[str, dict[str, int]] = {}
    if not root.is_dir():
        return result
    for path in sorted(root.rglob('*')):
        if path.is_file():
            stat = path.stat()
            result[str(path.relative_to(root))] = {
                'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}
    return result


def diff_snapshots(before: dict[str, dict[str, int]],
                   after: dict[str, dict[str, int]]) -> dict[str, list[str]]:
    added = sorted(set(after) - set(before))
    removed = sorted(set(before) - set(after))
    changed = sorted(name for name in before.keys() & after.keys()
                     if before[name] != after[name])
    return {'added': added, 'removed': removed, 'changed': changed}


def run_pipeline(evidence_dir: Path, out_dir: Path, delivery_dir: Path,
                 limit: int) -> int:
    spec = importlib.util.spec_from_file_location(
        'v4_research_pipeline', ROOT / 'scripts' / 'v4_research_pipeline.py')
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    argv = ['--evidence-dir', str(evidence_dir), '--out', str(out_dir)]
    if delivery_dir is not None:
        argv += ['--delivery-dir', str(delivery_dir)]
    if limit:
        argv += ['--limit', str(limit)]
    return module.main(argv)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='影子运行隔离检查（离线）')
    parser.add_argument('--evidence-dir', default='docs_local/evaluations')
    parser.add_argument('--out', required=True, help='检查报告输出目录')
    parser.add_argument('--limit', type=int, default=3, help='流水线处理事件数')
    parser.add_argument('--guards', default=','.join(DEFAULT_GUARDS),
                        help='逗号分隔的受保护相对路径')
    args = parser.parse_args(argv)

    guards = [Path(item.strip()) for item in args.guards.split(',') if item.strip()]
    evidence_dir = Path(args.evidence_dir)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    before = {str(path): snapshot(path) for path in guards}
    with tempfile.TemporaryDirectory() as tmp:
        pipeline_out = Path(tmp) / 'pipeline'
        delivery_dir = Path(tmp) / 'deliveries'
        exit_code = run_pipeline(evidence_dir, pipeline_out, delivery_dir, args.limit)
        produced = {
            'pipeline_files': sum(1 for path in pipeline_out.rglob('*') if path.is_file()),
            'delivery_files': sum(1 for path in delivery_dir.rglob('*') if path.is_file()),
        }
    after = {str(path): snapshot(path) for path in guards}

    diffs = {str(path): diff_snapshots(before[str(path)], after[str(path)])
             for path in guards}
    changed_total = sum(len(item['added']) + len(item['removed']) + len(item['changed'])
                        for item in diffs.values())
    report = {
        'schema': SCHEMA,
        'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'evidence_dir': str(evidence_dir),
        'guards': [str(path) for path in guards],
        'diffs': diffs,
        'pipeline_exit_code': exit_code,
        'produced': produced,
        'changed_total': changed_total,
        'isolation_ok': changed_total == 0,
        'note': '文件系统隔离检查：不启动 V3 生产链路，不证明业务等价；'
                '流水线输出全部导向临时目录，运行结束即清理',
    }
    atomic_write_json(out_dir / 'shadow-check.json', report)
    atomic_write_text(out_dir / 'README.md', render_markdown(report))
    print(f"受保护路径改动 {changed_total} 处；隔离"
          f"{'通过' if report['isolation_ok'] else '失败'}；"
          f"产物 {produced['pipeline_files']} + {produced['delivery_files']} 个文件")
    return 0 if report['isolation_ok'] and exit_code == 0 else 1


def render_markdown(report: dict[str, Any]) -> str:
    lines = ['# 影子运行隔离检查', '',
             f"- 生成时间：{report['generated_at']}",
             f"- 取证目录：`{report['evidence_dir']}`",
             f"- 流水线退出码：{report['pipeline_exit_code']}",
             f"- 产物：研究包 {report['produced']['pipeline_files']} 个文件、"
             f"交付包 {report['produced']['delivery_files']} 个文件（临时目录，已清理）",
             f"- 受保护路径改动合计：{report['changed_total']}",
             f"- 隔离结论：**{'通过' if report['isolation_ok'] else '失败'}**",
             '', '## 受保护路径快照对比', '',
             '| 路径 | 新增 | 删除 | 修改 |', '| --- | --- | --- | --- |']
    for path, item in report['diffs'].items():
        lines.append(f"| {path} | {len(item['added'])} | {len(item['removed'])} | "
                     f"{len(item['changed'])} |")
    lines += ['', '## 口径', '',
              '- 只证明文件系统层隔离：不启动 V3 生产链路，不证明业务等价或质量；',
              '- 流水线输出全部导向临时目录，运行结束即清理；',
              '- 本检查不修改任何受保护路径，也不发布。']
    return '\n'.join(lines) + '\n'


if __name__ == '__main__':
    raise SystemExit(main())
