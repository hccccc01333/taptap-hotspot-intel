"""从真实评测结果生成策略提案（只提案，不自动改配置）。

读取 ops_eval 的 acceptance_results 与 raw_judgments，按维度聚合；低于阈值的维度
生成待审批提案，附样本数与证据；不写 prompt、不改权重、不晋升策略。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ops_eval.store import OpsEvalStore  # noqa: E402

SCHEMA = 'v4-live-strategy-proposal-v0.1'
DIMENSIONS = ('fact_accuracy', 'source_traceability', 'actionability',
              'risk_compliance')
THRESHOLD = 0.7


def summarize(store: OpsEvalStore) -> dict[str, Any]:
    acceptance = store.rows('acceptance_results')
    statuses: dict[str, int] = {}
    for row in acceptance:
        status = str(row.get('status') or 'unknown')
        statuses[status] = statuses.get(status, 0) + 1
    scores: dict[str, list[float]] = {name: [] for name in DIMENSIONS}
    for row in store.rows('raw_judgments'):
        try:
            body = json.loads(row.get('body') or '{}')
        except ValueError:
            continue
        judge = body.get('judge') if isinstance(body.get('judge'), dict) else {}
        for item in judge.get('scores') or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get('dimension') or '')
            value = item.get('score')
            if name in scores and isinstance(value, (int, float)):
                scores[name].append(float(value))
    averages = {name: round(sum(values) / len(values), 3) if values else None
                for name, values in scores.items()}
    return {'acceptance': statuses, 'counts': {k: len(v) for k, v in scores.items()},
            'averages': averages}


def propose(summary: dict[str, Any]) -> list[dict[str, Any]]:
    proposals: list[dict[str, Any]] = []
    for name in DIMENSIONS:
        average = summary['averages'].get(name)
        count = summary['counts'].get(name, 0)
        if average is None or average >= THRESHOLD or count == 0:
            continue
        proposals.append({
            'proposal_id': f'TAP-V4-STRAT-{len(proposals) + 1:03d}',
            'kind': 'dimension_improvement',
            'target': name,
            'rationale': (f'{name} 在 {count} 条真实裁判中平均 {average:.3f}，'
                          f'低于阈值 {THRESHOLD}；建议补充对应证据与约束。'),
            'expected_metric': name,
            'evidence': {'samples': count, 'average': average,
                         'threshold': THRESHOLD},
            'guardrails': ['requires_human_approval', 'requires_frozen_comparison',
                           'never_auto_apply'],
            'status': 'proposed',
        })
    return proposals


def render_markdown(result: dict[str, Any]) -> str:
    lines = ['# V4 真实评测策略提案（待审批）', '',
             '> 只读真实裁判/验收结果；不修改 prompt、知识库或权重。', '',
             f"- 验收状态：{result['summary']['acceptance']}",
             f"- 维度均值：{result['summary']['averages']}", '']
    if not result['proposals']:
        lines.append('没有低于阈值的维度，暂不生成提案。')
    for item in result['proposals']:
        lines += [f"## {item['proposal_id']} · {item['target']}", '',
                  f"- 理由：{item['rationale']}",
                  f"- 预期指标：`{item['expected_metric']}`",
                  '- 守卫：人工审批 / 冻结对照 / 禁止自动应用', '']
    return '\n'.join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='真实评测 → 策略提案')
    parser.add_argument('--store', default='data/ops_eval/opseval.sqlite')
    parser.add_argument('--out', default='docs_local/evaluations/'
                                        'v4.35-live-strategy')
    args = parser.parse_args(argv)
    store = OpsEvalStore(ROOT / args.store)
    result = {'schema': SCHEMA, 'summary': summarize(store),
              'proposals': propose(summarize(store))}
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / 'proposals.json').write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    (out / 'report.md').write_text(render_markdown(result), encoding='utf-8')
    print(json.dumps({'proposals': len(result['proposals']),
                      'averages': result['summary']['averages']},
                     ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
