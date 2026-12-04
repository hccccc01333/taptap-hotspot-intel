"""V4.10 OpsEval A/B/C/D 四组知识上下文的构造（纯函数、可单测、不联网）。

四组定义与 ``docs/V4-路线图-P0-P3-20261204.md`` 的 P1-2 一致：

- ``A 无知识``：不注入任何上下文（``text == ''``）；
- ``B 普通文档 RAG 近似``：把知识单元与案例压成普通散文段落，**不写 knowledge_id、
  不标注适用阶段、不把约束拆成字段**——这是「把文档整段塞进提示词」的常见做法；
- ``C 结构化知识 + 真实案例``：每条单元带 ``knowledge_id`` / ``KB`` / 适用阶段 / 约束，
  案例带 ``case_id`` 与摘要，模拟「结构化知识库 + 案例库」的接线；
- ``D 完整引擎 + 动态上下文``：按阶段收窄结构化单元（该阶段专属单元优先），再追加需求观察
  与案例；需求观察逐条标注「非代表性」，避免被读成「玩家普遍如此」。

设计约束：

1. **纯函数**：同样的入参得到同样的文本；不联网、不写文件。默认种子库经 ``load_library``
   读取（只读、缓存），调用方也可以直接注入 ``Library``，便于离线单测；
2. **每组有字符预算**（``ARM_MAX_CHARS``）：超出时按「顺序即优先级、整块追加、放不下即停」
   裁剪，不截半块、也不跳过某块去取后面更短的一块；
3. **D 组的阶段不读 ``reference_stage``**：只用 ``infer_stage`` 从线索文本做确定性关键词
   推断，或由调用方显式传入 ``stage``。参考阶段是评分标签，直接拿来过滤等于把答案泄漏进
   上下文；这条推断规则本身也只在既有线索上校准过，不能当成通用阶段识别器；
4. 本模块只负责「上下文长什么样」，是否有效由 ``scripts/knowledge_abcd_eval.py`` 的确定性
   评分与人工评审判断，模块本身不做任何效果宣称。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Sequence

from .cases import CaseStudy, load_cases
from .player_needs import NeedObservation, load_needs
from .schema import KnowledgeUnit
from .store import load_units, select_units

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_UNITS = PACKAGE_DIR / 'seeds' / 'taptap-v4.05.1.jsonl'
DEFAULT_CASES = PACKAGE_DIR / 'seeds' / 'taptap-cases-v4.05.3.jsonl'
DEFAULT_NEEDS = PACKAGE_DIR / 'seeds' / 'taptap-needs-v4.05.4.jsonl'

#: 四组代号，顺序即报告顺序。
ARMS = ('A', 'B', 'C', 'D')

#: 组名（写进报告与 runs.json，便于不用查代码也能读懂）。
ARM_LABELS = {
    'A': 'A 无知识',
    'B': 'B 普通文档 RAG 近似',
    'C': 'C 结构化知识+真实案例',
    'D': 'D 完整引擎+动态上下文',
}

#: 每组上下文字符预算。A 不注入，预算为 0；B/C/D 递增（体积差异本身是混杂变量，见报告）。
ARM_MAX_CHARS = {'A': 0, 'B': 1200, 'C': 1600, 'D': 2000}

#: 每组取多少条素材：(知识单元, 案例, 需求观察)。B/C 不用需求观察，D 才用。
#: 追加优先级：D 是「单元 > 需求观察 > 案例」——放不下时先舍案例，因为案例是参照，
#: 规则与玩家信号更接近「这次该怎么承接」。
ARM_LIMITS = {
    'B': (5, 2, 0),
    'C': (5, 2, 0),
    'D': (4, 2, 3),
}

#: 需求观察的强制标注：单条公开观察不能代表玩家总体。
NEED_DISCLAIMER = '非代表性：单条公开观察，不代表玩家普遍如此'

_HEADER_B = 'TapTap 业务资料摘录（普通文档整理，未结构化的笔记）：'
_HEADER_C = 'TapTap 业务知识（人工复核的结构化单元；每条带 knowledge_id、适用阶段与约束）：'
_HEADER_D = 'TapTap 业务知识（按线索阶段动态检索；单元带 knowledge_id、适用阶段与约束）：'

#: 阶段推断关键词。顺序即优先级：先排除传闻类，再按「长线 > 测试 > 预约 > 上线」判断。
#: 「未公布定档」这类否定句由 ``_NEGATED`` 先剔除；全都命中不了时返回 ``unknown``。
#: 关键词表是针对既有线索校准的，不是通用阶段识别器（见模块文档与实验报告）。
_STAGE_HINTS = (
    ('unknown', ('传闻', '爆料', '疑似', '未经验证', '谣言', '截图', '未回应')),
    ('long_term', ('制作组通讯', '版本更新', '周年', '赛季', '签到', '已正式上线',
                   '已上线', '长线运营')),
    ('testing', ('测试', '内测', '封测', '删档', '招募', '问卷')),
    ('reservation', ('预约', '首曝', '里程碑')),
    ('first_launch', ('正式上线', '首发上线', '正式首发', '正式发布', '开服', '公测',
                      '同步上线', '今日上线', '上线')),
)

#: 否定句/已完成动作不参与关键词判断（「暂无测试计划」「结束测试并正式上线」等）。
_NEGATED = (
    re.compile(r'(?:暂无|没有|无|未公布|未说明|未开启|未发布)'
               r'[^，。；,;!?！？]{0,12}(?:测试|上线|定档|时间|计划)'),
    re.compile(r'(?:结束|完成|通过|收尾)(?:预约|测试|内测|封测)'),
)

_ID_PATTERN = re.compile(r'TAP-[A-Z]{2,6}-\d{3}')


@dataclass(frozen=True)
class Library:
    """只读的本地种子库快照（单元 / 案例 / 需求观察）。"""

    units: tuple[KnowledgeUnit, ...] = ()
    cases: tuple[CaseStudy, ...] = ()
    needs: tuple[NeedObservation, ...] = ()


@lru_cache(maxsize=8)
def _load_library(units_path: Path, cases_path: Path, needs_path: Path) -> Library:
    return Library(units=load_units(units_path), cases=load_cases(cases_path),
                   needs=load_needs(needs_path))


def load_library(*, units: str | Path | None = None, cases: str | Path | None = None,
                 needs: str | Path | None = None) -> Library:
    """读取种子库；路径按绝对路径缓存，缺失或损坏时抛错（实验需要显式失败）。"""
    return _load_library(Path(units) if units is not None else DEFAULT_UNITS,
                         Path(cases) if cases is not None else DEFAULT_CASES,
                         Path(needs) if needs is not None else DEFAULT_NEEDS)


def _clue_text(clue: Mapping[str, Any] | str | None) -> str:
    if clue is None:
        return ''
    if isinstance(clue, str):
        return clue
    parts = [str(clue.get(key) or '') for key in ('title', 'brief')]
    return '\n'.join(part for part in parts if part)


def infer_stage(clue: Mapping[str, Any] | str | None) -> str:
    """从线索文本推断运营阶段（只看 title/brief，**不读 reference_stage**）。

    规则是确定性的关键词表：先按否定句剔除「暂无测试计划」「结束测试并正式上线」这类
    不指向当前阶段的表述，再按 ``unknown > long_term > testing > reservation >
    first_launch`` 取第一个命中项；全不命中返回 ``unknown``。
    """
    text = _clue_text(clue)
    if not text.strip():
        return 'unknown'
    cleaned = text
    for pattern in _NEGATED:
        cleaned = pattern.sub('', cleaned)
    for stage, hints in _STAGE_HINTS:
        if any(hint in cleaned for hint in hints):
            return stage
    return 'unknown'


def knowledge_refs(text: str) -> list[str]:
    """上下文里出现的 knowledge_id 列表（用于核对 B 组确实没有 id）。"""
    return sorted(set(_ID_PATTERN.findall(text or '')))


def _unit_prose(unit: KnowledgeUnit) -> str:
    """B 组：一条知识单元压成一句散文，不带 id / KB / 阶段 /「约束」字段名。"""
    constraints = '；'.join(unit.constraints)
    tail = f'（{constraints}）' if constraints else ''
    return f'公开资料提到「{unit.topic}」：{unit.mechanism}{tail}'


def _case_prose(case: CaseStudy) -> str:
    reuse = '；'.join(case.reusable_mechanisms[:2])
    signals = '；'.join(case.public_signals[:2])
    effect = '没有公开效果数据' if case.effect_data == 'none_public' else '只有官方口径'
    return (f'公开案例：{case.title}（{case.organizer}，{case.occurred_at}，'
            f'{case.activity_type}）以{case.creative_form}的形式落地，'
            f'目标是{case.business_goal}；可参考的做法是{reuse}；'
            f'公开可见的信号是{signals}；效果方面{effect}。')


def _unit_block(unit: KnowledgeUnit) -> str:
    """C/D 组：带 knowledge_id、适用阶段与约束的单元块。"""
    constraints = '；'.join(unit.constraints) if unit.constraints else '无'
    stages = '/'.join(unit.applicable_stage)
    return (f'- [{unit.knowledge_id}][{unit.kb}][{stages}] {unit.topic}：'
            f'{unit.mechanism} 约束：{constraints}（复核 {unit.review_date}）')


def _case_block(case: CaseStudy) -> str:
    carry = '；'.join(case.platform_carry[:3]) if case.platform_carry else '无'
    reuse = '；'.join(case.reusable_mechanisms[:2]) if case.reusable_mechanisms else '无'
    effect = '无公开效果数据' if case.effect_data == 'none_public' else '仅官方口径'
    return (f'- [{case.case_id}] {case.title}（{case.activity_type}/{case.organizer}/'
            f'{case.occurred_at}）目标：{case.business_goal}；承接：{carry}；'
            f'可复用：{reuse}（效果：{effect}）')


def _need_block(need: NeedObservation) -> str:
    """D 组：需求观察必须显式标注非代表性，否则会被读成玩家普遍结论。"""
    limitation = need.limitations[0] if need.limitations else '渠道与样本偏差未知'
    return (f'- [{need.need_id}][{need.category}][{need.channel}] {need.statement}'
            f'（{NEED_DISCLAIMER}；已知限制：{limitation}）')


def _fit(header: str, blocks: Sequence[str], max_chars: int, *,
         separator: str = '\n') -> str:
    """按预算裁剪：整块追加，放不下就停止；连标题都放不下或只有标题时返回空串。"""
    if max_chars <= 0 or not blocks:
        return ''
    if len(header) > max_chars:
        return ''
    kept: list[str] = [header]
    for block in blocks:
        if not block:
            continue
        candidate = separator.join(kept + [block])
        if len(candidate) > max_chars:
            break
        kept.append(block)
    return separator.join(kept) if len(kept) > 1 else ''


def build_context(arm: str, *, clue: Mapping[str, Any] | str | None = None,
                  stage: str | None = None, library: Library | None = None,
                  max_chars: int | None = None) -> tuple[str, str]:
    """构造某一组的上下文，返回 ``(label, text)``。

    - ``clue``：线索（含 ``title`` / ``brief`` 的映射，或直接一段文本）；D 组用它推断阶段；
    - ``stage``：显式指定阶段（优先于推断）；只对 D 组生效，取值须在 ``schema.STAGES``；
    - ``library``：注入种子库快照（单测用）；默认读本地种子库；
    - ``max_chars``：覆盖该组默认预算（用于裁剪测试）。

    A 组恒返回空文本；B/C/D 在预算内返回知识块，没有可用内容时返回空文本。
    """
    code = str(arm or '').strip().upper()
    if code not in ARMS:
        raise ValueError(f'未知实验组：{arm!r}（应为 {ARMS}）')
    budget = ARM_MAX_CHARS[code] if max_chars is None else int(max_chars)
    if budget < 0:
        raise ValueError('max_chars 不能为负')
    label = ARM_LABELS[code]
    if code == 'A':
        return label, ''

    data = library if library is not None else load_library()
    unit_limit, case_limit, need_limit = ARM_LIMITS[code]

    if code == 'B':
        blocks = ([_unit_prose(unit) for unit in data.units[:unit_limit]]
                  + [_case_prose(case) for case in data.cases[:case_limit]])
        return label, _fit(_HEADER_B, blocks, budget, separator='\n\n')

    if code == 'C':
        blocks = ([_unit_block(unit) for unit in data.units[:unit_limit]]
                  + [_case_block(case) for case in data.cases[:case_limit]])
        return label, _fit(_HEADER_C, blocks, budget)

    hint = stage
    if hint is None and clue is not None:
        hint = infer_stage(clue)
    units = select_units(data.units, stage=hint) if hint else data.units
    if not units:
        # 库里没有该阶段的专属单元时退回全量，至少不让动态检索把上下文清空。
        units = data.units
    elif hint:
        # 动态检索的排序：只适用于该阶段的专属单元优先，跨阶段通用单元在后（稳定排序）。
        units = tuple(sorted(units, key=lambda unit: len(unit.applicable_stage)))
    blocks = ([_unit_block(unit) for unit in units[:unit_limit]]
              + [_need_block(need) for need in data.needs[:need_limit]]
              + [_case_block(case) for case in data.cases[:case_limit]])
    return label, _fit(_HEADER_D, blocks, budget)


def context_stats(values: Sequence[int]) -> dict[str, Any]:
    """字符数的描述统计（报告用，不做推断统计）。"""
    lengths = [int(value) for value in values]
    if not lengths:
        return {'n': 0, 'min': 0, 'max': 0, 'mean': 0.0}
    return {'n': len(lengths), 'min': min(lengths), 'max': max(lengths),
            'mean': round(sum(lengths) / len(lengths), 1)}


__all__ = ['ARMS', 'ARM_LABELS', 'ARM_LIMITS', 'ARM_MAX_CHARS', 'DEFAULT_CASES',
           'DEFAULT_NEEDS', 'DEFAULT_UNITS', 'NEED_DISCLAIMER', 'Library',
           'build_context', 'context_stats', 'infer_stage', 'knowledge_refs',
           'load_library']
