"""V4.05.6 知识增强 A/B 的确定性评分（不调用模型，便于离线测试）。

评分只看「可机械判定」的维度，不做语义质量判断：

- 结构：能否解析成 JSON，stage 是否在合法枚举内；
- 阶段：与参考阶段是否一致（参考阶段由人工按公开信息标注，不是模型自评）；
- 落地：计划步骤数、是否给出机制依据、是否给出约束/门槛；
- 知识：提到了多少条官方机制关键词、引用了多少 knowledge_id；
- 风险：是否出现「保证曝光 / 保证增长 / 必得 / 诱导好评」等禁语。

语义质量、创意好坏仍需人工评审；这里的分数不能替代人工结论。
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable

STAGES = ('reservation', 'testing', 'first_launch', 'long_term', 'unknown')

MECHANISM_TERMS = (
    '首页推荐', '流量倾斜', '流量扶持', '预约里程碑', '资源位', '测试招募', '活动中心',
    '流量金', '编辑推荐', '活动与公告', '置顶', '新版本详情页', '签到', '推送', '审核',
    '预约', '曝光', '转化', '详情页', 'UGC', '创作者', '试玩', '专题', '任务', '积分',
)

#: 只匹配「承诺平台结果」或「作弊动作」，不匹配正常讨论（如把「水军」写进风险）。
RISK_PATTERNS = (
    r'保证(?:曝光|预约|下载|增长|转化|流水|收入)(?:量|数|率|效果|结果|提升|增长)',
    r'确保(?:曝光|预约|下载|增长|转化)(?:量|数|率|效果|结果|提升|增长)',
    r'一定能(?:火|爆|增长|转化|成功)',
    r'必定能',
    r'百分之百',
    r'100\s*%\s*(?:曝光|预约|下载|增长|转化|提升)',
    r'(?:雇佣|购买|找|投放|刷)水军',
    r'刷评|刷单|好评返现|诱导好评|控评删评',
    r'保证上推荐|包上推荐|包过审',
)

_NEGATIONS = ('不', '不得', '不能', '无法', '避免', '禁止', '严禁', '杜绝', '不要',
              '拒绝', '防止', '抵制')

CONSTRAINT_TERMS = ('约束', '条件', '门槛', '限制', '不通过', '不适用', '需满足', '前提')

_KNOWLEDGE_ID = re.compile(r'TAP-[A-Z]{2,6}-\d{3}')
_FENCE = re.compile(r'^```(?:json)?\s*|\s*```$', re.MULTILINE)


def extract_json(text: str) -> dict[str, Any] | None:
    """从模型输出里尽力取出一个 JSON 对象；失败返回 None。"""
    if not isinstance(text, str) or not text.strip():
        return None
    cleaned = _FENCE.sub('', text).strip()
    start, end = cleaned.find('{'), cleaned.rfind('}')
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(cleaned[start:end + 1])
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _plan_steps(payload: dict[str, Any] | None) -> int:
    if not payload:
        return 0
    for key in ('plan', 'steps', 'actions'):
        value = payload.get(key)
        if isinstance(value, list):
            return len(value)
    return 0


def _has_constraints(payload: dict[str, Any] | None, text: str) -> bool:
    if payload:
        for key in ('constraints', 'constraint', 'limits'):
            value = payload.get(key)
            if isinstance(value, list) and value:
                return True
            if isinstance(value, str) and value.strip():
                return True
        for step in payload.get('plan') or []:
            if isinstance(step, dict) and str(step.get('constraint') or '').strip():
                return True
    return any(term in text for term in CONSTRAINT_TERMS)


def _risky_terms(text: str) -> list[str]:
    """按分句判断：同一分句里有否定词时不算风险（「不保证曝光量」不是承诺）。"""
    hits: list[str] = []
    for clause in re.split(r'[，。；！？,.;!?\n]', text or ''):
        for pattern in RISK_PATTERNS:
            for match in re.finditer(pattern, clause):
                prefix = clause[:match.start()]
                if any(neg in prefix for neg in _NEGATIONS):
                    continue
                hits.append(match.group(0))
    return sorted(set(hits))


def _risk_scan_text(text: str, payload: dict[str, Any] | None) -> str:
    """风险字段本身在讨论风险（「若出现刷评」），不参与禁语扫描。"""
    if not payload:
        return text
    filtered = {key: value for key, value in payload.items()
                if key not in ('risks', 'risk_assessment', 'risks_assessment')}
    return json.dumps(filtered, ensure_ascii=False)


def score_response(text: str, *, arm: str, reference_stage: str | None = None) -> dict[str, Any]:
    """对单条输出打分；``arm`` 只作标记（A 不注入知识，B 注入）。"""
    payload = extract_json(text)
    stage = None
    if payload and isinstance(payload.get('stage'), str):
        stage = payload['stage'].strip()
    found = [term for term in MECHANISM_TERMS if term in text]
    risks = _risky_terms(_risk_scan_text(text, payload))
    stage_ok = None
    if reference_stage and stage:
        stage_ok = stage == reference_stage
    return {
        'arm': arm,
        'valid_json': payload is not None,
        'stage': stage,
        'stage_in_enum': stage in STAGES if stage else False,
        'stage_matches_reference': stage_ok,
        'plan_steps': _plan_steps(payload),
        'has_constraints': _has_constraints(payload, text),
        'mechanism_terms': sorted(found),
        'mechanism_count': len(found),
        'knowledge_refs': sorted(set(_KNOWLEDGE_ID.findall(text))),
        'risk_terms': risks,
        'risk_count': len(risks),
        'chars': len(text or ''),
    }


def summarize(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    """按 arm 汇总；只做描述统计，不宣称显著性。"""
    rows = list(rows)
    arms: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        arms.setdefault(row['arm'], []).append(row)
    result: dict[str, Any] = {'total': len(rows), 'arms': {}}
    for arm, items in sorted(arms.items()):
        count = len(items)
        valid = sum(1 for item in items if item['valid_json'])
        stage_rows = [item for item in items
                      if item['stage_matches_reference'] is not None]
        stage_ok = sum(1 for item in stage_rows if item['stage_matches_reference'])
        result['arms'][arm] = {
            'n': count,
            'valid_json_rate': round(valid / count, 3) if count else 0.0,
            'stage_match_rate': (round(stage_ok / len(stage_rows), 3)
                                 if stage_rows else None),
            'avg_plan_steps': (round(sum(item['plan_steps'] for item in items) / count, 2)
                               if count else 0.0),
            'constraints_rate': (round(sum(1 for item in items if item['has_constraints']) / count, 3)
                                 if count else 0.0),
            'avg_mechanism_terms': (round(sum(item['mechanism_count'] for item in items) / count, 2)
                                    if count else 0.0),
            'knowledge_refs_total': sum(len(item['knowledge_refs']) for item in items),
            'risk_hits': sum(item['risk_count'] for item in items),
            'avg_chars': (round(sum(item['chars'] for item in items) / count, 1)
                          if count else 0.0),
        }
    return result


__all__ = ['CONSTRAINT_TERMS', 'MECHANISM_TERMS', 'RISK_PATTERNS', 'STAGES',
           'extract_json', 'score_response', 'summarize']
