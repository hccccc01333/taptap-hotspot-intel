"""V4.10 OpsEval A/B/C/D 四组知识上下文评测（联网，手动运行）。

同一批线索、同一个模型、同一段系统提示词与同一套确定性评分，**只改上下文构造**：

- A 无知识；B 普通文档 RAG 近似；C 结构化知识 + 真实案例；D 完整引擎 + 动态上下文。

上下文本身由 :mod:`business_knowledge.experiment` 构造（纯函数、可离线单测），本脚本只负责
拼提示词、调用模型、用 :mod:`business_knowledge.evaluation` 打分并落盘。

用法::

    python -X utf8 scripts/knowledge_abcd_eval.py --limit 10 --repeats 1 \
        --out docs_local/evaluations/v4.10-abcd-20261204
    python -X utf8 scripts/knowledge_abcd_eval.py --dry-run --limit 4     # 不联网，验证管线
    python -X utf8 scripts/knowledge_abcd_eval.py --rescore <runs.json>   # 只重算评分

边界：

- 线索集与评分口径复用 ``scripts/knowledge_ab_eval.py``（20 条，其中 16 条人工构造）；
- 单次运行、每格 ``--repeats`` 次，没有置信区间，**不是统计显著实验**；
- 语义质量、创意可执行性仍需人工评审；机制词/引用数/禁语都是机械判定，不证明判断正确；
- 调用异常与超时按原样记录，不补跑、不把失败行从分母里剔掉；
- 默认 ``--max-calls 60``，计划的调用数超过上限直接拒绝运行，避免误触发大额计费。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
for _path in (ROOT, ROOT / 'scripts'):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from business_knowledge.evaluation import score_response, summarize  # noqa: E402
from business_knowledge.experiment import (ARMS, ARM_LABELS, ARM_MAX_CHARS,  # noqa: E402
                                           build_context, context_stats,
                                           infer_stage, knowledge_refs)
from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402
from knowledge_ab_eval import SAMPLES, SYSTEM  # noqa: E402  (复用同一线索集与提示词骨架)

TZ = timezone(timedelta(hours=8))
SCHEMA = 'v4.10-knowledge-abcd-v0.1'
BASE_URL = 'https://api.deepseek.com'
#: 本轮预算上限：10 条线索 × 4 组 × 1 轮 = 40 次调用，留出余量到 60。
MAX_CALLS = 60
#: 任务给定的花费上限（元）。超出时报告里显式写出来，不静默改口径。
PLAN_BUDGET_YUAN = 0.4
#: B/C/D 共用同一句注入前缀——组间差异只能来自上下文内容，不能来自提示词措辞。
INJECTION_PREFIX = '以下是可参考的 TapTap 业务资料（不是平台内部数据，不能当成效果承诺）：'

#: DeepSeek Flash 高峰单价（docs/V3-可复现对照实验.md 记录的口径），只用于估算，不是账单。
INPUT_PRICE_YUAN_PER_M = 2.0
OUTPUT_PRICE_YUAN_PER_M = 8.0
PRICE_NOTE = ('按 DeepSeek Flash 高峰未缓存输入 2 元/百万 tokens、输出 8 元/百万 tokens 估算；'
              '闲时与缓存命中更便宜，实际账单以供应商为准')

#: 报告里的四组定义（与 business_knowledge.experiment 的实现一一对应）。
ARM_DEFINITIONS = {
    'A': ('无知识：不注入任何上下文', '无'),
    'B': ('普通文档 RAG 近似：单元与案例压成散文段落，无 id / 无阶段标注 / 无约束字段', '无'),
    'C': ('结构化知识 + 真实案例：knowledge_id + 适用阶段 + 约束，另加案例摘要',
          'knowledge_id / case_id'),
    'D': ('完整引擎 + 动态上下文：按线索阶段检索的结构化单元 + 需求观察（标注非代表性）+ 案例',
          'knowledge_id / need_id / case_id'),
}


def _key() -> str:
    from intelligence.llm import PROVIDERS, provider_key  # noqa: PLC0415

    return provider_key(PROVIDERS['deepseek']) or ''


def _user_prompt(sample: dict[str, Any]) -> str:
    return ('线索：\n' + json.dumps({'title': sample['title'], 'brief': sample['brief']},
                                   ensure_ascii=False) + '\n请输出 JSON。')


def _compose(sample: dict[str, Any], context: str) -> str:
    parts = [SYSTEM]
    if context:
        parts.append(INJECTION_PREFIX + '\n' + context)
    parts.append(_user_prompt(sample))
    return '\n\n'.join(parts)


def _dry_text(sample: dict[str, Any]) -> str:
    return json.dumps({
        'stage': sample['reference_stage'], 'plan': [
            {'action': '动作', 'mechanism': '首页推荐', 'constraint': '仅首次'},
            {'action': '动作', 'mechanism': '预约里程碑', 'constraint': '最多 3 档'},
            {'action': '动作', 'mechanism': '活动中心', 'constraint': '审核 2 日'}],
        'risks': ['曝光不等于转化'], 'confidence': 0.5}, ensure_ascii=False)


class UsageTracker:
    """记录 HTTP 请求次数与 token；凭证只在客户端内部使用，不打印、不落盘。"""

    def __init__(self) -> None:
        self.requests = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.usage_missing = 0

    def poster(self, url: str, headers: dict[str, str], body: dict[str, Any],
               timeout: float) -> tuple[int, str]:
        import requests  # 与 research.model_client 的默认 poster 一样按需导入

        response = requests.post(url, json=body, headers=headers, timeout=timeout)
        self.requests += 1
        if response.status_code == 200:
            try:
                payload = json.loads(response.text)
            except ValueError:
                payload = {}
            usage = payload.get('usage') if isinstance(payload, dict) else None
            if isinstance(usage, dict) and usage:
                self.prompt_tokens += int(usage.get('prompt_tokens') or 0)
                self.completion_tokens += int(usage.get('completion_tokens') or 0)
            else:
                self.usage_missing += 1
        return response.status_code, response.text

    def as_dict(self, *, planned: int, ok: int, failed: int) -> dict[str, Any]:
        return {'planned': planned, 'http_requests': self.requests,
                'ok': ok, 'failed': failed, 'usage_missing': self.usage_missing}


def _cost(prompt_tokens: int, completion_tokens: int) -> dict[str, Any]:
    cost_in = prompt_tokens / 1_000_000 * INPUT_PRICE_YUAN_PER_M
    cost_out = completion_tokens / 1_000_000 * OUTPUT_PRICE_YUAN_PER_M
    return {'input_yuan': round(cost_in, 4), 'output_yuan': round(cost_out, 4),
            'total_yuan': round(cost_in + cost_out, 4), 'assumption': PRICE_NOTE}


def _call(client: Any, prompt: str, timeout: float) -> tuple[str, float, str]:
    started = time.monotonic()
    try:
        text = client.complete(prompt, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - 评测需要记录失败而不是中断
        return '', round(time.monotonic() - started, 2), f'{type(exc).__name__}: {exc}'
    return text, round(time.monotonic() - started, 2), ''


def _context_rows(rows: Sequence[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    by_arm: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        by_arm.setdefault(row.get('arm', ''), []).append(row)
    result: dict[str, dict[str, Any]] = {}
    for arm, items in sorted(by_arm.items()):
        stats = context_stats([int(item.get('context_chars') or 0) for item in items])
        result[arm] = {'label': items[0].get('context_label') or arm,
                       'budget': ARM_MAX_CHARS.get(arm, 0),
                       'mean_chars': stats['mean'], 'min_chars': stats['min'],
                       'max_chars': stats['max'],
                       'ids_total': sum(int(item.get('context_ids') or 0) for item in items)}
    return result


def _stage_inference(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    seen: dict[str, list[str]] = {}
    for row in rows:
        sample = str(row.get('sample') or '')
        seen.setdefault(sample, [str(row.get('inferred_stage') or ''),
                                 str(row.get('reference_stage') or '')])
    pairs = [{'sample': sample, 'inferred': value[0], 'reference': value[1],
              'match': value[0] == value[1]} for sample, value in sorted(seen.items())]
    matched = sum(1 for item in pairs if item['match'])
    return {'rows': pairs, 'matched': matched, 'n': len(pairs),
            'note': ('infer_stage 只看线索 title/brief 的关键词，不读 reference_stage；'
                     '一致度只用于说明 D 组过滤依据，不能当成通用阶段识别准确率')}


def _build_summary(rows: Sequence[dict[str, Any]], meta: dict[str, Any], *,
                   rescored_from: str = '') -> dict[str, Any]:
    arms = summarize([row['score'] for row in rows])['arms']
    summary: dict[str, Any] = {
        'schema': SCHEMA,
        'at': meta.get('at'),
        'model': meta.get('model'),
        'base_url': meta.get('base_url', BASE_URL),
        'dry_run': bool(meta.get('dry_run')),
        'clues': meta.get('clues') or {},
        'repeats': meta.get('repeats'),
        'rows': len(rows),
        'arms': arms,
        'contexts': _context_rows(rows),
        'stage_inference': _stage_inference(rows),
        'calls': meta.get('calls') or {},
        'usage': meta.get('usage') or {},
        'cost': meta.get('cost') or {},
        'note': ('单次运行、人工构造线索为主、非统计显著的对照；确定性评分只覆盖结构与关键词，'
                 '语义质量需人工评审；C/D 的差异只是上下文构造，提示词/模型/评分完全一致'),
    }
    if rescored_from:
        summary['rescored_from'] = rescored_from
        summary['rescored_at'] = datetime.now(TZ).isoformat(timespec='seconds')
    return summary


def _report(summary: dict[str, Any], rows: Sequence[dict[str, Any]]) -> str:
    clues = summary.get('clues') or {}
    calls = summary.get('calls') or {}
    usage = summary.get('usage') or {}
    cost = summary.get('cost') or {}
    inference = summary.get('stage_inference') or {}
    used = clues.get('used', 0)
    synthetic = clues.get('synthetic_used', 0)
    lines = [
        '# V4.10 OpsEval A/B/C/D 四组知识上下文评测报告', '',
        f"- 时间：{summary.get('at')}",
        f"- 模型：`{summary.get('model')}`（同一模型、同一段系统提示词）",
        f"- 线索：`scripts/knowledge_ab_eval.py` 的 {clues.get('available', 0)} 条中取前 "
        f"{used} 条（其中人工构造 {synthetic} 条）",
        f"- 规模：{used} 条 × {summary.get('repeats')} 轮 × {len(ARMS)} 组 = "
        f"{summary.get('rows')} 行；实际 HTTP 请求 {calls.get('http_requests', 0)} 次"
        f"（计划 {calls.get('planned', 0)} 次）",
        '- 性质：**单次运行、人工构造线索为主、非统计显著**；语义质量未做人工评审。']
    if summary.get('dry_run'):
        lines.append('- **dry-run**：以下回答是脚本里的固定 JSON，不是模型输出，'
                     '只用于验证管线，不能当成实验结果。')
    lines += [
        '', '## 四组定义', '',
        '| 组 | 注入内容 | 是否带 id | 字符预算 | 实测上下文字符（均/最小/最大） | 上下文内 id 总数 |',
        '| --- | --- | --- | --- | --- | --- |',
    ]
    contexts = summary.get('contexts') or {}
    for arm in ARMS:
        described, had_id = ARM_DEFINITIONS.get(arm, ('', ''))
        data = contexts.get(arm) or {}
        lines.append(f"| {arm} | {described} | {had_id} | {data.get('budget', ARM_MAX_CHARS[arm])} | "
                     f"{data.get('mean_chars', 0)} / {data.get('min_chars', 0)} / "
                     f"{data.get('max_chars', 0)} | {data.get('ids_total', 0)} |")

    lines += ['', '## 汇总（确定性评分）', '',
              '| 组 | n | 有效 JSON | 阶段匹配 | 平均步骤 | 有约束 | 平均机制词 | '
              '引用 knowledge 条次 | 风险禁语 | 平均字数 |',
              '| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |']
    for arm, data in summary.get('arms', {}).items():
        match = '-' if data['stage_match_rate'] is None else f"{data['stage_match_rate']:.0%}"
        lines.append(
            f"| {arm} | {data['n']} | {data['valid_json_rate']:.0%} | {match} | "
            f"{data['avg_plan_steps']} | {data['constraints_rate']:.0%} | "
            f"{data['avg_mechanism_terms']} | {data['knowledge_refs_total']} | "
            f"{data['risk_hits']} | {data.get('avg_chars', 0)} |")

    lines += ['', '## D 组的阶段过滤依据（关键词推断，不读参考标注）', '',
              f"- 与参考阶段一致：{inference.get('matched', 0)}/{inference.get('n', 0)}"
              '（规则在既有线索上校准过，一致度高本身是过拟合风险，不是准确率证书）',
              '', '| 线索 | 参考阶段 | 推断阶段 | 一致 |', '| --- | --- | --- | --- |']
    for item in inference.get('rows', []):
        lines.append(f"| {item['sample']} | {item['reference']} | {item['inferred']} | "
                     f"{'是' if item['match'] else '否'} |")

    lines += ['', '## 逐条结果', '',
              '| 线索 | 轮 | 组 | 输出阶段 | 参考阶段 | 推断阶段 | 匹配 | 步骤 | 机制词 | '
              '引用数 | 风险 | 上下文字符 | 错误 |',
              '| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |']
    for row in rows:
        score = row.get('score') or {}
        mark = '*' if row.get('synthetic') else ''
        lines.append(
            f"| {row.get('sample')}{mark} | {int(row.get('repeat') or 0) + 1} | {row.get('arm')} | "
            f"{score.get('stage') or '-'} | {row.get('reference_stage')} | "
            f"{row.get('inferred_stage') or '-'} | "
            f"{_yes_no(score.get('stage_matches_reference'))} | "
            f"{score.get('plan_steps', 0)} | {score.get('mechanism_count', 0)} | "
            f"{len(score.get('knowledge_refs') or [])} | {score.get('risk_count', 0)} | "
            f"{row.get('context_chars', 0)} | {row.get('error') or ''} |")

    failures = [row for row in rows if row.get('error')]
    lines += ['', '## 失败与异常', '']
    if failures:
        lines += ['按原样记录，**不补跑**，失败行保留在分母里：', '',
                  '| 线索 | 组 | 错误 |', '| --- | --- | --- |']
        for row in failures:
            lines.append(f"| {row.get('sample')} | {row.get('arm')} | {row.get('error')} |")
    else:
        lines.append('本轮没有调用异常或超时。')

    lines += ['', '## 调用量与花费（估算，不是账单）', '',
              f"- 计划调用 {calls.get('planned', 0)} 次，实际 HTTP 请求 {calls.get('http_requests', 0)} 次"
              f"（含客户端对 429/5xx 的 1 次内部重试）；成功 {calls.get('ok', 0)} 行，"
              f"失败 {calls.get('failed', 0)} 行",
              f"- tokens：输入 {usage.get('prompt_tokens', 0)}，输出 {usage.get('completion_tokens', 0)}"
              f"（缺 usage 的响应 {calls.get('usage_missing', 0)} 个）",
              f"- 估算费用：{cost.get('total_yuan', 0)} 元"
              f"（输入 {cost.get('input_yuan', 0)} + 输出 {cost.get('output_yuan', 0)}）",
              f"- 任务预算：≤{MAX_CALLS} 次、≤{PLAN_BUDGET_YUAN} 元；本轮 {calls.get('http_requests', 0)} 次、"
              f"估算 {cost.get('total_yuan', 0)} 元"
              + ('——**超出预算估算**：输出 token（含推理）高于预估；未补跑、未删样本、未改口径。'
                 if float(cost.get('total_yuan') or 0) > PLAN_BUDGET_YUAN else '，未超预算。'),
              f"- 口径：{cost.get('assumption', '')}", '',
              '## 结论边界', '',
              f"- 线索 {used} 条里 {synthetic} 条是人工构造的练习线索，不是真实事件抽样；",
              f"- 每格只有 {summary.get('repeats')} 次运行，没有置信区间，"
              '**不能宣称统计显著、也不能当长期胜负**；',
              '- 确定性评分只看能否解析 JSON、阶段是否与人工参考一致、步骤数、机制词、'
              'knowledge_id 引用与风险禁语；语义质量、创意可执行性未做人工评审；',
              '- C/D 与 A/B 的差别只是上下文构造：系统提示词、模型、评分口径完全相同；',
              '- D 的阶段过滤来自关键词推断，不是平台真实感知；推断规则在既有线索上校准过；',
              '- 每组字符预算递增，上下文体积本身是混杂变量，不能把差异全归给结构；',
              '- 机制词是关键词命中，引用数只证明「照抄了 id」，不证明用对了机制；',
              '- 上下文可由 `business_knowledge.experiment.build_context` 逐字复现（纯函数）。', '',
              '## 复现', '',
              '```powershell',
              'python -X utf8 scripts/knowledge_abcd_eval.py --limit 10 --repeats 1 '
              f"--out {summary.get('out') or 'docs_local/evaluations/v4.10-abcd-20261204'}",
              'python -X utf8 scripts/knowledge_abcd_eval.py --rescore <runs.json> --out <新目录>',
              '```']
    return '\n'.join(lines)


def _yes_no(value: Any) -> str:
    if value is None:
        return '-'
    return '是' if value else '否'


def _write_outputs(out: Path, rows: Sequence[dict[str, Any]],
                   summary: dict[str, Any]) -> None:
    atomic_write_json(out / 'runs.json', {'schema': SCHEMA, 'rows': list(rows)})
    atomic_write_json(out / 'summary.json', summary)
    atomic_write_text(out / 'report.md', _report(summary, rows))


def _rescore(path: Path, out: Path) -> int:
    """用当前评分器重算既有 runs.json（不重新调用模型）。"""
    payload = json.loads(path.read_text(encoding='utf-8'))
    summary_path = path.parent / 'summary.json'
    old = (json.loads(summary_path.read_text(encoding='utf-8'))
           if summary_path.is_file() else {})
    rows: list[dict[str, Any]] = []
    for row in payload.get('rows') or []:
        score = score_response(row.get('raw', ''), arm=row.get('arm', ''),
                               reference_stage=row.get('reference_stage'))
        rows.append({**row, 'score': score})
    meta = {key: old.get(key) for key in ('at', 'model', 'base_url', 'dry_run', 'clues',
                                          'repeats', 'calls', 'usage', 'cost')}
    summary = _build_summary(rows, meta, rescored_from=str(path))
    summary['out'] = str(out)
    out.mkdir(parents=True, exist_ok=True)
    _write_outputs(out, rows, summary)
    print(json.dumps({'summary': summary['arms'], 'out': str(out)}, ensure_ascii=False))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='V4.10 OpsEval A/B/C/D 四组知识上下文评测（联网）')
    parser.add_argument('--out', default='docs_local/evaluations/v4.10-abcd-'
                                         + datetime.now(TZ).strftime('%Y%m%d'))
    parser.add_argument('--model', default='deepseek-flash')
    parser.add_argument('--limit', type=int, default=0, help='只跑前 N 条线索')
    parser.add_argument('--repeats', type=int, default=1,
                        help='每条线索每组重复次数（默认 1；>1 会产生更多模型计费）')
    parser.add_argument('--timeout', type=float, default=90.0)
    parser.add_argument('--dry-run', action='store_true', help='不联网，用固定回答验证管线')
    parser.add_argument('--rescore', default='',
                        help='用既有 runs.json 重算评分，不调用模型')
    parser.add_argument('--max-calls', type=int, default=MAX_CALLS,
                        help=f'计划调用数上限（默认 {MAX_CALLS}），超过直接拒绝运行')
    args = parser.parse_args(argv)
    if args.repeats < 1:
        print('--repeats 必须 >= 1', file=sys.stderr)
        return 2
    if args.limit < 0:
        print('--limit 不能为负', file=sys.stderr)
        return 2

    if args.rescore:
        return _rescore(Path(args.rescore), Path(args.out))

    samples = list(SAMPLES)
    if args.limit and args.limit > 0:
        samples = samples[:args.limit]
    planned = len(samples) * len(ARMS) * args.repeats
    if args.max_calls >= 0 and planned > args.max_calls:
        print(f'计划调用 {planned} 次，超过 --max-calls {args.max_calls}：'
              '请调小 --limit/--repeats 或显式放宽上限', file=sys.stderr)
        return 4

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    synthetic = sum(1 for sample in samples if sample['synthetic'])
    meta: dict[str, Any] = {
        'at': datetime.now(TZ).isoformat(timespec='seconds'),
        'model': args.model,
        'base_url': BASE_URL,
        'dry_run': args.dry_run,
        'repeats': args.repeats,
        'clues': {'source': 'scripts/knowledge_ab_eval.SAMPLES',
                  'available': len(SAMPLES), 'used': len(samples),
                  'synthetic_used': synthetic},
    }

    tracker = UsageTracker()
    client = None
    if not args.dry_run:
        key = _key()
        if not key:
            print('未配置 DeepSeek 凭证：设置 DEEPSEEK_API_KEY 后重试', file=sys.stderr)
            return 3
        from research.model_client import OpenAICompatibleClient  # noqa: PLC0415

        client = OpenAICompatibleClient(base_url=BASE_URL, model=args.model, api_key=key,
                                        timeout=args.timeout, retries=1,
                                        poster=tracker.poster)

    rows: list[dict[str, Any]] = []
    ok = failed = 0
    for repeat in range(args.repeats):
        for sample in samples:
            inferred = infer_stage(sample)
            for arm in ARMS:
                label, context = build_context(arm, clue=sample)
                prompt = _compose(sample, context)
                if args.dry_run:
                    text, elapsed, error = _dry_text(sample), 0.0, ''
                else:
                    text, elapsed, error = _call(client, prompt, args.timeout)
                score = score_response(text, arm=arm,
                                       reference_stage=sample['reference_stage'])
                if error:
                    failed += 1
                else:
                    ok += 1
                rows.append({
                    'sample': sample['id'], 'arm': arm, 'repeat': repeat,
                    'synthetic': sample['synthetic'],
                    'reference_stage': sample['reference_stage'],
                    'inferred_stage': inferred, 'context_label': label,
                    'context_chars': len(context), 'context_ids': len(knowledge_refs(context)),
                    'prompt_chars': len(prompt), 'elapsed_s': elapsed,
                    'error': error, 'score': score, 'raw': text})
                print(f"r{repeat + 1} {sample['id']} {arm}: ctx={len(context)} "
                      f"valid={score['valid_json']} stage={score['stage']} "
                      f"steps={score['plan_steps']} mech={score['mechanism_count']} "
                      f"refs={len(score['knowledge_refs'])} risk={score['risk_count']}"
                      + (f" error={error}" if error else ''))

    meta['calls'] = tracker.as_dict(planned=planned, ok=ok, failed=failed)
    meta['usage'] = {'prompt_tokens': tracker.prompt_tokens,
                     'completion_tokens': tracker.completion_tokens,
                     'total_tokens': tracker.prompt_tokens + tracker.completion_tokens}
    meta['cost'] = _cost(tracker.prompt_tokens, tracker.completion_tokens)
    summary = _build_summary(rows, meta)
    summary['out'] = str(out)
    _write_outputs(out, rows, summary)
    print(json.dumps({'summary': summary['arms'], 'calls': summary['calls'],
                      'cost': summary['cost'], 'out': str(out)}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
