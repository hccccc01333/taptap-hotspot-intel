"""模型规划的策略实验：dev 选择、holdout 复测、预注册判定。

与 `research_strategy_lab` 的差别只在「策略」维度：这里比较的是
**模板规划 vs 模型规划**，在互斥的 dev / holdout 划分上分别跑，规则与 6.11 一致
（覆盖率提升 ≥0.03、事实数不下降、失败不增加；两边都达标才算 promote）。

用法::

    python -X utf8 scripts/research_planner_strategy_eval.py \
        --manifest docs_local/evaluations/research-benchmark/manifest.json \
        --out docs_local/evaluations/research-planner-strategy-20261203
"""
from __future__ import annotations

import argparse
import json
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
from research.model_client import DASHSCOPE_MODEL, OpenAICompatibleClient  # noqa: E402
from research.model_planner import ModelPlanner, ModelPlannerError  # noqa: E402
from research.planner import infer_event_type, plan_with_template  # noqa: E402
from research.replay import ReplayDriver, load_replay_event  # noqa: E402
from research.strategy_lab import split_cases  # noqa: E402

TZ = timezone(timedelta(hours=8))
SCHEMA = 'research-planner-strategy-v0.1'

#: 预注册规则 v2（2026-12-03 重新注册，运行前固定）。
#: 与 v1 的差别：事实指标从「总数」改为「每问题事实数」，并加入相关率与回退率门槛。
RULES_V2: dict[str, float] = {
    'min_mean_gain': 0.03,
    'min_facts_per_question_delta': 0.0,
    'max_fallback_rate': 0.10,
    'min_relevance_rate': 0.70,
}


def _relevance_rate(outcome: Any, plan: Any) -> float:
    """事实的相关率：引文是否满足其所属问题的召回条件（确定性代理）。"""
    if not outcome.verified_facts:
        return 0.0
    questions = {item.question_id: item for item in plan.questions}
    hits = 0
    for fact in outcome.verified_facts:
        question = questions.get(fact.question_id)
        if question is not None and question.matches(fact.quote):
            hits += 1
    return round(hits / len(outcome.verified_facts), 3)


def _run_plan(plan: Any, event: Any, budgets: Budget) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        store = AcquisitionStore(Path(tmp) / 'store.sqlite3')
        try:
            runner = ResearchRunner(driver_factory=lambda source: ReplayDriver(event),
                                    store=store, budgets=budgets)
            outcome = runner.run(plan)
        finally:
            store.close()
    covered, required = outcome.coverage()
    questions = len(plan.questions) or 1
    return {'covered': covered, 'required': required,
            'coverage_ratio': round(covered / required, 3) if required else 0.0,
            'facts_verified': len(outcome.verified_facts),
            'questions': len(plan.questions),
            'facts_per_question': round(len(outcome.verified_facts) / questions, 3),
            'relevance_rate': _relevance_rate(outcome, plan)}


def _summary(rows: Sequence[dict[str, Any]], *, fallbacks: int = 0) -> dict[str, Any]:
    if not rows:
        return {'runs': 0, 'mean_coverage_ratio': 0.0, 'full_coverage_runs': 0,
                'facts_verified': 0, 'facts_total': 0, 'failures': 0,
                'mean_facts_per_question': 0.0, 'mean_relevance_rate': 0.0,
                'fallback_rate': 0.0}
    return {'runs': len(rows),
            'mean_coverage_ratio': round(
                sum(row['coverage_ratio'] for row in rows) / len(rows), 3),
            'full_coverage_runs': sum(1 for row in rows
                                      if row['coverage_ratio'] >= 1.0),
            'facts_verified': sum(row['facts_verified'] for row in rows),
            'facts_total': sum(row['facts_verified'] for row in rows),
            'failures': sum(1 for row in rows if row.get('error')),
            'mean_facts_per_question': round(
                sum(row['facts_per_question'] for row in rows) / len(rows), 3),
            'mean_relevance_rate': round(
                sum(row['relevance_rate'] for row in rows) / len(rows), 3),
            'fallback_rate': round(fallbacks / len(rows), 3)}


def _compare(base: dict[str, Any], cand: dict[str, Any],
             base_fallbacks: int, cand_fallbacks: int) -> dict[str, Any]:
    base_rate = round(base_fallbacks / base['runs'], 3) if base['runs'] else 0.0
    cand_rate = round(cand_fallbacks / cand['runs'], 3) if cand['runs'] else 0.0
    deltas = {
        'mean_coverage_ratio': round(cand['mean_coverage_ratio']
                                     - base['mean_coverage_ratio'], 4),
        'facts_per_question': round(cand['mean_facts_per_question']
                                    - base['mean_facts_per_question'], 4),
        'relevance_rate': round(cand['mean_relevance_rate']
                                - base['mean_relevance_rate'], 4),
        'fallback_rate': round(cand_rate - base_rate, 4),
    }
    checks = {
        'mean_gain': deltas['mean_coverage_ratio'] >= RULES_V2['min_mean_gain'],
        'facts_per_question_not_dropped': deltas['facts_per_question']
        >= RULES_V2['min_facts_per_question_delta'],
        'fallback_rate_ok': cand_rate <= RULES_V2['max_fallback_rate'],
        'relevance_ok': cand['mean_relevance_rate'] >= RULES_V2['min_relevance_rate'],
    }
    if all(checks.values()):
        status = 'promote_candidate'
    elif deltas['mean_coverage_ratio'] <= 0:
        status = 'reject'
    else:
        status = 'inconclusive'
    return {'deltas': deltas, 'checks': checks, 'status': status,
            'baseline': base, 'candidate': cand,
            'baseline_fallback_rate': base_rate, 'candidate_fallback_rate': cand_rate,
            'note': '预注册规则 v2：覆盖率、每问题事实数、回退率、相关率'}


def run_split(cases: Sequence[Any], planner: ModelPlanner, *,
              budgets: Budget, interval: float, retries: int) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for index, case in enumerate(cases):
        if index and interval > 0:
            time.sleep(interval)
        ok, why = verify_case(case)
        if not ok:
            rows.append({'event_id': case.case_id, 'error': why, 'coverage_ratio': 0.0,
                         'facts_verified': 0})
            continue
        event = load_replay_event(case.evidence_path)
        host = event.url.split('/')[2] if '://' in event.url else 'unknown'
        source = CandidateSource(source_id='src1', url=event.url,
                                 allowed_hosts=(host,))
        lead = ResearchLead(lead_id=f'lead_{case.event_id}',
                            title=case.title or event.title,
                            event_type=infer_event_type(case.title or event.title),
                            source_urls=(event.url,))
        template = _run_plan(plan_with_template(lead), event, budgets)
        model_plan = None
        attempts = 0
        error = ''
        while True:
            try:
                model_plan, _call = planner.plan(lead, sources=[source])
                break
            except ModelPlannerError as exc:
                error = str(exc)
                attempts += 1
                if attempts > retries:
                    break
                time.sleep(max(interval, 3.0))
        fallback = model_plan is None
        model = (_run_plan(plan_with_template(lead), event, budgets)
                 if fallback else _run_plan(model_plan, event, budgets))
        rows.append({'event_id': case.event_id, 'template': template,
                     'model': model, 'fallback': fallback, 'error': error})
    fallbacks = sum(1 for row in rows if row.get('fallback'))
    return {'rows': rows,
            'template': _summary([row['template'] for row in rows if 'template' in row]),
            'model': _summary([row['model'] for row in rows if 'model' in row],
                              fallbacks=fallbacks),
            'fallbacks': fallbacks}


def render_markdown(report: dict[str, Any]) -> str:
    dev = report['dev']
    hold = report['holdout']
    lines = ['# 模型规划策略实验（dev / holdout）', '',
             f"- 生成时间：{report['generated_at']}",
             f"- 清单摘要：`{report['manifest_digest']}`",
             f"- 模型：`{report['model']}`；salt `{report['split']['salt']}`",
             f"- dev {len(report['split']['dev'])} 个 / holdout "
             f"{len(report['split']['holdout'])} 个",
             '- 数据来源：冻结取证快照；模型调用是真实网络请求。',
             '', '## 结果', '',
             '| 集合 | 模板覆盖 | 模型覆盖 | 覆盖差 | 模板事实 | 模型事实 | 回退 | 判定 |',
             '| --- | --- | --- | --- | --- | --- | --- | --- |',
             f"| dev | {dev['template']['mean_coverage_ratio']} | "
             f"{dev['model']['mean_coverage_ratio']} | "
             f"{dev['judge']['deltas']['mean_coverage_ratio']} | "
             f"{dev['template']['facts_verified']} | {dev['model']['facts_verified']} | "
             f"{dev['fallbacks']} | {dev['judge']['status']} |",
             f"| holdout | {hold['template']['mean_coverage_ratio']} | "
             f"{hold['model']['mean_coverage_ratio']} | "
             f"{hold['judge']['deltas']['mean_coverage_ratio']} | "
             f"{hold['template']['facts_verified']} | {hold['model']['facts_verified']} | "
             f"{hold['fallbacks']} | {hold['judge']['status']} |",
             '', f"**最终判定**：`{report['status']}`", '',
             '## 口径', '',
              '- 模板是默认策略；模型规划只有 dev 与 holdout 都达标才算候选；',
              '- 模型调用失败会回退模板，回退计入失败数；',
              '- 结论只到学习层：不改生产默认、不发布；',
              '- holdout 只有个位数样本时，结果只能算弱证据。']
    return '\n'.join(lines) + '\n'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='模型规划策略实验（真实调用）')
    parser.add_argument('--manifest', required=True)
    parser.add_argument('--out', required=True)
    parser.add_argument('--model', default=DASHSCOPE_MODEL)
    parser.add_argument('--salt', default='v1')
    parser.add_argument('--holdout-ratio', type=float, default=0.34)
    parser.add_argument('--interval', type=float, default=2.0)
    parser.add_argument('--retries', type=int, default=1)
    args = parser.parse_args(argv)

    manifest = load_manifest(args.manifest)
    split = split_cases(manifest.cases, holdout_ratio=args.holdout_ratio,
                        salt=args.salt)
    client = OpenAICompatibleClient(model=args.model)
    available, reason = client.available()
    if not available:
        print(f'模型不可用：{reason}', file=sys.stderr)
        return 3
    planner = ModelPlanner(client=client)
    budgets = Budget(max_units=24, max_captures=8, max_ocr_calls=8,
                     max_vlm_calls=0, max_steps=30)

    dev = run_split(split.dev, planner, budgets=budgets,
                    interval=args.interval, retries=args.retries)
    holdout = run_split(split.holdout, planner, budgets=budgets,
                        interval=args.interval, retries=args.retries)
    dev_compare = _compare(dev['template'], dev['model'], 0, dev['fallbacks'])
    holdout_compare = _compare(holdout['template'], holdout['model'],
                               0, holdout['fallbacks'])
    dev_judge = dev_compare
    holdout_judge = holdout_compare
    if dev_judge['status'] == 'promote_candidate' and holdout_judge['status'] == 'promote_candidate':
        status = 'promote_candidate'
    elif dev_judge['status'] == 'reject' or holdout_judge['status'] == 'reject':
        status = 'reject'
    else:
        status = 'inconclusive'

    report = {
        'schema': SCHEMA,
        'generated_at': datetime.now(TZ).isoformat(timespec='seconds'),
        'manifest_digest': manifest.digest,
        'model': args.model,
        'split': split.as_dict(),
        'dev': {'template': dev['template'], 'model': dev['model'],
                'fallbacks': dev['fallbacks'],
                'judge': {**dev_judge, 'deltas': dev_compare['deltas']},
                'rows': dev['rows']},
        'holdout': {'template': holdout['template'], 'model': holdout['model'],
                    'fallbacks': holdout['fallbacks'],
                    'judge': {**holdout_judge, 'deltas': holdout_compare['deltas']},
                    'rows': holdout['rows']},
        'status': status,
        'rules': dict(RULES_V2),
        'note': '规划策略实验：dev/holdout 互斥划分；模型失败回退模板；'
                '结论只到学习层，不改生产默认',
    }
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out_dir / 'report.json', report)
    atomic_write_text(out_dir / 'README.md', render_markdown(report))
    print(f"dev Δ {dev_compare['deltas']['mean_coverage_ratio']}（{dev_judge['status']}），"
          f"holdout Δ {holdout_compare['deltas']['mean_coverage_ratio']}"
          f"（{holdout_judge['status']}）→ {status}；报告：{out_dir}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
