# -*- coding: utf-8 -*-
"""V4.24 真实裁判评测：用 DeepSeek 对真实 V4 交付做多维度单裁判评分。

流程（默认 dry-run，不联网）：

1. 从 ``data/v4/deliveries/index.json`` 读真实交付，按「类型 × 是否有研究包」
   分层轮转选出 ``--limit`` 条（默认 12，最少 10），选择规则确定可复现；
2. 把每条交付渲染成有界的裁判材料，打印**预估调用数/预估成本**；
3. 只有显式传 ``--yes`` 才真正调用 DeepSeek；``--max-calls``（默认 40）与
   ``--budget-yuan``（默认 1.0 元）是硬上限，超了直接拒绝运行；
4. 每条交付 1 次调用（可重试瞬时失败，``429`` 不重试），严格 JSON 解析；
5. 用 :func:`ops_eval.referee.arbitrate` 聚合：单裁判 → 无裁判间分差，
   报告里明确写「分歧未测」，不把 ``disagreement=false`` 说成「没有分歧」；
6. 写 ``judges.json`` + ``report.md``；真实运行后额外生成 ``human-review/``
   人工抽检包（结论留空，由真人签署）。

边界：这里的分数是**代理信号**，不是事实核验、不是人工评审、不是发布授权。
``G4`` 要求 ≥10 条真人署名评审，本脚本产出的是**待签的空白抽检包**，
不写 ``release/evidence.json``，也不代表 G4 已满足。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter, OrderedDict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:  # pragma: no cover - import-time wiring
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402
from ops_eval import judge_runner as jr  # noqa: E402
from ops_eval import referee  # noqa: E402
from ops_eval.adapters.v4 import V4Adapter  # noqa: E402

RUN_ID = 'v4.24-real-judge-20261204'
SCHEMA = 'opseval-real-judge-run-v0.1'
TZ = timezone(timedelta(hours=8))
DEFAULT_OUT = ROOT / 'docs_local' / 'evaluations' / RUN_ID
RESEARCH_ROOT = ROOT / 'data' / 'v4' / 'research'
DEFAULT_LIMIT = 12
MIN_LIMIT = 10
DEFAULT_MAX_CALLS = 40
DEFAULT_BUDGET_YUAN = 1.0
DEFAULT_PAUSE = 0.3
CRITICAL_DIMENSIONS = ('fact_accuracy',)

SELECTION_RULE = (
    '按 (交付类型, 是否有研究包) 分层，每层按 event_id 升序，层间轮转取前 N 条；'
    '不使用随机数，同一索引文件必得同一批交付'
)

BOUNDARY = {
    'proxy_only': True,
    'is_human_review': False,
    'is_fact_check': False,
    'is_publication_approval': False,
    'g4_satisfied': False,
    'g4_note': ('G4 要求 ≥10 条真人署名评审；本脚本产生的是待签空白抽检包，'
                'Agent 不得代填结论或代签，release/evidence.json 不被修改'),
    'single_judge_note': ('单裁判每维度只有一条判决，referee 的 spread 恒为 None，'
                          '因此裁判间分歧不可测；disagreement=false 只表示没有第二份分数，'
                          '不等于「评审意见一致」'),
}

#: Kept as whole strings so the markdown table header cannot drift from the rows.
SCORE_TABLE_HEADER = (
    '| # | 交付 | 类型 | 证据等级声明 | 事实 | 来源 | 可执行 | 风险 | 加权分 | '
    '覆盖率 | 裁决 | basis | 调用 | 成本(元) |')
SCORE_TABLE_RULE = (
    '| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | '
    '--- | --- |')


# ---------------------------------------------------------------------------
# discovery + selection
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(TZ).isoformat(timespec='seconds')


def load_adapter() -> V4Adapter:
    """Read-only V4 delivery adapter (never mutates the production files)."""
    return V4Adapter()


def research_pack_dirs() -> dict[str, str]:
    """Map ``event_id -> pack dir`` for packs published under ``data/v4/research``."""
    packs: dict[str, str] = {}
    if not RESEARCH_ROOT.is_dir():
        return packs
    for final in RESEARCH_ROOT.rglob('final.json'):
        if final.parent.parent.name != 'pack':
            continue
        packs.setdefault(final.parent.name, final.parent.as_posix())
    return packs


def _stratum(entry: dict[str, Any], packs: dict[str, str]) -> str:
    kind = str(entry.get('kind') or 'unknown')
    has_pack = 'pack' if str(entry.get('event_id')) in packs else 'no_pack'
    return f'{kind}|{has_pack}'


def select_entries(entries: list[dict[str, Any]], *, limit: int,
                   packs: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Deterministic stratified selection (see :data:`SELECTION_RULE`)."""
    if limit < 1:
        raise ValueError('limit 必须为正整数')
    packs = packs if packs is not None else research_pack_dirs()
    buckets: dict[str, list[dict[str, Any]]] = OrderedDict()
    for entry in sorted(entries, key=lambda item: str(item.get('event_id') or '')):
        buckets.setdefault(_stratum(entry, packs), []).append(entry)
    for rows in buckets.values():
        rows.sort(key=lambda item: str(item.get('event_id') or ''))
    chosen: list[dict[str, Any]] = []
    keys = sorted(buckets)
    cursor = 0
    while len(chosen) < limit and any(buckets[key] for key in keys):
        key = keys[cursor % len(keys)]
        cursor += 1
        if buckets[key]:
            chosen.append(buckets[key].pop(0))
    return chosen


def selection_report(entries: list[dict[str, Any]], chosen: list[dict[str, Any]],
                     packs: dict[str, str]) -> dict[str, Any]:
    strata = Counter(_stratum(entry, packs) for entry in entries)
    picked = Counter(_stratum(entry, packs) for entry in chosen)
    return {
        'rule': SELECTION_RULE,
        'candidates': len(entries),
        'selected': len(chosen),
        'strata_available': dict(sorted(strata.items())),
        'strata_selected': dict(sorted(picked.items())),
        'delivery_ids': [str(entry.get('event_id')) for entry in chosen],
        'with_research_pack': sum(1 for entry in chosen
                                  if str(entry.get('event_id')) in packs),
    }


# ---------------------------------------------------------------------------
# inputs
# ---------------------------------------------------------------------------

def load_delivery(adapter: V4Adapter, entry: dict[str, Any]) -> dict[str, Any]:
    relative = str(entry.get('delivery') or '')
    if not relative:
        raise ValueError(f'{entry.get("event_id")} 缺少 delivery 路径')
    return adapter.delivery(relative)


def build_cases(adapter: V4Adapter, chosen: list[dict[str, Any]],
                packs: dict[str, str]) -> list[dict[str, Any]]:
    """Render every selected delivery once; failures are recorded, not hidden."""
    cases: list[dict[str, Any]] = []
    for entry in chosen:
        event_id = str(entry.get('event_id') or '')
        record: dict[str, Any] = {
            'delivery_id': event_id,
            'kind': str(entry.get('kind') or ''),
            'status': entry.get('status'),
            'title': entry.get('title') or '',
            'delivery_path': str(entry.get('delivery') or ''),
            'research_pack': packs.get(event_id, ''),
            'loaded': False,
            'material': None,
            'delivery': None,
        }
        try:
            delivery = load_delivery(adapter, entry)
            material = jr.render_delivery_material(delivery)
        except Exception as exc:  # noqa: BLE001 - recorded, never fabricated
            record['error'] = f'{type(exc).__name__}: {exc}'[:300]
            cases.append(record)
            continue
        record.update({'loaded': True, 'material': material, 'delivery': delivery,
                       'title': (delivery.get('event') or {}).get('title')
                       or record['title']})
        cases.append(record)
    return cases


def budget_for(cases: list[dict[str, Any]], *, max_attempts: int,
               max_tokens: int, dimensions=jr.DIMENSIONS) -> dict[str, Any]:
    materials = [(case['delivery_id'], case['material'].text)
                 for case in cases if case['loaded']]
    plan = jr.plan_budget(materials, max_attempts=max_attempts,
                          max_tokens=max_tokens, dimensions=dimensions)
    plan['unloadable_deliveries'] = [case['delivery_id'] for case in cases
                                     if not case['loaded']]
    plan['calls_upper_bound'] = plan['calls_max']
    return plan


# ---------------------------------------------------------------------------
# judging
# ---------------------------------------------------------------------------

def judge_cases(caller, cases: list[dict[str, Any]], *, args: argparse.Namespace,
                log=print) -> list[jr.JudgeOutcome]:
    outcomes: list[jr.JudgeOutcome] = []
    runnable = [case for case in cases if case['loaded']]
    for index, case in enumerate(runnable):
        if index and args.pause > 0:
            import time

            time.sleep(float(args.pause))
        outcome = jr.judge_delivery(
            caller, case['delivery_id'], case['material'],
            dimensions=jr.DIMENSIONS, judge_id=args.judge_id or args.model,
            max_attempts=args.max_attempts, max_tokens=args.max_tokens,
            timeout=args.timeout)
        outcomes.append(outcome)
        status = 'ok' if outcome.ok else f'FAIL({outcome.error_kind})'
        cost = '—' if outcome.cost_yuan is None else f'{outcome.cost_yuan:.6f}'
        log(f"  [{index + 1}/{len(runnable)}] {case['delivery_id']:<40} {status:<14} "
            f"calls={len(outcome.attempts)} cost={cost}")
    return outcomes


def arbitrate_outcomes(outcomes: list[jr.JudgeOutcome]) -> list[dict[str, Any]]:
    """One referee arbitration per delivery; failed calls leave an empty panel."""
    results: list[dict[str, Any]] = []
    for outcome in outcomes:
        verdicts = outcome.verdicts()
        result = referee.arbitrate(
            verdicts,
            dimension_weights=jr.DEFAULT_WEIGHTS,
            critical_dimensions=CRITICAL_DIMENSIONS,
        )
        results.append({'delivery_id': outcome.delivery_id,
                        'arbitration': result.as_dict(),
                        'verdict_count': len(verdicts)})
    return results


# ---------------------------------------------------------------------------
# outputs
# ---------------------------------------------------------------------------

def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def build_run_payload(*, cases: list[dict[str, Any]], outcomes: list[jr.JudgeOutcome],
                      arbitrations: list[dict[str, Any]], selection: dict[str, Any],
                      budget: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    by_outcome = {item.delivery_id: item for item in outcomes}
    by_arb = {item['delivery_id']: item for item in arbitrations}
    runs: list[dict[str, Any]] = []
    for case in cases:
        event_id = case['delivery_id']
        outcome = by_outcome.get(event_id)
        arb = by_arb.get(event_id)
        record: dict[str, Any] = {
            'delivery_id': event_id,
            'kind': case['kind'],
            'title': case['title'],
            'delivery_path': case['delivery_path'],
            'research_pack': case['research_pack'] or None,
            'loaded': case['loaded'],
            'material': case['material'].as_dict() if case['material'] else None,
            'material_sha256': (_sha256_text(case['material'].text)
                                if case['material'] else None),
            'judged': bool(outcome and outcome.ok),
            'judge': outcome.as_dict() if outcome else None,
            'arbitration': arb['arbitration'] if arb else None,
            'verdict_count': arb['verdict_count'] if arb else 0,
        }
        if case.get('error'):
            record['load_error'] = case['error']
        runs.append(record)

    totals = jr.summarize(outcomes)
    totals['deliveries_selected'] = len(cases)
    totals['deliveries_loaded'] = sum(1 for case in cases if case['loaded'])
    totals['deliveries_judged'] = sum(1 for item in outcomes if item.ok)
    totals['deliveries_failed'] = sum(1 for item in outcomes if not item.ok)
    decisions = Counter(
        (record.get('arbitration') or {}).get('decision') for record in runs
        if record.get('arbitration'))
    totals['decisions'] = dict(sorted((key, value) for key, value in decisions.items()
                                      if key))
    totals['basis'] = dict(sorted(Counter(
        (record.get('arbitration') or {}).get('basis') for record in runs
        if record.get('arbitration')).items()))
    return {
        'schema': SCHEMA,
        'run_id': RUN_ID,
        'generated_at': _now(),
        'mode': 'live',
        'judge': {
            'judge_id': args.judge_id or args.model,
            'model_requested': args.model,
            'base_url': jr.DEFAULT_BASE_URL,
            'dimensions': [{'name': name, 'label': jr.DIMENSION_LABELS[name],
                            'weight': jr.DEFAULT_WEIGHTS[name]}
                           for name, _ in jr.DIMENSIONS],
            'critical_dimensions': list(CRITICAL_DIMENSIONS),
            'max_attempts': args.max_attempts,
            'max_tokens': args.max_tokens,
            'timeout_s': args.timeout,
            'prompt_version': jr.PROMPT_VERSION,
            'retry_policy': ('仅重试连接/超时/5xx；429 与其它 4xx 不重试；'
                             'JSON 解析失败不重试'),
        },
        'selection': selection,
        'budget': budget,
        'totals': totals,
        'runs': runs,
        'boundary': dict(BOUNDARY),
        'index_fingerprint': args.index_fingerprint,
    }


def _fmt(value: Any, digits: int = 4) -> str:
    if value is None:
        return '—'
    if isinstance(value, float):
        return f'{value:.{digits}f}'
    return str(value)


def _serve_note(payload: dict[str, Any]) -> str:
    served = sorted({record['judge']['served_model']
                     for record in payload['runs']
                     if record.get('judge') and record['judge'].get('served_model')})
    requested = payload['judge']['model_requested']
    if not served:
        return f'请求模型 `{requested}`，无成功响应可记录服务端模型。'
    if served == [requested]:
        return f'请求模型与服务端返回一致：`{requested}`。'
    return (f'请求模型 `{requested}`，服务端返回 `{"/".join(served)}`；'
            '本次报告按请求模型记账，服务端实际路由以该字段为准。')


def render_report(payload: dict[str, Any]) -> str:
    totals = payload['totals']
    judge = payload['judge']
    budget = payload['budget']
    mode_line = (f"- 模式：**真实调用**（DeepSeek `{judge['model_requested']}`，"
                 f"judge_id=`{judge['judge_id']}`）")
    selected_line = (f"- 选中交付：{totals['deliveries_selected']} 条；成功评分 "
                     f"{totals['deliveries_judged']} 条；"
                     f"失败 {totals['deliveries_failed']} 条")
    cost_line = (f"- 实际成本：**{_fmt(totals['cost_yuan'], 6)} 元**"
                 f"（按 usage 的 tokens 估算；预估上限 "
                 f"{_fmt(budget['estimated_cost_worst_yuan'], 4)} 元）")
    lines: list[str] = [
        f"# V4.24 真实裁判评测（{payload['run_id']}）",
        '',
        f"- 生成时间：{payload['generated_at']}",
        mode_line,
        selected_line,
        f"- 实际调用：**{totals['calls']} 次**（上限 {budget['calls_max']} 次）",
        cost_line,
        f"- 裁决分布：{payload['totals']['decisions'] or '无'}",
        '',
        '> 分数是**代理信号**，不是事实核验、人工评审、发布授权或生产晋升。',
        '> 本次是**单裁判**：每个维度只有一条判决，裁判间分歧不可测（见 §3）。',
        '',
        '## 1. 每交付分数',
        '',
        SCORE_TABLE_HEADER,
        SCORE_TABLE_RULE,
    ]
    for index, record in enumerate(payload['runs'], 1):
        judge_row = record.get('judge') or {}
        scores = {item['dimension']: item for item in judge_row.get('scores') or []}
        arb = record.get('arbitration') or {}
        aggregate = arb.get('aggregate') or {}
        dims = aggregate.get('dimensions') or {}

        def cell(name: str) -> str:
            item = scores.get(name)
            return '—' if not item else f"{item['raw_score']}/4"

        evidence_note = '研究包' if record.get('research_pack') else '交付内证据'
        lines.append(
            f"| {index} | `{record['delivery_id']}` | {record['kind']} | "
            f"{evidence_note} | {cell('fact_accuracy')} | {cell('source_traceability')} | "
            f"{cell('actionability')} | {cell('risk_compliance')} | "
            f"{_fmt(aggregate.get('overall_score'))} | "
            f"{_fmt(aggregate.get('coverage'))} | "
            f"{arb.get('decision') or '—'} | {arb.get('basis') or '—'} | "
            f"{judge_row.get('calls') or 0} | {_fmt(judge_row.get('cost_yuan'), 6)} |")

    lines += ['', '分数换算：模型按 rubric 的 0-4 锚点打分，本表 `4/4` 记满分；'
                  '加权分 = `raw/4` 按维度权重求加权平均，缺失维度不补 0。', '']

    lines += ['## 2. 维度得分与裁判理由', '']
    for record in payload['runs']:
        judge_row = record.get('judge') or {}
        arb = record.get('arbitration') or {}
        aggregate = arb.get('aggregate') or {}
        lines.append(f"### {record['delivery_id']}")
        lines.append('')
        if not record.get('judged'):
            lines.append(f"- **裁判调用失败**："
                         f"{_failure_text(judge_row, record.get('load_error'))}"
                         f"（不做补分，不伪造分数）")
            lines.append(f"- 裁决：{arb.get('decision') or '—'}（{arb.get('basis') or '—'}）")
            lines.append('')
            continue
        lines.append(f"- 整体置信度：{_fmt(judge_row.get('confidence'), 2)}；"
                     f"材料 {record['material']['chars']} 字符"
                     f"{'（已截断）' if record['material']['truncated'] else ''}")
        notes = judge_row.get('notes') or ''
        if notes:
            lines.append(f'- 裁判备注：{notes}')
        for item in judge_row.get('scores') or []:
            label = jr.DIMENSION_LABELS.get(item['dimension'], item['dimension'])
            lines.append(f"  - **{item['dimension']}（{label}）** "
                         f"{item['raw_score']}/4 — {item['reason']}")
        lines.append(f"- 加权分 {_fmt(aggregate.get('overall_score'))}，"
                     f"覆盖率 {_fmt(aggregate.get('coverage'))}，"
                     f"通过率 {_fmt(aggregate.get('pass_rate'))}；"
                     f"裁决 **{arb.get('decision')}**（`{arb.get('basis')}`，"
                     f"置信度 {_fmt(arb.get('confidence'))}）：{arb.get('reason')}")
        lines.append('')

    lines += ['## 3. 分歧', '',
              '| 项目 | 值 | 说明 |', '| --- | --- | --- |',
              '| 裁判数 | 1 | 单裁判，每个维度一条判决 |',
              '| 维度内分差 spread | 未测 | 只有一条判决，referee 返回 `spread=None` |',
              f"| referee disagreement 标记 | "
              f"{_fmt((payload['runs'][0].get('arbitration') or {}).get('aggregate', {}).get('disagreement') if payload['runs'] else None)} "
              '| `false` 只表示没有第二份分数，不等于「评审意见一致」 |',
              f"| disagreement_dimensions | 空 | 结构性不可测，不是「没有分歧」 |",
              '',
              '要真正测量分歧，需要 ≥2 个独立裁判（不同模型家族）对同一交付各判一次；'
              '本轮按任务要求做多维度**单裁判**，因此不构造第二份分数。',
              '']

    lines += ['## 4. 成本与调用', '',
              f"- 请求模型：`{judge['model_requested']}`；{_serve_note(payload)}",
              f"- 调用次数：{totals['calls']}（成功交付 {totals['deliveries_judged']}、"
              f"失败 {totals['deliveries_failed']}；单条上限 {budget['max_attempts']} 次尝试）",
              f"- tokens：输入 {totals['prompt_tokens']}、输出 {totals['completion_tokens']}"
              f"（usage 完整上报：{totals['usage_reported']}）",
              f"- 估算成本：{_fmt(totals['cost_yuan'], 6)} 元；"
              f"预估价口径与上限见 `judges.json.budget`",
              f"- 价目口径：{jr.PRICE_NOTE}",
              f"- 失败分类：{totals['error_kinds'] or '无'}",
              '',
              '| 交付 | 调用 | 输入 tokens | 输出 tokens | 成本(元) | 耗时(ms) |',
              '| --- | --- | --- | --- | --- | --- |']
    for record in payload['runs']:
        judge_row = record.get('judge') or {}
        attempts = judge_row.get('attempts') or []
        tokens_in = sum(row.get('prompt_tokens') or 0 for row in attempts)
        tokens_out = sum(row.get('completion_tokens') or 0 for row in attempts)
        elapsed = sum(row.get('elapsed_ms') or 0 for row in attempts)
        lines.append(f"| `{record['delivery_id']}` | {len(attempts)} | {tokens_in} | "
                     f"{tokens_out} | {_fmt(judge_row.get('cost_yuan'), 6)} | {elapsed} |")
    lines.append('')

    failures = [record for record in payload['runs'] if not record.get('judged')]
    if failures:
        lines += ['## 5. 失败与未评分交付', '',
                  '| 交付 | 错误类型 | 说明 |', '| --- | --- | --- |']
        for record in failures:
            judge_row = record.get('judge') or {}
            lines.append(f"| `{record['delivery_id']}` | "
                         f"{judge_row.get('error_kind') or '—'} | "
                         f"{_failure_text(judge_row, record.get('load_error'))} |")
        lines.append('')
        lines.append('失败的交付**没有被补分**，其裁判意见在抽检包里标为「调用失败」；'
                     '失败原因已写入 `judges.json` 的 `judge.error_kind` 与 '
                     '`judge.attempts[].raw_sha256`（可对原始输出做指纹核对）。')
        lines.append('')

    lines += ['## 6. 与 G4 的关系（仍未满足）', '',
              '- G4 的门禁条件是 `review.human_reviewed_deliveries >= 10` 且 `reviewer` 非空，'
              '必须有真人署名；',
              '- 本轮产物是 `human-review/` **空白**抽检包（12 条），评审人/结论/理由/签名/日期全部留空；',
              '- 裁判分只能作为抽检时的参考信息，**不能**写进 `release/evidence.json` 充抵人工评审；',
              '- 因此 `ready_for_release` 仍为 `false`，阻断项仍是 G3 / G4。',
              '',
              '## 7. 复现', '',
              '```powershell',
              'python -X utf8 scripts/opseval_real_judge.py --dry-run   # 只算预算，不联网',
              'python -X utf8 scripts/opseval_real_judge.py --yes       # 真实调用 DeepSeek',
              '```',
              '',
              f"- 选择规则：{payload['selection']['rule']}",
              f"- 索引指纹：`{payload.get('index_fingerprint') or '—'}`",
              f"- 材料与判决全文：`judges.json`；抽检包：`human-review/`",
              '']
    return '\n'.join(lines) + '\n'


# ---------------------------------------------------------------------------
# human review packet (blank conclusions by design)
# ---------------------------------------------------------------------------

def _cell_text(value: Any, limit: int = 160) -> str:
    text = str(value if value is not None else '').replace('|', '/').replace('\n', ' ')
    text = ' '.join(text.split())
    return text if len(text) <= limit else text[:limit] + '…'


#: Human-readable label per judge error kind (the raw error goes in brackets).
KIND_LABELS = {
    jr.KIND_PARSE: '模型输出未通过严格 JSON 校验',
    jr.KIND_TRUNCATED: '输出被 max_tokens 截断，JSON 不完整',
    jr.KIND_RATE_LIMITED: '触发限流 429（按策略不重试）',
    jr.KIND_HTTP: '接口返回错误状态',
    jr.KIND_TRANSPORT: '连接或超时失败',
    jr.KIND_UNAVAILABLE: '凭证缺失或模型不可用',
    jr.KIND_INPUT: '输入不合法',
}


def _failure_text(judge_row: dict[str, Any], fallback: str = '') -> str:
    kind = judge_row.get('error_kind') or ''
    label = KIND_LABELS.get(kind, '裁判调用失败')
    detail = judge_row.get('error') or fallback or ''
    return f'{label}（技术细节：{detail}）' if detail else label


def _md_list(items: Any, *, limit: int = 8) -> list[str]:
    if not isinstance(items, (list, tuple)):
        return []
    rows: list[str] = []
    for item in list(items)[:limit]:
        if isinstance(item, dict):
            text = str(item.get('text') or '').strip()
            quote = str(item.get('quote') or '').strip()
            if text and quote and quote != text:
                rows.append(f'- 事实：{text}')
                rows.append(f'  - 逐字引文：{quote}')
            elif text or quote:
                rows.append(f'- {text or quote}')
        elif str(item).strip():
            rows.append(f'- {str(item).strip()}')
    return rows


def _review_case_markdown(record: dict[str, Any], delivery: dict[str, Any] | None,
                          case_no: str) -> str:
    event = (delivery or {}).get('event') or {}
    intel = (delivery or {}).get('intelligence') or {}
    card = (delivery or {}).get('signal_card') or {}
    checks = (delivery or {}).get('checks') or {}
    evidence = (delivery or {}).get('evidence') or {}
    judge_row = record.get('judge') or {}
    arb = record.get('arbitration') or {}
    aggregate = arb.get('aggregate') or {}

    lines = [f'# 人工抽检单 {case_no}：{record["delivery_id"]}', '',
             '> 本单由脚本生成，**结论区留空**。请真人评审独立阅读材料后填写并签名。',
             '> Agent 不得代填、不得代签；裁判分只是参考，不是评审结论。', '',
             '## 1. 交付摘要', '',
             '| 项目 | 内容 |', '| --- | --- |',
             f'| 交付 ID | `{record["delivery_id"]}` |',
             f'| 类型 | {record.get("kind") or "—"} |',
             f'| 状态 | {(delivery or {}).get("status") or "—"} |',
             f'| 事件标题 | {_cell_text(event.get("title") or record.get("title"), 200)} |',
             f'| 来源 | {_cell_text(event.get("source"), 120)} |',
             f'| 来源 URL | {_cell_text(event.get("url"), 200)} |',
             f'| 发布时间 | {_cell_text(event.get("published_at"), 60)} |',
             f'| 研究包 | {record.get("research_pack") or "无（仅交付内证据）"} |',
             f'| 交付文件 | `data/v4/deliveries/{record.get("delivery_path")}` |',
             '']
    summary = intel.get('summary') or intel.get('one_line') or card.get('quote') or ''
    if summary:
        lines += ['### 摘要原文（交付自述，未改写）', '', f'> {summary}', '']
    if intel.get('why_taptap'):
        lines += ['### 交付自己给出的 TapTap 判断', '', f'> {intel["why_taptap"]}', '']

    lines += ['## 2. 事实与来源', '']
    facts = intel.get('facts') or []
    if facts:
        for row in _md_list(facts, limit=10):
            lines.append(row)
    elif card.get('quote'):
        lines += [f'- 逐字引文：{card["quote"]}', '- 说明：信号卡只保留首行引文，不是事实包。']
    else:
        lines.append('- 交付未列出结构化事实。')
    lines.append('')
    unknowns = intel.get('unknowns') or card.get('unknowns') or []
    if unknowns:
        lines += ['### 交付自报的未解决项', '']
        lines += _md_list(unknowns, limit=8)
        lines.append('')
    lines += ['### 证据登记与自动检查', '',
              '| 项目 | 值 |', '| --- | --- |',
              f'| 来源 URL | {_cell_text(evidence.get("source_url"), 200)} |',
              f'| 原文标题 | {_cell_text(evidence.get("article_title"), 160)} |',
              f'| 采集时间 | {_cell_text(evidence.get("fetched_at"), 60)} |',
              f'| 自动检查全部通过 | {checks.get("passed")} |',
              f'| 引文支持 / 总数 | {checks.get("quote_supported")}/{checks.get("quote_total")} |']
    detail = checks.get('checks') if isinstance(checks.get('checks'), dict) else {}
    failed = sorted(key for key, value in detail.items() if value is False)
    lines.append(f'| 未通过检查项 | {"、".join(failed) if failed else "无"} |')
    risks = ((delivery or {}).get('review') or {}).get('risks') or []
    lines.append(f'| 交付自报风险 | {"、".join(risks) if risks else "无"} |')
    lines.append('')
    lines.append('> 自动检查通过 ≠ 事实正确。请自行核对引文是否真的支持结论、'
                 '来源是否为一手、是否把推测写成了事实。')
    lines.append('')

    lines += ['## 3. 裁判意见（Agent 生成，仅供参照）', '']
    if not record.get('judged'):
        lines += [f"- **裁判调用失败**：{_failure_text(judge_row, record.get('load_error'))}",
                  '- 该交付没有被补分，请完全依据材料自行评审。', '']
    else:
        lines += [f'- 裁判：`{judge_row.get("judge_id")}`（请求 `{judge_row.get("model")}`，'
                  f'服务端 `{judge_row.get("served_model") or "—"}`）；'
                  f'整体置信度 {_fmt(judge_row.get("confidence"), 2)}', '']
        lines += ['| 维度 | 0-4 分 | 裁判理由 |', '| --- | --- | --- |']
        for item in judge_row.get('scores') or []:
            label = jr.DIMENSION_LABELS.get(item['dimension'], item['dimension'])
            lines.append(f"| {item['dimension']}（{label}） | {item['raw_score']}/4 | "
                         f"{_cell_text(item['reason'], 220)} |")
        lines.append('')
        lines += [f"- 加权分 {_fmt(aggregate.get('overall_score'))}，"
                  f"覆盖率 {_fmt(aggregate.get('coverage'))}；"
                  f"裁决 **{arb.get('decision')}**（`{arb.get('basis')}`）："
                  f"{arb.get('reason')}", '']
        if judge_row.get('notes'):
            lines += [f'- 裁判备注：{judge_row["notes"]}', '']
    lines.append('> 单裁判：没有第二个裁判分，裁判间分歧未测。'
                 '裁判分低不等于不合格，裁判分高也不等于可以发布。')
    lines.append('')

    lines += ['## 4. 人工评审表（请填写）', '',
              '| 项目 | 填写 |', '| --- | --- |',
              '| 评审人（真实姓名/工号） |  |',
              '| 结论 | ☐ 通过　☐ 需修订　☐ 不通过 |',
              '| 理由（必填，指到具体事实/句子） |  |',
              '| 需要补充的证据 |  |',
              '| 是否允许进入发布评审 | ☐ 是　☐ 否 |',
              '| 签名 |  |',
              '| 日期 |  |',
              '',
              '### 评审自查（逐项勾选，不勾视为未完成）', '',
              '- [ ] 我逐条核对了引文是否在来源中逐字存在；',
              '- [ ] 我区分了「来源说的」与「交付推断的」；',
              '- [ ] 我确认交付没有把「未知」写成事实；',
              '- [ ] 我看过风险项，并判断是否触碰平台规则；',
              '- [ ] 以上结论由我本人给出，不是 Agent 代填。',
              '']
    return '\n'.join(lines) + '\n'


def write_human_review(out_dir: Path, payload: dict[str, Any],
                       deliveries: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Write the blank human-review packet; conclusions are never prefilled."""
    review_dir = out_dir / 'human-review'
    review_dir.mkdir(parents=True, exist_ok=True)
    index_rows: list[dict[str, Any]] = []
    runs = payload['runs']
    width = max(2, len(str(len(runs))))
    for position, record in enumerate(runs, 1):
        case_no = str(position).zfill(width)
        filename = f"case-{case_no}-{record['delivery_id']}.md"
        delivery = deliveries.get(record['delivery_id'])
        text = _review_case_markdown(record, delivery, case_no)
        atomic_write_text(review_dir / filename, text)
        judge_row = record.get('judge') or {}
        arb = record.get('arbitration') or {}
        index_rows.append({
            'case_no': case_no,
            'delivery_id': record['delivery_id'],
            'file': filename,
            'kind': record.get('kind'),
            'judged': bool(record.get('judged')),
            'judge_decision': arb.get('decision'),
            'judge_basis': arb.get('basis'),
            'judge_overall_score': ((arb.get('aggregate') or {}).get('overall_score')),
            'judge_calls': judge_row.get('calls') or 0,
            'filled': False,
            'reviewer': '',
            'conclusion': '',
        })

    sheet = ['# 人工抽检汇总表（V4.24 真实裁判评测）', '',
             f"- 生成时间：{payload['generated_at']}",
             f'- 抽检条数：**{len(index_rows)}**',
             '- 结论列全部留空，由真人评审逐条填写并签名。',
             '- 裁判列是 Agent 代理信号，**不是**评审结论，不能代替评审人判断。', '',
             '| 编号 | 交付 | 类型 | 裁判裁决 | 裁判加权分 | 评审人 | 结论 | 理由 | 签名 | 日期 |',
             '| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |']
    for row in index_rows:
        sheet.append(
            f"| {row['case_no']} | `{row['delivery_id']}` | {row['kind']} | "
            f"{row['judge_decision'] or '—'} | "
            f"{_fmt(row['judge_overall_score'])} |  |  |  |  |  |")
    sheet += ['', '## 使用方式', '',
              '1. 按编号打开 `human-review/case-XX-<交付ID>.md`，只读材料部分；',
              '2. 独立核对引文与来源，不要先看裁判分再决定（避免锚定）；',
              '3. 在每张单的「人工评审表」填写评审人/结论/理由/签名/日期；',
              '4. 全部签完后由**人**把条数与评审人写进 `release/evidence.json` 的 '
              '`review` 段，再跑 `scripts/v4_release_gate.py`；',
              '5. 本目录下的任何文件都不由脚本回填结论。', '',
              '## 边界', '',
              '- 抽检包为空表：脚本不会写结论、不会代签、不会修改 `release/evidence.json`；',
              '- `G4` 在有人签完并登记之前**仍未满足**；',
              '- 裁判分只用于提示可能的薄弱点，不作为通过依据。', '']
    atomic_write_text(review_dir / 'REVIEW-SHEET.md', '\n'.join(sheet) + '\n')

    manifest = {
        'schema': 'opseval-human-review-packet-v0.1',
        'run_id': RUN_ID,
        'generated_at': payload['generated_at'],
        'cases': len(index_rows),
        'filled_cases': 0,
        'agent_filled_fields': [],
        'blank_fields': ['reviewer', 'conclusion', 'reason', 'signature', 'date'],
        'conclusion_options': ['通过', '需修订', '不通过'],
        'g4_satisfied': False,
        'note': ('空白抽检包：结论/评审人/签名/日期由真人填写；'
                 'Agent 不代填、不代签、不改 release/evidence.json'),
        'files': index_rows,
    }
    atomic_write_json(review_dir / 'index.json', manifest)
    atomic_write_text(review_dir / 'README.md', '\n'.join([
        '# human-review：V4.24 人工抽检包', '',
        f'- 抽检条数：{len(index_rows)}（每条一份 `case-*.md`）',
        '- `REVIEW-SHEET.md`：汇总表（结论列留空）',
        '- `index.json`：机器可读清单（`filled=false`）', '',
        '## 规则', '',
        '1. **结论、评审人、理由、签名、日期一律留空**，由真人手写/填写；',
        '2. Agent 不得代替评审，也不得把模型输出写成人工意见；',
        '3. 填完后由人登记到 `release/evidence.json`（`review.human_reviewed_deliveries` '
        '与 `review.reviewer`），本脚本不写该文件；',
        '4. 未登记前 `G4` 仍为 fail。', '']))
    return manifest


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------

def _print_dry_run(selection: dict[str, Any], budget: dict[str, Any],
                   cases: list[dict[str, Any]], args: argparse.Namespace) -> None:
    print('=' * 78)
    print(f'V4.24 真实裁判评测 / {RUN_ID} —— DRY RUN（不联网、不调用模型）')
    print('=' * 78)
    print(f'候选交付 {selection["candidates"]} 条，选中 {selection["selected"]} 条'
          f'（其中有研究包 {selection["with_research_pack"]} 条）')
    print(f'选择规则：{selection["rule"]}')
    for case in cases:
        state = f'{case["material"].chars} 字符' if case['material'] else '加载失败'
        pack = 'pack' if case['research_pack'] else 'no-pack'
        print(f'  - {case["delivery_id"]:<42} {case["kind"]:<12} {pack:<8} {state}')
    print('-' * 78)
    print(f'调用数：最少 {budget["calls_min"]} 次，最多 {budget["calls_max"]} 次'
          f'（单条最多 {budget["max_attempts"]} 次尝试）')
    print(f'输入 tokens 预估：{budget["prompt_tokens_estimated"]}；'
          f'输出 tokens 上限：{budget["output_tokens_worst"]}')
    print(f'成本预估上限：{budget["estimated_cost_worst_yuan"]} 元'
          f'（输入 {budget["prices"]["input_yuan_per_m"]} 元/百万，'
          f'输出 {budget["prices"]["output_yuan_per_m"]} 元/百万）')
    print(f'硬上限：--max-calls {args.max_calls}，--budget-yuan {args.budget_yuan}')
    print(f'价目口径：{budget["price_note"]}')
    print('-' * 78)
    if budget['unloadable_deliveries']:
        print(f'⚠ 加载失败的交付（不会评分）：{budget["unloadable_deliveries"]}')
    print('这是 dry-run：没有产生任何 API 调用，也没有写 judges.json / report.md。')
    print('真实运行需要显式加 --yes，并会先打印与上面相同的预估。')
    print('=' * 78)


def _check_budget(budget: dict[str, Any], args: argparse.Namespace) -> list[str]:
    problems: list[str] = []
    if budget['calls_max'] > args.max_calls:
        problems.append(f'最坏调用数 {budget["calls_max"]} 超过 --max-calls {args.max_calls}')
    worst = budget['estimated_cost_worst_yuan']
    if worst is not None and worst > args.budget_yuan:
        problems.append(f'预估成本上限 {worst} 元超过 --budget-yuan {args.budget_yuan}')
    return problems


def rebuild_human_review(out_dir: Path, args: argparse.Namespace) -> int:
    """Rebuild ``report.md`` + the blank packet from an existing ``judges.json``.

    Useful after wording changes, or to hand the packet to a reviewer without
    re-running (and re-paying for) the judge.  No model is called and
    ``judges.json`` is never modified.
    """
    payload_path = out_dir / 'judges.json'
    if not payload_path.is_file():
        print(f'找不到 {payload_path}；先跑一次真实评测或不做重建。')
        return 2
    payload = json.loads(payload_path.read_text(encoding='utf-8'))
    adapter = load_adapter()
    deliveries: dict[str, dict[str, Any]] = {}
    skipped: list[str] = []
    for record in payload.get('runs') or []:
        relative = record.get('delivery_path')
        if not relative:
            skipped.append(str(record.get('delivery_id')))
            continue
        try:
            deliveries[record['delivery_id']] = adapter.delivery(relative)
        except (FileNotFoundError, ValueError):
            skipped.append(str(record.get('delivery_id')))
    atomic_write_text(out_dir / 'report.md', render_report(payload))
    manifest = write_human_review(out_dir, payload, deliveries)
    print(f'已重建 {out_dir / "report.md"}')
    print(f'已重建抽检包：{out_dir / "human-review"}（{manifest["cases"]} 条，结论留空）')
    if skipped:
        print(f'⚠ 这些交付的 delivery.json 读不到，抽检单只含裁判意见：{skipped}')
    print('未调用任何模型，未修改 judges.json / release/evidence.json。')
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='V4.24 真实裁判评测（DeepSeek 多维度单裁判 + referee 仲裁 + 人工抽检包）')
    parser.add_argument('--dry-run', action='store_true',
                        help='只做选择与预算检查，不调用模型（默认行为）')
    parser.add_argument('--yes', action='store_true',
                        help='确认真实调用（会花钱）；不加即 dry-run')
    parser.add_argument('--limit', type=int, default=DEFAULT_LIMIT,
                        help=f'选中的交付数（默认 {DEFAULT_LIMIT}，最少 {MIN_LIMIT}）')
    parser.add_argument('--model', default=jr.DEFAULT_MODEL, help='请求的模型 id')
    parser.add_argument('--judge-id', default='', help='裁判标识（默认同 --model）')
    parser.add_argument('--max-attempts', type=int, default=jr.DEFAULT_MAX_ATTEMPTS)
    parser.add_argument('--max-tokens', type=int, default=jr.DEFAULT_MAX_TOKENS)
    parser.add_argument('--timeout', type=float, default=jr.DEFAULT_TIMEOUT)
    parser.add_argument('--pause', type=float, default=DEFAULT_PAUSE,
                        help='两次调用之间的停顿秒数')
    parser.add_argument('--max-calls', type=int, default=DEFAULT_MAX_CALLS)
    parser.add_argument('--budget-yuan', type=float, default=DEFAULT_BUDGET_YUAN)
    parser.add_argument('--out', default=str(DEFAULT_OUT))
    parser.add_argument('--no-human-review', action='store_true',
                        help='不生成 human-review/ 抽检包')
    parser.add_argument('--rebuild-human-review', action='store_true',
                        help='只从已有 judges.json 重建 human-review/ 抽检包，不调用模型')
    args = parser.parse_args(argv)

    if args.rebuild_human_review:
        return rebuild_human_review(Path(args.out), args)

    if args.limit < MIN_LIMIT:
        print(f'拒绝运行：--limit 至少 {MIN_LIMIT} 条（G4 需要 ≥10 条人工抽检）')
        return 2
    live = bool(args.yes) and not args.dry_run
    out_dir = Path(args.out)

    try:
        adapter = load_adapter()
        entries = adapter.entries()
    except FileNotFoundError as exc:
        print(f'找不到 V4 交付索引：{exc}')
        return 2
    packs = research_pack_dirs()
    chosen = select_entries(entries, limit=args.limit, packs=packs)
    if len(chosen) < args.limit:
        print(f'警告：只选到 {len(chosen)} 条交付（请求 {args.limit} 条）')
    if len(chosen) < MIN_LIMIT:
        print(f'拒绝运行：有效交付不足 {MIN_LIMIT} 条')
        return 2
    selection = selection_report(entries, chosen, packs)
    cases = build_cases(adapter, chosen, packs)
    loaded = [case for case in cases if case['loaded']]
    if len(loaded) < MIN_LIMIT:
        print(f'拒绝运行：可加载交付只有 {len(loaded)} 条（需 ≥{MIN_LIMIT}）')
        return 2
    budget = budget_for(cases, max_attempts=args.max_attempts,
                        max_tokens=args.max_tokens)
    args.index_fingerprint = adapter.fingerprint() if hasattr(adapter, 'fingerprint') else ''

    if not live:
        _print_dry_run(selection, budget, cases, args)
        out_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(out_dir / 'dry-run.json', {
            'schema': SCHEMA,
            'run_id': RUN_ID,
            'mode': 'dry_run',
            'generated_at': _now(),
            'selection': selection,
            'budget': budget,
            'judge': {'model_requested': args.model,
                      'judge_id': args.judge_id or args.model,
                      'dimensions': [name for name, _ in jr.DIMENSIONS],
                      'max_attempts': args.max_attempts,
                      'max_tokens': args.max_tokens},
            'network_calls': 0,
            'boundary': dict(BOUNDARY),
            'note': 'dry-run：未调用任何模型，未写 judges.json / report.md',
        })
        print(f'dry-run 预算已写入：{out_dir / "dry-run.json"}')
        return 0

    problems = _check_budget(budget, args)
    caller = jr.DeepSeekJudgeCaller(model=args.model)
    ready, reason = caller.available()
    if not ready:
        print(f'拒绝真实运行：{reason}')
        return 2
    print('=' * 78)
    print(f'即将真实调用 DeepSeek：{budget["calls_min"]}–{budget["calls_max"]} 次调用，'
          f'预估成本上限 {budget["estimated_cost_worst_yuan"]} 元')
    print(f'请求模型：{args.model}；价目口径：{budget["price_note"]}')
    if problems:
        for problem in problems:
            print(f'✗ {problem}')
        print('预算检查未通过，拒绝运行（用 --max-calls / --budget-yuan 显式放宽）。')
        return 2
    print('预算检查通过，开始调用 …')
    print('=' * 78)

    outcomes = judge_cases(caller, cases, args=args)
    if not outcomes:
        print('没有可评分的交付，未写报告。')
        return 3
    arbitrations = arbitrate_outcomes(outcomes)
    payload = build_run_payload(cases=cases, outcomes=outcomes,
                                arbitrations=arbitrations, selection=selection,
                                budget=budget, args=args)
    out_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_json(out_dir / 'judges.json', payload)
    atomic_write_text(out_dir / 'report.md', render_report(payload))

    review_manifest = None
    if not args.no_human_review:
        deliveries = {case['delivery_id']: case['delivery'] for case in cases
                      if case['delivery']}
        review_manifest = write_human_review(out_dir, payload, deliveries)

    totals = payload['totals']
    print('-' * 78)
    print(f'真实运行完成：{totals["deliveries_judged"]}/{totals["deliveries_selected"]} '
          f'条评分成功，调用 {totals["calls"]} 次，'
          f'成本 {_fmt(totals["cost_yuan"], 6)} 元，失败 {totals["error_kinds"] or "无"}')
    print(f'裁决分布：{totals["decisions"]}')
    print(f'输出：{out_dir / "judges.json"}')
    print(f'      {out_dir / "report.md"}')
    if review_manifest:
        print(f'抽检包：{out_dir / "human-review"}（{review_manifest["cases"]} 条，结论留空）')
    print('边界：代理信号，不是人工评审；G4 仍未满足。')
    return 0 if totals['deliveries_failed'] == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
