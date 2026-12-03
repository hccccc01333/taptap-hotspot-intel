"""事实生命周期对比：同一事件两个真实版本，旧引文是否仍可见。

用法::

    python -X utf8 scripts/research_lifecycle_eval.py \
        --old <旧版本 evidence.json> --new <新版本 evidence.json> \
        --event-type event --out docs_local/evaluations/research-lifecycle-xxx

只读：用旧版本回放跑研究循环得到旧事实，再把每条旧事实的引文拿到新版本正文里
做逐字存续检查。**不重新访问站点、不调用模型、不删除历史事实。**
"""
from __future__ import annotations

import argparse
import json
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
from research.lifecycle import compare_versions  # noqa: E402
from research.loop import ResearchRunner  # noqa: E402
from research.model import ResearchLead  # noqa: E402
from research.planner import plan_with_template  # noqa: E402
from research.replay import ReplayDriver, load_replay_event  # noqa: E402

TZ = timezone(timedelta(hours=8))
SCHEMA = 'research-lifecycle-eval-v0.1'


def run_old(old_path: Path, event_type: str) -> tuple[Any, Any]:
    event = load_replay_event(old_path)
    lead = ResearchLead(lead_id=f'lead_{event.event_id}', title=event.title,
                        event_type=event_type, source_urls=(event.url,),
                        observed_at=event.published_at)
    plan = plan_with_template(lead)
    with tempfile.TemporaryDirectory() as tmp:
        store = AcquisitionStore(Path(tmp) / 'store.sqlite3')
        try:
            runner = ResearchRunner(
                driver_factory=lambda source: ReplayDriver(event), store=store,
                budgets=Budget(max_units=24, max_captures=8, max_ocr_calls=8,
                               max_vlm_calls=0, max_steps=30))
            outcome = runner.run(plan, state_path=Path(tmp) / 'state.json')
        finally:
            store.close()
    return event, outcome


def render_markdown(report: dict[str, Any]) -> str:
    lines = ['# 事实生命周期对比（真实版本，离线）', '',
             f"- 生成时间：{report['generated_at']}",
             f"- 事件：{report['event_id']}",
             f"- 旧版本：`{report['old']['path']}`（{report['old']['body_chars']} 字）",
             f"- 新版本：`{report['new']['path']}`（{report['new']['body_chars']} 字）",
             f"- 版本是否变化：{'是' if report['lifecycle']['version_changed'] else '否'}",
             '', '## 汇总', '',
             '| 指标 | 值 |', '| --- | --- |',
             f"| 旧事实总数 | {report['facts_total']} |",
             f"| 新版本仍可见（present） | {report['present_count']} |",
             f"| 新版本不可见（stale 候选） | {report['stale_count']} |",
             '', '## stale 候选（旧引文在新版本正文中不可见）', '']
    if report['lifecycle']['stale']:
        lines += ['| 问题 | 引文 |', '| --- | --- |']
        for item in report['lifecycle']['stale']:
            quote = item['quote'].replace('|', '\\|')[:120]
            lines.append(f"| {item['question_id']} | {quote} |")
    else:
        lines.append('无。')
    lines += ['', '## 口径', '',
              '- stale 只表示旧引文在新版本正文不可见，不表示旧版本说错了；',
              '- 不删除历史事实，也不裁决哪个版本正确；',
              '- 正文来自既有真实取证快照，未重新访问站点；',
              '- 本报告没有对照实验，不比较策略优劣。']
    return '\n'.join(lines) + '\n'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='事实生命周期对比（离线、只读）')
    parser.add_argument('--old', required=True, help='旧版本 evidence.json')
    parser.add_argument('--new', required=True, help='新版本 evidence.json')
    parser.add_argument('--event-type', default='event')
    parser.add_argument('--out', required=True, help='报告输出目录')
    args = parser.parse_args(argv)

    old_path = Path(args.old)
    new_path = Path(args.new)
    old_event, outcome = run_old(old_path, args.event_type)
    new_event = load_replay_event(new_path)
    report = compare_versions(
        [item for item in outcome.facts],
        event_id=old_event.event_id,
        old_page_version=old_event.page_version,
        new_page_version=new_event.page_version,
        new_body=new_event.body)
    payload = {
        'schema': SCHEMA,
        'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'event_id': old_event.event_id,
        'old': {'path': str(old_path), 'body_chars': len(old_event.body),
                'page_version': old_event.page_version},
        'new': {'path': str(new_path), 'body_chars': len(new_event.body),
                'page_version': new_event.page_version},
        'facts_total': len(outcome.facts),
        'present_count': len(report.present),
        'stale_count': len(report.stale),
        'lifecycle': report.as_dict(),
        'note': '引文存续检查；stale 是候选，不裁决、不删除、不代表事实错误',
    }
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out_dir / 'report.json', payload)
    atomic_write_text(out_dir / 'README.md', render_markdown(payload))
    print(f"{old_event.event_id}：旧事实 {len(outcome.facts)}，"
          f"present {len(report.present)}，stale {len(report.stale)}；报告：{out_dir}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
