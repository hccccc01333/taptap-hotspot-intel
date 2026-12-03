"""模型规划 vs 模板规划：冻结基准上的真实对照（会调用 Zen 模型）。

每个事件分别跑两种规划，再在同一条回放正文上执行研究循环，对照：

- 覆盖率（required 覆盖）、核验事实数；
- 规划耗时与模型调用成败（失败回退模板）；
- 模型生成的问题清单（便于人工检查是否跑偏）。

用法::

    python -X utf8 scripts/research_model_plan_eval.py \
        --manifest docs_local/evaluations/research-benchmark/manifest.json \
        --out docs_local/evaluations/research-model-plan-20261203 --limit 5
"""
from __future__ import annotations

import argparse
import sys
import tempfile
import time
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
from research.model import CandidateSource, ResearchLead  # noqa: E402
from research.model_client import (  # noqa: E402
    DASHSCOPE_MODEL,
    DEFAULT_MODEL,
    OpenAICompatibleClient,
    ZenCliClient,
)
from research.model_planner import ModelPlanner, ModelPlannerError  # noqa: E402
from research.planner import infer_event_type, plan_with_template  # noqa: E402
from research.replay import ReplayDriver, load_replay_event  # noqa: E402

TZ = timezone(timedelta(hours=8))
SCHEMA = 'research-model-plan-eval-v0.1'


def run_plan(plan: Any, event: Any, *, budgets: Budget) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        store = AcquisitionStore(Path(tmp) / 'store.sqlite3')
        try:
            runner = ResearchRunner(driver_factory=lambda source: ReplayDriver(event),
                                    store=store, budgets=budgets)
            started = time.monotonic()
            outcome = runner.run(plan)
            elapsed = int((time.monotonic() - started) * 1000)
        finally:
            store.close()
    covered, required = outcome.coverage()
    return {'covered': covered, 'required': required,
            'coverage_ratio': round(covered / required, 3) if required else 0.0,
            'facts_verified': len(outcome.verified_facts),
            'stop_reason': outcome.stop_reason,
            'unknowns': list(outcome.unknowns),
            'exec_ms': elapsed,
            'questions': [{'id': item.question_id, 'text': item.text,
                           'kind': item.kind, 'priority': item.priority,
                           'required': item.required,
                           'keywords': list(item.keywords)}
                          for item in plan.questions]}


def render_markdown(report: dict[str, Any]) -> str:
    s = report['summary']
    lines = ['# 模型规划 vs 模板规划（冻结基准，真实模型调用）', '',
             f"- 生成时间：{report['generated_at']}",
             f"- 清单摘要：`{report['manifest_digest']}`",
             f"- 模型：`{report['model']}`；样本：{s['events']}",
             f"- 模型规划成功 / 回退模板：{s['model_ok']} / {s['model_failed']}",
             '- 数据来源：冻结取证快照；模型调用是真实网络请求。',
             '', '## 汇总', '',
             '| 指标 | 模板 | 模型 |', '| --- | --- | --- |',
             f"| 平均覆盖率 | {s['template_mean_ratio']} | {s['model_mean_ratio']} |",
             f"| 核验事实合计 | {s['template_facts']} | {s['model_facts']} |",
             f"| 平均规划耗时 | — | {s['model_plan_ms_mean']} ms |",
             '', '## 逐事件', '',
             '| 事件 | 模板覆盖 | 模型覆盖 | 模板事实 | 模型事实 | 模型耗时 |',
             '| --- | --- | --- | --- | --- | --- |']
    for row in report['runs']:
        lines.append(f"| {row['event_id']} | {row['template']['coverage_ratio']} | "
                     f"{row['model']['coverage_ratio']} | "
                     f"{row['template']['facts_verified']} | "
                     f"{row['model']['facts_verified']} | "
                     f"{row['model_plan_ms']} ms |")
    lines += ['', '## 模型生成的问题（抽查）', '']
    for row in report['runs'][:3]:
        lines.append(f"### {row['event_id']}")
        for item in row['model']['questions'][:6]:
            lines.append(f"- `{item['id']}` {item['text']}（{item['kind']}，{item['priority']}）")
        lines.append('')
    lines += ['## 口径', '',
              '- 覆盖率是召回级，事实核验是确定性代理；',
              '- 模型规划失败会回退模板，回退不算模型成功；',
              '- 单次对照不构成晋升决定；模型规划是否更好需要在冻结基准上重复观察。']
    return '\n'.join(lines) + '\n'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='模型规划对照（真实调用）')
    parser.add_argument('--manifest', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--model', default='')
    parser.add_argument('--client', choices=('openai', 'zen'), default='openai',
                        help='openai=OpenAI 兼容端点（DashScope）；zen=本地 opencode CLI')
    parser.add_argument('--limit', type=int, default=0)
    parser.add_argument('--timeout', type=float, default=120.0)
    parser.add_argument('--interval', type=float, default=3.0,
                        help='两次模型调用之间的间隔秒数（避免触发限流）')
    parser.add_argument('--retries', type=int, default=1,
                        help='单次规划失败后的重试次数')
    args = parser.parse_args(argv)

    manifest = load_manifest(args.manifest)
    cases = list(manifest.cases)
    if args.limit and args.limit > 0:
        cases = cases[:args.limit]
    client = (OpenAICompatibleClient(model=args.model or DASHSCOPE_MODEL)
              if args.client == 'openai'
              else ZenCliClient(model=args.model or DEFAULT_MODEL,
                                timeout=args.timeout))
    available, reason = client.available()
    if not available:
        print(f'模型不可用：{reason}', file=sys.stderr)
        return 3
    planner = ModelPlanner(client=client)
    budgets = Budget(max_units=24, max_captures=8, max_ocr_calls=8,
                     max_vlm_calls=0, max_steps=30)

    runs: list[dict[str, Any]] = []
    for index, case in enumerate(cases):
        if index and args.interval > 0:
            time.sleep(args.interval)
        ok, why = verify_case(case)
        if not ok:
            runs.append({'event_id': case.case_id, 'error': why})
            continue
        event = load_replay_event(case.evidence_path)
        host = event.url.split('/')[2] if '://' in event.url else 'unknown'
        source = CandidateSource(source_id='src1', url=event.url,
                                 allowed_hosts=(host,))
        lead = ResearchLead(lead_id=f'lead_{case.event_id}',
                            title=case.title or event.title,
                            event_type=infer_event_type(case.title or event.title),
                            source_urls=(event.url,))
        template_plan = plan_with_template(lead)
        model_plan = None
        model_plan_ms = 0
        model_error = ''
        attempts = 0
        while True:
            started = time.monotonic()
            try:
                model_plan, _call = planner.plan(lead, sources=[source])
                model_plan_ms = int((time.monotonic() - started) * 1000)
                model_error = ''
                break
            except ModelPlannerError as exc:
                model_plan_ms = int((time.monotonic() - started) * 1000)
                model_error = str(exc)
                attempts += 1
                if attempts > args.retries:
                    break
                time.sleep(max(args.interval, 5.0))
        template_result = run_plan(template_plan, event, budgets=budgets)
        if model_plan is None:
            model_result = {**template_result, 'fallback': True}
        else:
            model_result = run_plan(model_plan, event, budgets=budgets)
        runs.append({'event_id': case.event_id,
                     'template': template_result, 'model': model_result,
                     'model_plan_ms': model_plan_ms, 'model_error': model_error,
                     'model_fallback': model_plan is None})

    valid = [row for row in runs if 'template' in row]
    model_ok = sum(1 for row in valid if not row['model_fallback'])
    summary = {
        'events': len(valid),
        'model_ok': model_ok,
        'model_failed': len(valid) - model_ok,
        'template_mean_ratio': round(sum(row['template']['coverage_ratio']
                                          for row in valid) / len(valid), 3) if valid else 0.0,
        'model_mean_ratio': round(sum(row['model']['coverage_ratio']
                                      for row in valid) / len(valid), 3) if valid else 0.0,
        'template_facts': sum(row['template']['facts_verified'] for row in valid),
        'model_facts': sum(row['model']['facts_verified'] for row in valid),
        'model_plan_ms_mean': int(sum(row['model_plan_ms'] for row in valid)
                                  / len(valid)) if valid else 0,
    }
    report = {
        'schema': SCHEMA,
        'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'manifest_digest': manifest.digest,
        'model': args.model,
        'summary': summary,
        'runs': runs,
        'note': '模型规划对照：真实模型调用；失败回退模板；覆盖率是召回级，'
                '不声明质量提升',
    }
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out_dir / 'report.json', report)
    atomic_write_text(out_dir / 'README.md', render_markdown(report))
    print(f"样本 {len(valid)}；模型成功 {model_ok}，回退 {len(valid) - model_ok}；"
          f"覆盖 模板 {summary['template_mean_ratio']} vs 模型 {summary['model_mean_ratio']}；"
          f"报告：{out_dir}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
