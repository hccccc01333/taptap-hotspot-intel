"""必答设定对照：放宽必答后，覆盖率变化有多少来自「分母变小」。

用法::

    python -X utf8 scripts/research_required_eval.py \
        --manifest docs_local/evaluations/research-benchmark/manifest.json \
        --out docs_local/evaluations/research-required-policy-20261202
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
from research.benchmark import load_manifest, verify_case  # noqa: E402
from research.loop import ResearchRunner  # noqa: E402
from research.model import ResearchLead  # noqa: E402
from research.planner import plan_with_template  # noqa: E402
from research.replay import ReplayDriver, load_replay_event  # noqa: E402

TZ = timezone(timedelta(hours=8))
SCHEMA = 'research-required-policy-eval-v0.1'


def run_case(case: Any, event_type: str, relax: bool) -> dict[str, Any]:
    ok, reason = verify_case(case)
    if not ok:
        raise ValueError(f'{case.case_id} 校验失败: {reason}')
    event = load_replay_event(case.evidence_path)
    lead = ResearchLead(lead_id=f'lead_{case.event_id}', title=case.title or event.title,
                        event_type=event_type, source_urls=(case.url or event.url,),
                        observed_at=event.published_at)
    plan = plan_with_template(lead, relax_required=relax)
    raw_required = len([item for item in plan.questions if item.required])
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
    return {
        'case_id': case.case_id, 'event_type': event_type, 'relax': relax,
        'required_raw': raw_required, 'required': required, 'covered': covered,
        'coverage_ratio': round(covered / required, 3) if required else 0.0,
        'facts_verified': len(outcome.verified_facts),
        'unknowns': len(outcome.unknowns),
        'relaxed': [item['question_id'] for item in plan.trimmed],
    }


def render_markdown(report: dict[str, Any]) -> str:
    s = report['summary']
    lines = ['# 必答设定对照（放宽前 / 放宽后）', '',
             f"- 生成时间：{report['generated_at']}",
             f"- 清单摘要：`{report['manifest_digest']}`",
             f"- 运行：{s['runs']} 组（每组 baseline + relax）",
             '- 数据来源：冻结取证快照；**未重新访问站点、未调用模型**。',
             '', '## 汇总', '',
             '| 指标 | baseline | relax | 差 |', '| --- | --- | --- | --- |',
             f"| 必答问题总数 | {s['baseline_required']} | {s['relax_required']} | "
             f"{s['relax_required'] - s['baseline_required']} |",
             f"| 已覆盖 | {s['baseline_covered']} | {s['relax_covered']} | "
             f"{s['relax_covered'] - s['baseline_covered']} |",
             f"| 平均覆盖率 | {s['baseline_ratio']} | {s['relax_ratio']} | "
             f"{round(s['relax_ratio'] - s['baseline_ratio'], 3)} |",
             f"| 核验事实 | {s['baseline_facts']} | {s['relax_facts']} | "
             f"{s['relax_facts'] - s['baseline_facts']} |",
             '', '## 按事件类型', '',
             '| 事件类型 | baseline 覆盖 | relax 覆盖 | 分母变化 | 覆盖率变化 |',
             '| --- | --- | --- | --- | --- |']
    for row in report['by_event_type']:
        lines.append(f"| {row['event_type']} | {row['baseline_ratio']} | "
                     f"{row['relax_ratio']} | {row['required_delta']} | "
                     f"{row['ratio_delta']} |")
    lines += ['', '## 口径（重要）', '',
              '- 放宽必答会让分母变小，覆盖率上升**部分来自分母变化**，不是覆盖了更多内容；',
              '- 事实数如果不变，说明放宽只是不再把「常缺信息」算作失败；',
              '- 不改生产默认；是否采用需要更大样本验证。']
    return '\n'.join(lines) + '\n'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='必答设定对照（离线）')
    parser.add_argument('--manifest', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--event-types', default='event,patch,collab,controversy')
    args = parser.parse_args(argv)

    manifest = load_manifest(args.manifest)
    event_types = tuple(item.strip() for item in args.event_types.split(',')
                        if item.strip())
    rows: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    for case in manifest.cases:
        for event_type in event_types:
            try:
                rows.append({'case': case.case_id, 'event_type': event_type,
                             'baseline': run_case(case, event_type, False),
                             'relax': run_case(case, event_type, True)})
            except ValueError as exc:
                failures.append({'case_id': case.case_id,
                                 'event_type': event_type, 'error': str(exc)})
    if not rows:
        print('没有可运行的样本', file=sys.stderr)
        return 2

    def total(key: str) -> int:
        return sum(row['baseline'][key] for row in rows)

    def rel_total(key: str) -> int:
        return sum(row['relax'][key] for row in rows)

    baseline_required, relax_required = total('required'), rel_total('required')
    baseline_covered, relax_covered = total('covered'), rel_total('covered')
    summary = {
        'runs': len(rows),
        'baseline_required': baseline_required, 'relax_required': relax_required,
        'baseline_covered': baseline_covered, 'relax_covered': relax_covered,
        'baseline_ratio': round(baseline_covered / baseline_required, 3) if baseline_required else 0.0,
        'relax_ratio': round(relax_covered / relax_required, 3) if relax_required else 0.0,
        'baseline_facts': total('facts_verified'),
        'relax_facts': rel_total('facts_verified'),
    }
    by_type: list[dict[str, Any]] = []
    for event_type in event_types:
        subset = [row for row in rows if row['event_type'] == event_type]
        b_req = sum(row['baseline']['required'] for row in subset)
        r_req = sum(row['relax']['required'] for row in subset)
        b_cov = sum(row['baseline']['covered'] for row in subset)
        r_cov = sum(row['relax']['covered'] for row in subset)
        by_type.append({
            'event_type': event_type,
            'baseline_ratio': round(b_cov / b_req, 3) if b_req else 0.0,
            'relax_ratio': round(r_cov / r_req, 3) if r_req else 0.0,
            'required_delta': r_req - b_req,
            'ratio_delta': round((r_cov / r_req if r_req else 0)
                                 - (b_cov / b_req if b_req else 0), 3),
        })

    report = {
        'schema': SCHEMA,
        'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'manifest_digest': manifest.digest,
        'summary': summary,
        'by_event_type': by_type,
        'runs': rows,
        'failures': failures,
        'note': '必答设定对照：覆盖率变化部分来自分母变化；事实数不变说明只是不再把'
                '常缺信息算作失败；不改生产默认',
    }
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out_dir / 'report.json', report)
    atomic_write_text(out_dir / 'README.md', render_markdown(report))
    print(f"必答 {baseline_required} → {relax_required}，覆盖 {baseline_covered} → "
          f"{relax_covered}，事实 {summary['baseline_facts']} → "
          f"{summary['relax_facts']}；报告：{out_dir}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
