"""V4.08 策略实验入口：dev 选择、holdout 复测、预注册判定。

用法::

    python -X utf8 scripts/research_strategy_lab.py \
        --manifest docs_local/evaluations/research-benchmark/manifest.json \
        --out docs_local/evaluations/research-strategy-lab-20261202

只读：不修改生产默认、不发布、不写 V3 表。结论只到学习层。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402
from research.benchmark import load_manifest  # noqa: E402
from research.strategy_lab import (  # noqa: E402
    DEFAULT_RULES,
    StrategyConfig,
    run_experiment,
)

TZ = timezone(timedelta(hours=8))
DEFAULT_EVENT_TYPES = 'event,patch,collab,controversy'


def render_markdown(report: dict[str, Any]) -> str:
    dev = report['dev']
    hold = report['holdout']
    rules = report['rules']
    lines = ['# 策略对照实验（预注册，学习层）', '',
             f"- 生成时间：{report['generated_at']}",
             f"- 清单摘要：`{report['manifest_digest']}`",
             f"- 划分（salt `{report['split']['salt']}`）：dev "
             f"{len(report['split']['dev'])} 个 / holdout "
             f"{len(report['split']['holdout'])} 个",
             f"- 基线：`{report['baseline']['name']}`；候选：`{report['candidate']['name']}`",
             '- 数据来源：冻结取证快照；**未重新访问站点、未调用模型、未发布**。',
             '', '## 预注册规则', '',
             '| 规则 | 值 |', '| --- | --- |',
             f"| 平均覆盖率最小提升 | {rules['min_mean_gain']} |",
             f"| 事实数最小变化 | {rules['min_facts_delta']} |",
             f"| 失败数最大增加 | {rules['max_failure_increase']} |",
             '', '## 结果', '',
             '| 集合 | 基线覆盖 | 候选覆盖 | 覆盖差 | 事实差 | 判定 |',
             '| --- | --- | --- | --- | --- | --- |',
             f"| dev | {dev['compare']['baseline_metrics']['mean_coverage_ratio']} | "
             f"{dev['compare']['candidate_metrics']['mean_coverage_ratio']} | "
             f"{dev['compare']['deltas']['mean_coverage_ratio']} | "
             f"{dev['compare']['deltas']['facts_verified']} | {dev['judge']['status']} |",
             f"| holdout | {hold['compare']['baseline_metrics']['mean_coverage_ratio']} | "
             f"{hold['compare']['candidate_metrics']['mean_coverage_ratio']} | "
             f"{hold['compare']['deltas']['mean_coverage_ratio']} | "
             f"{hold['compare']['deltas']['facts_verified']} | {hold['judge']['status']} |",
             '', f"**最终判定**：`{report['status']}`", '',
             '## 口径', '',
             '- 判定只到学习层：不改生产默认、不发布、不宣称业务收益；',
             '- dev 与 holdout 都必须达标才算 `promote_candidate`；',
             '- 覆盖率是召回级，引文核验是确定性代理；',
             '- holdout 只有个位数样本时，结果只能算弱证据。']
    return '\n'.join(lines) + '\n'


def append_ledger(path: Path, entry: dict[str, Any]) -> None:
    payload: list[dict[str, Any]] = []
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding='utf-8'))
            if isinstance(loaded, list):
                payload = loaded
        except (OSError, ValueError):
            payload = []
    payload.append(entry)
    atomic_write_json(path, payload)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='策略对照实验（预注册、学习层）')
    parser.add_argument('--manifest', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--event-types', default=DEFAULT_EVENT_TYPES)
    parser.add_argument('--salt', default='v1')
    parser.add_argument('--holdout-ratio', type=float, default=0.34)
    parser.add_argument('--ledger', default='', help='可选：追加实验台账路径')
    args = parser.parse_args(argv)

    manifest = load_manifest(args.manifest)
    event_types = tuple(item.strip() for item in args.event_types.split(',')
                        if item.strip())
    baseline = StrategyConfig(name='baseline_no_expand', trim=True, expand=False,
                              note='内容驱动裁剪开、召回扩展关')
    candidate = StrategyConfig(name='candidate_expand', trim=True, expand=True,
                               note='内容驱动裁剪开、召回扩展开')
    report = run_experiment(manifest, baseline=baseline, candidate=candidate,
                            event_types=event_types, salt=args.salt,
                            holdout_ratio=args.holdout_ratio,
                            rules=dict(DEFAULT_RULES))
    report['generated_at'] = datetime.now(TZ).isoformat(timespec='seconds')

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out_dir / 'report.json', report)
    atomic_write_text(out_dir / 'README.md', render_markdown(report))
    if args.ledger:
        append_ledger(Path(args.ledger), {
            'at': report['generated_at'],
            'manifest_digest': report['manifest_digest'],
            'baseline': report['baseline'], 'candidate': report['candidate'],
            'status': report['status'],
            'dev_delta': report['dev']['compare']['deltas'],
            'holdout_delta': report['holdout']['compare']['deltas'],
        })
    print(f"dev 覆盖差 {report['dev']['compare']['deltas']['mean_coverage_ratio']}，"
          f"holdout 覆盖差 {report['holdout']['compare']['deltas']['mean_coverage_ratio']}，"
          f"判定 {report['status']}；报告：{out_dir}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
