"""模板问题失败归因报告：未覆盖到底是「正文没有」还是「召回没接住」。

用法::

    python -X utf8 scripts/research_template_audit.py \
        --manifest docs_local/evaluations/research-benchmark/manifest.json \
        --out docs_local/evaluations/research-template-audit-20261202
"""
from __future__ import annotations

import argparse
import sys
import tempfile
from collections import Counter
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
from research.template_audit import (  # noqa: E402
    AuditFinding,
    audit_outcome,
    recommendations,
    summarize,
)

TZ = timezone(timedelta(hours=8))
SCHEMA = 'research-template-audit-report-v0.1'


def run_case(case: Any, event_type: str) -> tuple[Any, list[AuditFinding]]:
    ok, reason = verify_case(case)
    if not ok:
        raise ValueError(f'{case.case_id} 校验失败: {reason}')
    event = load_replay_event(case.evidence_path)
    lead = ResearchLead(lead_id=f'lead_{case.event_id}', title=case.title or event.title,
                        event_type=event_type, source_urls=(case.url or event.url,),
                        observed_at=event.published_at)
    plan = plan_with_template(lead)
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
    return outcome, audit_outcome(outcome, event.body)


def render_markdown(report: dict[str, Any]) -> str:
    lines = ['# 模板问题失败归因（事后启发式）', '',
             f"- 生成时间：{report['generated_at']}",
             f"- 清单摘要：`{report['manifest_digest']}`",
             f"- 运行：{report['runs']}；未覆盖问题：{report['findings_total']}",
             '- 数据来源：冻结取证快照；**未重新访问站点、未调用模型**。',
             '', '## 按问题的归因', '',
             '| 问题 | 未覆盖次数 | 有相关句未召回 | 正文无相关内容 | 建议 |',
             '| --- | --- | --- | --- | --- |']
    for row in report['recommendations']:
        lines.append(f"| {row['question_id']} | {row['total']} | {row['recall_miss']} | "
                     f"{row['no_content']} | {row['action']} |")
    lines += ['', '## 归因分布', '']
    for kind, count in report['kind_counts'].items():
        lines.append(f"- {kind}: {count}")
    lines += ['', '## 口径', '',
              '- 这是事后启发式：候选句不等于回答了问题；',
              '- `recall_miss` 提示召回规则可能过严，`no_content` 提示模板该降必答或标 N/A；',
              '- 建议不自动改模板；任何改动都需要在冻结基准上重新对照。']
    return '\n'.join(lines) + '\n'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='模板问题失败归因（离线）')
    parser.add_argument('--manifest', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--event-types', default='event,patch,collab,controversy')
    args = parser.parse_args(argv)

    manifest = load_manifest(args.manifest)
    event_types = tuple(item.strip() for item in args.event_types.split(',')
                        if item.strip())
    findings: list[AuditFinding] = []
    runs = 0
    failures: list[dict[str, str]] = []
    for case in manifest.cases:
        for event_type in event_types:
            try:
                _, case_findings = run_case(case, event_type)
            except ValueError as exc:
                failures.append({'case_id': case.case_id, 'event_type': event_type,
                                 'error': str(exc)})
                continue
            runs += 1
            findings.extend(case_findings)
    summary = summarize(findings)
    kind_counts = Counter(item.kind for item in findings)
    report = {
        'schema': SCHEMA,
        'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'manifest_digest': manifest.digest,
        'runs': runs,
        'findings_total': len(findings),
        'kind_counts': dict(kind_counts),
        'summary': summary,
        'recommendations': recommendations(summary),
        'findings': [item.as_dict() for item in findings],
        'failures': failures,
        'note': '事后启发式归因：只用于改进模板，不改变研究结论、不自动改模板',
    }
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out_dir / 'report.json', report)
    atomic_write_text(out_dir / 'README.md', render_markdown(report))
    top = report['recommendations'][:3]
    print(f"运行 {runs}，未覆盖 {len(findings)}；归因 {dict(kind_counts)}；"
          f"Top 建议：{', '.join(row['question_id'] for row in top)}；报告：{out_dir}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
