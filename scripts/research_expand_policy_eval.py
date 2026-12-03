"""召回扩展策略对照：none / all / tuned 在冻结基准上的表现。

验证 ``tuned`` 是否「只在有正收益的事件类型上扩展、且不损失其它类型」：
- event / patch / collab：tuned 应与 all 一致；
- controversy：tuned 应与 none 一致（争议类扩展收益未达阈值）。

用法::

    python -X utf8 scripts/research_expand_policy_eval.py \
        --manifest docs_local/evaluations/research-benchmark/manifest.json \
        --out docs_local/evaluations/research-expand-policy-20261202
"""
from __future__ import annotations

import argparse
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from acquisition.model import Budget  # noqa: E402
from acquisition.store import AcquisitionStore  # noqa: E402
from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402
from research.benchmark import BenchmarkCase, load_manifest, verify_case  # noqa: E402
from research.loop import ResearchRunner  # noqa: E402
from research.model import ResearchLead, normalize_text  # noqa: E402
from research.planner import plan_with_template  # noqa: E402
from research.replay import ReplayDriver, load_replay_event  # noqa: E402

TZ = timezone(timedelta(hours=8))
SCHEMA = 'research-expand-policy-eval-v0.1'
POLICIES = ('none', 'all', 'tuned')


def run_policy(case: BenchmarkCase, event_type: str, policy: str) -> dict[str, Any]:
    ok, reason = verify_case(case)
    if not ok:
        raise ValueError(f'{case.case_id} 校验失败: {reason}')
    event = load_replay_event(case.evidence_path)
    lead = ResearchLead(lead_id=f'lead_{case.event_id}', title=case.title or event.title,
                        event_type=event_type, source_urls=(case.url or event.url,),
                        observed_at=event.published_at)
    expand = policy != 'none'
    plan = plan_with_template(lead, expand=expand, expand_policy=policy)
    with tempfile.TemporaryDirectory() as tmp:
        store = AcquisitionStore(Path(tmp) / 'store.sqlite3')
        try:
            runner = ResearchRunner(
                driver_factory=lambda source: ReplayDriver(event), store=store,
                budgets=Budget(max_units=24, max_captures=8, max_ocr_calls=8,
                               max_vlm_calls=0, max_steps=30))
            outcome = runner.run(plan)
        finally:
            store.close()
    covered, required = outcome.coverage()
    body = normalize_text(event.body)
    return {
        'case_id': case.case_id, 'event_type': event_type, 'policy': policy,
        'covered': covered, 'required': required,
        'coverage_ratio': round(covered / required, 3) if required else 0.0,
        'facts_verified': len(outcome.verified_facts),
        'quotes_in_body': sum(1 for fact in outcome.facts
                              if normalize_text(fact.quote) in body),
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines = ['# 召回扩展策略对照（none / all / tuned，冻结基准）', '',
             f"- 生成时间：{report['generated_at']}",
             f"- 清单摘要：`{report['manifest_digest']}`",
             f"- 样本：{report['cases']}；事件类型：{', '.join(report['event_types'])}",
             '- 数据来源：冻结取证快照；**未重新访问站点、未调用模型、未发布**。',
             '', '## 按事件类型的平均覆盖', '',
             '| 事件类型 | none | all | tuned | tuned−all | tuned−none |',
             '| --- | --- | --- | --- | --- | --- |']
    for row in report['by_event_type']:
        lines.append(f"| {row['event_type']} | {row['none']} | {row['all']} | "
                     f"{row['tuned']} | {row['tuned_minus_all']} | "
                     f"{row['tuned_minus_none']} |")
    summary = report['summary']
    lines += ['', '## 汇总', '',
              '| 指标 | 值 |', '| --- | --- |',
              f"| 运行数 | {summary['runs']} |",
              f"| tuned 与 all 一致的运行 | {summary['tuned_equals_all']} / {summary['runs']} |",
              f"| tuned 与 none 一致的运行 | {summary['tuned_equals_none']} / {summary['runs']} |",
              f"| tuned 总覆盖 | {summary['tuned_total']} |",
              f"| all 总覆盖 | {summary['all_total']} |",
              '', '## 口径', '',
              '- tuned 只表示「按现有分层证据限定扩展」，不是提升；',
              '- 样本小，结论只能说明配置行为符合预期，不声明质量提升；',
              '- 不改生产默认、不发布。']
    return '\n'.join(lines) + '\n'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='扩展策略对照（none/all/tuned）')
    parser.add_argument('--manifest', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--event-types', default='event,patch,collab,controversy')
    args = parser.parse_args(argv)

    manifest = load_manifest(args.manifest)
    event_types = tuple(item.strip() for item in args.event_types.split(',')
                        if item.strip())
    runs: list[dict[str, Any]] = []
    for case in manifest.cases:
        for event_type in event_types:
            for policy in POLICIES:
                runs.append(run_policy(case, event_type, policy))

    by_type: list[dict[str, Any]] = []
    for event_type in event_types:
        subset = [row for row in runs if row['event_type'] == event_type]
        means = {policy: round(sum(row['coverage_ratio'] for row in subset
                                   if row['policy'] == policy)
                               / max(1, len([1 for row in subset
                                             if row['policy'] == policy])), 3)
                 for policy in POLICIES}
        by_type.append({'event_type': event_type, **means,
                        'tuned_minus_all': round(means['tuned'] - means['all'], 3),
                        'tuned_minus_none': round(means['tuned'] - means['none'], 3)})

    def total(policy: str) -> int:
        return sum(row['covered'] for row in runs if row['policy'] == policy)

    tuned_equals_all = sum(
        1 for case in manifest.cases for event_type in event_types
        if _ratio(runs, case.case_id, event_type, 'tuned')
        == _ratio(runs, case.case_id, event_type, 'all'))
    tuned_equals_none = sum(
        1 for case in manifest.cases for event_type in event_types
        if _ratio(runs, case.case_id, event_type, 'tuned')
        == _ratio(runs, case.case_id, event_type, 'none'))
    report = {
        'schema': SCHEMA,
        'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'manifest_digest': manifest.digest,
        'cases': len(manifest.cases), 'event_types': list(event_types),
        'by_event_type': by_type,
        'summary': {'runs': len(manifest.cases) * len(event_types),
                    'tuned_equals_all': tuned_equals_all,
                    'tuned_equals_none': tuned_equals_none,
                    'tuned_total': total('tuned'), 'all_total': total('all')},
        'runs': runs,
        'note': '策略配置对照：验证 tuned 的限定行为，不声明质量提升；'
                '未重新访问站点、未调用模型',
    }
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out_dir / 'report.json', report)
    atomic_write_text(out_dir / 'README.md', render_markdown(report))
    print(f"运行 {report['summary']['runs']} 次；tuned 总覆盖 {total('tuned')}，"
          f"all {total('all')}；报告：{out_dir}")
    return 0


def _ratio(runs: Sequence[dict[str, Any]], case_id: str, event_type: str,
           policy: str) -> float:
    for row in runs:
        if (row['case_id'] == case_id and row['event_type'] == event_type
                and row['policy'] == policy):
            return row['coverage_ratio']
    return -1.0


if __name__ == '__main__':
    raise SystemExit(main())
