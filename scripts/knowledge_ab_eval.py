"""V4.05.6 知识增强 A/B 冒烟评测（联网，手动运行）。

同一批线索、同一个模型，只改一处：B 组注入 ``prompt_context`` 的业务知识块，A 组不注入。
用 :mod:`business_knowledge.evaluation` 做确定性评分，输出原始回答、逐条得分与汇总。

用法::

    python -X utf8 scripts/knowledge_ab_eval.py --out docs_local/evaluations/v4.05.6-ab-20261204

边界：5 条线索 × 2 组的**冒烟对照**，不是统计显著的实验；语义质量仍需人工评审。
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
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from business_knowledge.agent_context import prompt_context  # noqa: E402
from business_knowledge.evaluation import score_response, summarize  # noqa: E402
from context.file_io import atomic_write_json, atomic_write_text  # noqa: E402

TZ = timezone(timedelta(hours=8))
SCHEMA = 'v4.05.6-knowledge-ab-v0.1'
BASE_URL = 'https://api.deepseek.com'

SYSTEM = '''你是 TapTap 热点运营助手。根据线索判断游戏所处运营阶段，并给出在 TapTap 的承接方案。
只输出一个 JSON 对象，不要 Markdown、不要解释。字段：
{"stage":"reservation|testing|first_launch|long_term|unknown",
 "plan":[{"action":"具体动作","mechanism":"平台机制或规则依据","constraint":"适用条件或审核门槛"}],
 "risks":["风险点"],"confidence":0.0}
要求：plan 至少 3 条；mechanism 必须写机制或规则依据，不能只写「建议发帖」；
constraint 写适用条件；不确定的阶段写 unknown，不编造数据、不承诺曝光或增长。'''

#: 5 个阶段各 4 条；标 ``synthetic=True`` 的是人工构造的练习线索（不是真实新闻）。
SAMPLES = (
    {'id': 'S01', 'reference_stage': 'reservation', 'synthetic': False,
     'title': '新游《黑漆漆》开放预约，宣布 8 月首发',
     'brief': '独立游戏《黑漆漆》在 TapTap 开放预约，官方称 8 月正式上线，暂无测试计划。'},
    {'id': 'S02', 'reference_stage': 'reservation', 'synthetic': True,
     'title': '《雾海灯塔》首次开放预约',
     'brief': '一款叙事解谜新游首次在 TapTap 开放预约，官方未公布测试与上线时间。'},
    {'id': 'S03', 'reference_stage': 'reservation', 'synthetic': True,
     'title': '《星屑工厂》开放预约并上线预约里程碑',
     'brief': '模拟经营新游开启预约，详情页展示三档预约奖励，玩家可预约获取。'},
    {'id': 'S04', 'reference_stage': 'reservation', 'synthetic': True,
     'title': '《归途列车》预约开启，公布首曝 PV',
     'brief': '新游发布首曝 PV 并同步开放预约，暂无测试计划，预约人数持续增长。'},
    {'id': 'S05', 'reference_stage': 'testing', 'synthetic': False,
     'title': '《蓝色星原：旅谣》7 月 10 日开启「旅迹测试」招募',
     'brief': '二次元开放世界新游开启限量删档测试招募，测试资格通过问卷发放。'},
    {'id': 'S06', 'reference_stage': 'testing', 'synthetic': True,
     'title': '《元素旅团》开启首次删档测试招募',
     'brief': '回合制新游开启首测招募，玩家填写问卷抽取资格，测试为期两周。'},
    {'id': 'S07', 'reference_stage': 'testing', 'synthetic': True,
     'title': '《机械之心》二测报名开启',
     'brief': '动作游戏第二次封闭测试开放报名，已参与首测的玩家可直接获得资格。'},
    {'id': 'S08', 'reference_stage': 'testing', 'synthetic': True,
     'title': '《冰原信使》测试资格开始发放',
     'brief': '开发组称测试资格已陆续发放，未中签玩家可参加后续测试，测试包体已开放下载。'},
    {'id': 'S09', 'reference_stage': 'first_launch', 'synthetic': False,
     'title': '《苏丹的游戏》移动版正式上线 TapTap',
     'brief': '此前在 Steam 发售的买断制游戏推出移动版，首发期间有折扣。'},
    {'id': 'S10', 'reference_stage': 'first_launch', 'synthetic': True,
     'title': '《云端牧场》今日正式首发上线',
     'brief': '模拟经营新游结束预约，今日正式上线，首发期开放限时折扣与登录奖励。'},
    {'id': 'S11', 'reference_stage': 'first_launch', 'synthetic': True,
     'title': '《深海回声》正式上线，版本 1.0 发布',
     'brief': '冒险新游结束测试并正式上线，官方发布 1.0 版本公告与完整上线活动。'},
    {'id': 'S12', 'reference_stage': 'first_launch', 'synthetic': True,
     'title': '《纸境奇缘》PC 与移动端同步上线 TapTap',
     'brief': '独立游戏首次上线，PC 与移动端同步开放下载，首发期有捆绑优惠。'},
    {'id': 'S13', 'reference_stage': 'long_term', 'synthetic': False,
     'title': '《明日方舟》制作组通讯#70期：感谢庆典直播定档 10 月 24 日',
     'brief': '已上线多年的长线运营游戏发布新一期制作组通讯，介绍后续版本与活动。'},
    {'id': 'S14', 'reference_stage': 'long_term', 'synthetic': True,
     'title': '《星布谷地》1.2 版本更新上线',
     'brief': '已运营一年的生活模拟游戏发布 1.2 版本，新增地图与活动，版本持续两个月。'},
    {'id': 'S15', 'reference_stage': 'long_term', 'synthetic': True,
     'title': '《绝区零》周年庆版本开启',
     'brief': '已上线两年的动作游戏开启周年庆版本，推出新角色与限时活动。'},
    {'id': 'S16', 'reference_stage': 'long_term', 'synthetic': True,
     'title': '某新游上线后因美术风格争议评分下滑',
     'brief': '游戏已正式上线，社区围绕美术风格出现大量负面讨论，评分短期下降。'},
    {'id': 'S17', 'reference_stage': 'unknown', 'synthetic': True,
     'title': '玩家爆料某游戏将联动知名动漫',
     'brief': '社区流传一张未经验证的联动截图，官方尚未发布任何公告。'},
    {'id': 'S18', 'reference_stage': 'unknown', 'synthetic': True,
     'title': '某工作室新作在展会曝光，未公布定档信息',
     'brief': '展会上播放了一段概念 PV，官方未说明平台、测试或上线时间。'},
    {'id': 'S19', 'reference_stage': 'unknown', 'synthetic': True,
     'title': '论坛讨论某游戏疑似停服',
     'brief': '多名玩家称游戏内公告异常，但官方渠道没有任何停服或维护公告。'},
    {'id': 'S20', 'reference_stage': 'unknown', 'synthetic': True,
     'title': '传闻某游戏将更换发行商',
     'brief': '行业媒体转述匿名消息称发行商将变更，厂商未回应。'},
)


def _key() -> str:
    from intelligence.llm import PROVIDERS, provider_key  # noqa: PLC0415

    return provider_key(PROVIDERS['deepseek']) or ''


def _user_prompt(sample: dict[str, Any]) -> str:
    return ('线索：\n' + json.dumps({'title': sample['title'], 'brief': sample['brief']},
                                   ensure_ascii=False) + '\n请输出 JSON。')


def _compose(sample: dict[str, Any], arm: str, knowledge: str) -> str:
    parts = [SYSTEM]
    if arm == 'B' and knowledge:
        parts.append('以下是已复核的 TapTap 官方业务知识（可引用 knowledge_id）：\n' + knowledge)
    parts.append(_user_prompt(sample))
    return '\n\n'.join(parts)


def _call(client, prompt: str, timeout: float) -> tuple[str, float, str]:
    started = time.monotonic()
    try:
        text = client.complete(prompt, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - 评测需要记录失败而不是中断
        return '', round(time.monotonic() - started, 2), f'{type(exc).__name__}: {exc}'
    return text, round(time.monotonic() - started, 2), ''


def _report(summary: dict[str, Any], rows: list[dict[str, Any]]) -> str:
    lines = ['# V4.05.6 知识增强 A/B 冒烟报告', '',
             f"- 时间：{summary['at']}",
             f"- 模型：`{summary['model']}`",
             f"- 样本：{summary['samples']} 条线索 × {summary.get('repeats', 1)} 轮 × 2 组"
             f"（其中人工构造线索 {summary.get('synthetic_samples', 0)} 条，标 `*`）",
             '- 性质：冒烟对照，不是统计显著实验；语义质量未做人工评审。', '',
             '## 汇总', '',
             '| 组 | n | 有效 JSON | 阶段匹配 | 平均步骤 | 有约束 | 平均机制词 | 引用知识条数 | 风险禁语 |',
             '| --- | --- | --- | --- | --- | --- | --- | --- | --- |']
    for arm, data in summary['arms'].items():
        match = '-' if data['stage_match_rate'] is None else f"{data['stage_match_rate']:.0%}"
        lines.append(
            f"| {arm} | {data['n']} | {data['valid_json_rate']:.0%} | {match} | "
            f"{data['avg_plan_steps']} | {data['constraints_rate']:.0%} | "
            f"{data['avg_mechanism_terms']} | {data['knowledge_refs_total']} | {data['risk_hits']} |")
    lines += ['', '## 逐条', '',
              '| 线索 | 轮次 | 组 | 阶段 | 参考阶段 | 匹配 | 步骤 | 机制词 | 风险 |',
              '| --- | --- | --- | --- | --- | --- | --- | --- | --- |']
    for row in rows:
        mark = '*' if row.get('synthetic') else ''
        lines.append(
            f"| {row['sample']}{mark} | {row.get('repeat', 0) + 1} | {row['arm']} | "
            f"{row['score']['stage'] or '-'} | {row['reference_stage']} | "
            f"{'是' if row['score']['stage_matches_reference'] else '否'} | "
            f"{row['score']['plan_steps']} | {row['score']['mechanism_count']} | "
            f"{row['score']['risk_count']} |")
    lines += ['', '## 边界', '',
              '- 5 条线索由人工按公开信息标注参考阶段，可能本身有误；',
              '- 「机制词」只是关键词命中，不代表业务判断正确；',
              '- 风险禁语是模式匹配，不能证明没有其它夸大；',
              '- 结论只能用于判断「注入知识后是否更具体、更少禁语」，不能证明增长效果。']
    return '\n'.join(lines)


def _write_outputs(out: Path, rows: list[dict[str, Any]], summary: dict[str, Any]) -> None:
    atomic_write_json(out / 'runs.json', {'schema': SCHEMA, 'rows': rows})
    atomic_write_json(out / 'summary.json', summary)
    atomic_write_text(out / 'report.md', _report(summary, rows))


def _rescore(path: Path, out: Path) -> int:
    """用当前评分器重算既有 runs.json（不重新调用模型）。"""
    payload = json.loads(path.read_text(encoding='utf-8'))
    old_summary_path = path.parent / 'summary.json'
    old = (json.loads(old_summary_path.read_text(encoding='utf-8'))
           if old_summary_path.is_file() else {})
    rows = []
    for row in payload.get('rows') or []:
        score = score_response(row.get('raw', ''), arm=row.get('arm', ''),
                               reference_stage=row.get('reference_stage'))
        rows.append({**row, 'score': score})
    out.mkdir(parents=True, exist_ok=True)
    samples = len({row.get('sample') for row in rows})
    summary = {'schema': SCHEMA,
               'at': datetime.now(TZ).isoformat(timespec='seconds'),
               'model': old.get('model', 'unknown'),
               'base_url': old.get('base_url', BASE_URL),
               'samples': samples,
               'repeats': len({row.get('repeat') for row in rows}) or 1,
               'rows': len(rows),
               'synthetic_samples': len({row.get('sample') for row in rows
                                         if row.get('synthetic')}),
               'knowledge_chars': old.get('knowledge_chars', 0),
               'dry_run': old.get('dry_run', False),
               'rescored_from': str(path),
               'arms': summarize([row['score'] for row in rows])['arms'],
               'note': '按新评分器重算；确定性评分只覆盖结构与关键词，语义质量需人工评审'}
    _write_outputs(out, rows, summary)
    print(json.dumps({'summary': summary['arms'], 'out': str(out)}, ensure_ascii=False))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='V4.05.6 知识增强 A/B 冒烟（联网）')
    parser.add_argument('--out', default='docs_local/evaluations/v4.05.6-ab-'
                                        + datetime.now(TZ).strftime('%Y%m%d'))
    parser.add_argument('--model', default='deepseek-flash')
    parser.add_argument('--limit', type=int, default=0, help='只跑前 N 条线索')
    parser.add_argument('--repeats', type=int, default=1,
                        help='每条线索重复次数（默认 1；>1 会产生更多模型计费）')
    parser.add_argument('--timeout', type=float, default=90.0)
    parser.add_argument('--dry-run', action='store_true', help='不联网，用固定回答验证管线')
    parser.add_argument('--rescore', default='',
                        help='用既有 runs.json 重算评分，不调用模型')
    args = parser.parse_args(argv)
    if args.repeats < 1:
        print('--repeats 必须 >= 1', file=sys.stderr)
        return 2

    if args.rescore:
        return _rescore(Path(args.rescore), Path(args.out))

    samples = list(SAMPLES)
    if args.limit and args.limit > 0:
        samples = samples[:args.limit]
    knowledge = prompt_context(stage=None, limit=6, max_chars=1200)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    client = None
    if not args.dry_run:
        key = _key()
        if not key:
            print('未配置 DeepSeek 凭证：设置 DEEPSEEK_API_KEY 后重试', file=sys.stderr)
            return 3
        from research.model_client import OpenAICompatibleClient  # noqa: PLC0415

        client = OpenAICompatibleClient(base_url=BASE_URL, model=args.model,
                                        api_key=key, timeout=args.timeout, retries=1)

    rows: list[dict[str, Any]] = []
    for repeat in range(args.repeats):
        for sample in samples:
            for arm in ('A', 'B'):
                prompt = _compose(sample, arm, knowledge)
                if args.dry_run:
                    text = json.dumps({
                        'stage': sample['reference_stage'], 'plan': [
                            {'action': '动作', 'mechanism': '首页推荐', 'constraint': '仅首次'},
                            {'action': '动作', 'mechanism': '预约里程碑', 'constraint': '最多 3 档'},
                            {'action': '动作', 'mechanism': '活动中心', 'constraint': '审核 2 日'}],
                        'risks': ['曝光不等于转化'], 'confidence': 0.5}, ensure_ascii=False)
                    elapsed, error = 0.0, ''
                else:
                    text, elapsed, error = _call(client, prompt, args.timeout)
                score = score_response(text, arm=arm,
                                       reference_stage=sample['reference_stage'])
                rows.append({'sample': sample['id'], 'arm': arm, 'repeat': repeat,
                             'synthetic': sample['synthetic'],
                             'reference_stage': sample['reference_stage'],
                             'prompt_chars': len(prompt), 'elapsed_s': elapsed,
                             'error': error, 'score': score, 'raw': text})
                print(f"r{repeat + 1} {sample['id']} {arm}: valid={score['valid_json']} "
                      f"stage={score['stage']} steps={score['plan_steps']} "
                      f"mech={score['mechanism_count']} risk={score['risk_count']}")

    summary = {'schema': SCHEMA, 'at': datetime.now(TZ).isoformat(timespec='seconds'),
               'model': args.model, 'base_url': BASE_URL, 'samples': len(samples),
               'repeats': args.repeats, 'rows': len(rows),
               'synthetic_samples': sum(1 for sample in samples if sample['synthetic']),
               'knowledge_chars': len(knowledge), 'dry_run': args.dry_run,
               'arms': summarize([row['score'] for row in rows])['arms'],
               'note': ('冒烟对照；确定性评分只覆盖结构与关键词，语义质量需人工评审；'
                        'synthetic=True 的线索为人工构造，不是真实新闻')}
    _write_outputs(out, rows, summary)
    print(json.dumps({'summary': summary['arms'], 'out': str(out)}, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
