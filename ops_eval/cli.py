"""TapTap Autonomous OpsEval — unified command-line entry point.

Fully automated operations acceptance.  No human operators, no approval,
no publication, no production promotion.  Without model credentials the
system runs deterministic checks and ABSTAINS; it never fabricates passes.

Commands:
    status              system state and scientific boundary (default)
    snapshot --source v4    read-only Artifact snapshots of V3/V4 deliveries
    dryrun --source v4      end-to-end checks with zero judges -> ABSTAIN
    selfcheck           run the full unittest suite
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from ops_eval import SCHEMA
from ops_eval.config import load_config
from ops_eval.store import OpsEvalStore

WORKSPACE = Path(__file__).resolve().parents[1]


def _artifacts(source: str) -> list[Any]:
    if source == 'v4':
        from ops_eval.adapters.v4 import V4Adapter
        return V4Adapter().snapshot()
    if source == 'v3':
        from ops_eval.adapters.v3 import V3Adapter
        return V3Adapter().snapshot()
    raise ValueError(f'未知来源: {source}')


def cmd_status(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    store = OpsEvalStore(args.store)
    state = {
        'schema': SCHEMA,
        'boundary': cfg.get('boundary', {}),
        'mode': cfg.get('evaluation', {}).get('mode'),
        'human_review_required': cfg.get('evaluation', {}).get('human_review_required'),
        'automatic_publication': cfg.get('evaluation', {}).get('automatic_publication'),
        'production_default': 'V3',
        'store_path': str(Path(args.store).resolve()),
        'table_counts': {table: store.count(table) for table in (
            'benchmark_cases', 'judge_models', 'raw_judgments',
            'acceptance_results', 'experiment_runs', 'model_usage')},
    }
    if args.json:
        print(json.dumps(state, ensure_ascii=False, indent=2))
    else:
        print('TapTap Autonomous OpsEval —', SCHEMA)
        print(f"mode={state['mode']} human_review_required={state['human_review_required']} "
              f"automatic_publication={state['automatic_publication']} production_default=V3")
        print('科学边界：无人工运营；不等于官方运营判断；代理信号，不批准发布。')
        print('表计数：', state['table_counts'])
    return 0


def cmd_snapshot(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    artifacts = _artifacts(args.source)
    rows = [{'artifact_id': a.artifact_id, 'event_id': a.event_id,
             'type': a.artifact_type, 'generator_model': a.generator_model,
             'source_sha256': a.source_sha256[:12]} for a in artifacts]
    if args.json:
        print(json.dumps({'count': len(rows), 'artifacts': rows}, ensure_ascii=False, indent=2))
    else:
        print(f'{args.source.upper()} 只读快照：{len(rows)} 项（未修改任何生产文件）')
        for row in rows[:40]:
            print(f"  {row['type']:<12} {row['event_id'][:24]:<24} {row['artifact_id'][-12:]}")
    return 0


def cmd_dryrun(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    """Deterministic end-to-end pass.  Zero certified judges => ABSTAIN.

    This is the honest no-credential behavior: apply applicability + factuality
    gates, then refuse to accept anything without valid judgments.
    """
    from ops_eval.evaluation.acceptance import decide
    from ops_eval.evaluation.applicability import decide as applicability_decide
    from ops_eval.evaluation.factuality import verify

    artifacts = _artifacts(args.source)
    store = OpsEvalStore(args.store)
    decisions: list[dict[str, Any]] = []
    for artifact in artifacts:
        fact = verify(artifact, sources=(), online=False)
        appl = applicability_decide(artifact, None)
        decision = decide(artifact, aggregated=None, pointwise=None,
                          factuality=fact, applicability=appl,
                          confirmed_vetoes=(), config=cfg)
        row = decision.as_dict()
        decisions.append(row)
        store.append('acceptance_results', artifact_id=artifact.artifact_id,
                     status=row['result']['status'], body=row)
    counts: dict[str, int] = {}
    for row in decisions:
        status = row['result']['status']
        counts[status] = counts.get(status, 0) + 1
    output = {
        'source': args.source, 'artifacts': len(artifacts), 'status_counts': counts,
        'judges': 0, 'decision_policy': 'no_certified_judges_abstain',
        'approved': False, 'publication': False, 'production_default': 'V3',
        'note': '无模型凭证/无认证裁判：仅确定性核验，全部按证据不足弃权；不产出通过结论。',
    }
    if args.json:
        print(json.dumps(output, ensure_ascii=False, indent=2))
    else:
        print(f'{args.source.upper()} 干跑：{len(artifacts)} 项 -> {counts}')
        print(output['note'])
    return 0


def cmd_selfcheck(args: argparse.Namespace, cfg: dict[str, Any]) -> int:
    result = subprocess.run(
        [sys.executable, '-X', 'utf8', '-m', 'unittest', 'discover',
         '-s', 'ops_eval', '-t', '.', '-p', 'test_*.py'],
        cwd=WORKSPACE, check=False)
    return result.returncode


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='opseval',
        description='TapTap Autonomous OpsEval：全自动化运营验收（代理信号，不批准发布）')
    parser.add_argument('--config', default='ops_eval/config.yaml')
    parser.add_argument('--store', default='data/ops_eval/opseval.sqlite')
    parser.add_argument('--json', action='store_true')
    sub = parser.add_subparsers(dest='command')
    sub.add_parser('status', help='系统状态与科学边界')
    snap = sub.add_parser('snapshot', help='只读交付快照')
    snap.add_argument('--source', choices=('v3', 'v4'), default='v4')
    dry = sub.add_parser('dryrun', help='无裁判干跑（全部弃权）')
    dry.add_argument('--source', choices=('v3', 'v4'), default='v4')
    sub.add_parser('selfcheck', help='运行完整单元测试')
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    cfg = load_config(WORKSPACE / args.config if not Path(args.config).is_absolute()
                      else args.config)
    handlers = {'status': cmd_status, 'snapshot': cmd_snapshot,
                'dryrun': cmd_dryrun, 'selfcheck': cmd_selfcheck}
    handler = handlers.get(args.command or 'status', cmd_status)
    return handler(args, cfg)


if __name__ == '__main__':
    raise SystemExit(main())
