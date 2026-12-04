"""从 ops_eval 的 raw_judgments 重放裁判 → 仲裁 → acceptance_results。

之前 raw_judgments 入库后没有下游；本脚本让 V4 评测主链闭合：
读取原始判决 → 转成 referee.JudgeVerdict → arbitrate → 写 acceptance_results。
幂等：同一 request_id 已有 acceptance 记录时跳过。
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

from ops_eval.referee import JudgeVerdict, arbitrate  # noqa: E402
from ops_eval.store import OpsEvalStore  # noqa: E402

DEFAULT_STORE = 'data/ops_eval/opseval.sqlite'
DIMENSIONS = ('fact_accuracy', 'source_traceability', 'actionability',
              'risk_compliance')


def verdicts_from_body(body: dict[str, Any]) -> list[JudgeVerdict]:
    judge = body.get('judge') if isinstance(body.get('judge'), dict) else {}
    judge_id = str(judge.get('judge_id') or judge.get('model') or 'unknown')
    verdicts: list[JudgeVerdict] = []
    for score in judge.get('scores') or []:
        if not isinstance(score, dict):
            continue
        dimension = str(score.get('dimension') or '')
        if dimension not in DIMENSIONS:
            continue
        value = score.get('score')
        if not isinstance(value, (int, float)):
            continue
        verdicts.append(JudgeVerdict(
            judge_id=judge_id,
            dimension=dimension,
            score=float(value),
            confidence=float(score.get('confidence') or 1.0),
            reason=str(score.get('reason') or '')[:400],
        ))
    return verdicts


def replay(store: OpsEvalStore, *, dry_run: bool = False) -> dict[str, Any]:
    existing = {str(row.get('artifact_id'))
                for row in store.rows('acceptance_results')}
    summary = {'requests': 0, 'replayed': 0, 'skipped': 0, 'no_scores': 0}
    for row in store.rows('raw_judgments'):
        request_id = str(row.get('request_id') or '')
        if not request_id or request_id in existing:
            summary['skipped'] += 1
            continue
        summary['requests'] += 1
        try:
            body = json.loads(row.get('body') or '{}')
        except ValueError:
            summary['no_scores'] += 1
            continue
        verdicts = verdicts_from_body(body)
        if not verdicts:
            summary['no_scores'] += 1
            continue
        result = arbitrate(verdicts)
        if not dry_run:
            store.append('acceptance_results', artifact_id=request_id,
                         status=result.decision,
                         body={'request_id': request_id,
                               'arbitration': result.as_dict()})
        existing.add(request_id)
        summary['replayed'] += 1
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='raw_judgments → 仲裁 → acceptance')
    parser.add_argument('--store', default=DEFAULT_STORE)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    try:
        store = OpsEvalStore(ROOT / args.store)
        summary = replay(store, dry_run=args.dry_run)
        print(json.dumps(summary, ensure_ascii=False))
        return 0
    except (OSError, ValueError) as exc:
        print(f'回放失败：{exc}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
