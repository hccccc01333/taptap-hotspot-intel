"""策略分层与稳健性验证：扩展到底在哪类事件有效、换个划分还成不成立。

用法::

    python -X utf8 scripts/research_strategy_strata.py \
        --manifest docs_local/evaluations/research-benchmark/manifest.json \
        --out docs_local/evaluations/research-strategy-strata-20261202

只读：不修改生产默认、不发布、不写 V3 表。
"""
from __future__ import annotations

import argparse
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
    StrategyConfig,
    robustness_report,
    stratified_report,
)

TZ = timezone(timedelta(hours=8))
DEFAULT_EVENT_TYPES = 'event,patch,collab,controversy'


def render_markdown(report: dict[str, Any]) -> str:
    strata = report['strata']
    robust = report['robustness']
    lines = ['# 策略分层与稳健性验证（学习层）', '',
             f"- 生成时间：{report['generated_at']}",
             f"- 清单摘要：`{report['manifest_digest']}`",
             f"- 基线：`{strata['baseline']['name']}`；候选：`{strata['candidate']['name']}`",
             '- 数据来源：冻结取证快照；**未重新访问站点、未调用模型、未发布**。',
             '', '## 分层：每类事件的覆盖差', '',
             '| 事件类型 | 基线 | 候选 | 覆盖差 | 事实差 | 判定 |',
             '| --- | --- | --- | --- | --- | --- |']
    for row in strata['rows']:
        compare = row['compare']
        lines.append(f"| {row['event_type']} | "
                     f"{compare['baseline_metrics']['mean_coverage_ratio']} | "
                     f"{compare['candidate_metrics']['mean_coverage_ratio']} | "
                     f"{compare['deltas']['mean_coverage_ratio']} | "
                     f"{compare['deltas']['facts_verified']} | {row['judge']['status']} |")
    summary = robust['summary']
    lines += ['', '## 稳健性：换 9 种划分重复实验', '',
              '| 指标 | 值 |', '| --- | --- |',
              f"| 实验次数 | {summary['runs']} |",
              f"| holdout 增益均值 | {summary['holdout_delta_mean']} |",
              f"| holdout 增益范围 | {summary['holdout_delta_min']} ~ {summary['holdout_delta_max']} |",
              f"| holdout 增益为正的次数 | {summary['holdout_positive']} / {summary['runs']} |",
              f"| 判定 promote 的次数 | {summary['promoted']} / {summary['runs']} |",
              '', '| salt | ratio | dev 差 | holdout 差 | holdout 事实差 | 判定 |',
              '| --- | --- | --- | --- | --- | --- |']
    for row in robust['runs']:
        lines.append(f"| {row['salt']} | {row['holdout_ratio']} | {row['dev_delta']} | "
                     f"{row['holdout_delta']} | {row['holdout_facts_delta']} | "
                     f"{row['status']} |")
    lines += ['', '## 口径', '',
              '- 单次 holdout 达标不算结论；只有分布整体为正才说明收益可能稳定；',
              '- 分层结果只说明「在哪类事件上观察到变化」，不是因果；',
              '- 结论只到学习层：不改生产默认、不发布、不宣称业务收益。']
    return '\n'.join(lines) + '\n'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='策略分层与稳健性验证（学习层）')
    parser.add_argument('--manifest', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--event-types', default=DEFAULT_EVENT_TYPES)
    args = parser.parse_args(argv)

    manifest = load_manifest(args.manifest)
    event_types = tuple(item.strip() for item in args.event_types.split(',')
                        if item.strip())
    baseline = StrategyConfig(name='baseline_no_expand', trim=True, expand=False)
    candidate = StrategyConfig(name='candidate_expand', trim=True, expand=True)
    strata = stratified_report(manifest, baseline=baseline, candidate=candidate,
                               event_types=event_types)
    robust = robustness_report(manifest, baseline=baseline, candidate=candidate,
                               event_types=event_types)
    report = {
        'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'manifest_digest': manifest.digest,
        'strata': strata,
        'robustness': robust,
        'note': '学习层验证：分层 + 多划分；不改生产默认、不发布',
    }
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out_dir / 'report.json', report)
    atomic_write_text(out_dir / 'README.md', render_markdown(report))
    print(f"分层结果见报告；holdout 增益 {robust['summary']['holdout_delta_min']} ~ "
          f"{robust['summary']['holdout_delta_max']}，为正 "
          f"{robust['summary']['holdout_positive']}/{robust['summary']['runs']}；"
          f"报告：{out_dir}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
