"""模型规划：用 OpenCode Zen 根据线索生成研究问题清单。

它与 :mod:`research.planner` 的模板规划是**两个候选策略**，不是替代关系：

- 模板规划：确定性、零成本、可复现，是基线；
- 模型规划：按内容生成问题，可能更贴合线索，但会失败、会跑偏、有成本。

接入约束：

1. 模型输出必须通过严格校验（JSON、枚举、唯一 id、问题数上限），校验失败抛
   :class:`ModelPlannerError`，由调用方回退模板——**不做静默修补**；
2. 模型生成的问题只描述「要核实什么」，不产出答案，也不改变证据核验标准；
3. 是否采用由冻结基准上的对照决定，不因「模型更聪明」的直觉直接切换默认。
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Sequence

from acquisition.model import now_iso, stable_id

from .model import (
    PRIORITIES,
    QUESTION_KINDS,
    CandidateSource,
    ResearchLead,
    ResearchPlan,
    ResearchQuestion,
)

MODEL_PLAN_SCHEMA = 'research-model-plan-v0.1'
#: 单次规划最多接受的问题数；过多会让取证预算被摊薄。
MAX_QUESTIONS = 6
#: 单问题召回关键词上限；4-5 个在真实模型输出里常见。
MAX_KEYWORDS = 5
#: id 允许的字符集与长度。
_ID_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{1,39}$')
#: 模型常把 JSON 包在 ```json 围栏里。
_FENCE_RE = re.compile(r'```(?:json)?\s*(.*?)```', re.S)

SYSTEM_PROMPT = """你是 TapTap 社区运营的研究规划助手。根据一条热点线索，列出最多 5 个
需要核实的研究问题。只输出 JSON，不要解释。格式：
{"questions":[{"id":"deadline","text":"活动截止时间是什么？","kind":"date",
"priority":"p0","required":true,"keywords":["截止","时间"]}]}

规则：
- id 用英文小写，3-24 字符，同一批唯一；
- kind 只能是 date / text / presence / count；
- priority 只能是 p0 / p1 / p2；p0/p1 默认 required=true，p2 默认 false；
- keywords 是 0-3 个中文召回词，用于在页面正文中找答案；
- 不要列出只能靠内部经营数据核实的问题；不要编造具体日期或数字。"""


class ModelPlannerError(ValueError):
    """模型规划失败或输出不可用；调用方应回退模板规划。"""


@dataclass(frozen=True)
class ModelCall:
    """一次规划调用的审计记录。"""

    model: str
    prompt_chars: int
    output_chars: int
    elapsed_ms: int
    ok: bool
    error: str = ''

    def as_dict(self) -> dict[str, Any]:
        return {'model': self.model, 'prompt_chars': self.prompt_chars,
                'output_chars': self.output_chars, 'elapsed_ms': self.elapsed_ms,
                'ok': self.ok, 'error': self.error}


def _extract_json(text: str) -> dict[str, Any]:
    """从模型输出里取出 JSON 对象；容忍 ```json 围栏与首尾说明文字。"""
    raw = str(text or '').strip()
    if not raw:
        raise ModelPlannerError('模型输出为空')
    fenced = _FENCE_RE.search(raw)
    candidate = fenced.group(1).strip() if fenced else raw
    try:
        payload = json.loads(candidate)
    except json.JSONDecodeError:
        start, end = candidate.find('{'), candidate.rfind('}')
        if start < 0 or end <= start:
            raise ModelPlannerError('模型输出不是 JSON 对象') from None
        try:
            payload = json.loads(candidate[start:end + 1])
        except json.JSONDecodeError as exc:
            raise ModelPlannerError(f'模型输出 JSON 解析失败: {exc}') from exc
    if not isinstance(payload, dict):
        raise ModelPlannerError('模型输出 JSON 顶层必须是对象')
    return payload


def parse_questions(payload: dict[str, Any]) -> tuple[ResearchQuestion, ...]:
    """把模型输出校验成研究问题；任何不合规都抛错，不静默修补。"""
    items = payload.get('questions')
    if not isinstance(items, list) or not items:
        raise ModelPlannerError('questions 必须是非空数组')
    if len(items) > MAX_QUESTIONS:
        raise ModelPlannerError(f'问题数 {len(items)} 超过上限 {MAX_QUESTIONS}')
    questions: list[ResearchQuestion] = []
    seen: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ModelPlannerError(f'第 {index + 1} 个问题不是对象')
        question_id = str(item.get('id') or '').strip()
        if not _ID_RE.match(question_id):
            raise ModelPlannerError(f'非法 id: {question_id!r}')
        if question_id in seen:
            raise ModelPlannerError(f'id 重复: {question_id}')
        seen.add(question_id)
        text = str(item.get('text') or '').strip()
        if not text or len(text) > 200:
            raise ModelPlannerError(f'{question_id} 的 text 为空或过长')
        kind = str(item.get('kind') or '').strip()
        if kind not in QUESTION_KINDS:
            raise ModelPlannerError(f'{question_id} 的 kind 非法: {kind!r}')
        priority = str(item.get('priority') or '').strip()
        if priority not in PRIORITIES:
            raise ModelPlannerError(f'{question_id} 的 priority 非法: {priority!r}')
        required = item.get('required')
        if required is None:
            required = priority != 'p2'
        if not isinstance(required, bool):
            raise ModelPlannerError(f'{question_id} 的 required 必须是布尔值')
        keywords = item.get('keywords') or []
        if not isinstance(keywords, list) or len(keywords) > MAX_KEYWORDS:
            raise ModelPlannerError(
                f'{question_id} 的 keywords 必须是最多 {MAX_KEYWORDS} 个的数组')
        cleaned_keywords = tuple(str(word).strip() for word in keywords
                                 if str(word).strip())
        if any(len(word) > 12 for word in cleaned_keywords):
            raise ModelPlannerError(f'{question_id} 的 keyword 过长')
        questions.append(ResearchQuestion(
            question_id=question_id, text=text, kind=kind,
            priority=priority, required=required,
            keywords=cleaned_keywords, note='模型规划'))
    return tuple(questions)


@dataclass
class ModelPlanner:
    """用 Zen 模型生成研究计划；失败时抛 :class:`ModelPlannerError`。"""

    client: Any
    name: str = 'model'

    def plan(self, lead: ResearchLead, *,
             sources: Sequence[CandidateSource] | None = None,
             model: str | None = None) -> tuple[ResearchPlan, ModelCall]:
        if not isinstance(lead, ResearchLead):
            raise TypeError('lead 必须是 ResearchLead')
        candidates = tuple(sources or ())
        if not candidates:
            raise ModelPlannerError('模型规划需要显式来源；来源发现请先执行')
        prompt = self._prompt(lead)
        import time
        started = time.monotonic()
        try:
            text = self.client.complete(prompt)
        except Exception as exc:  # 客户端异常统一转规划失败，调用方回退模板
            elapsed = int((time.monotonic() - started) * 1000)
            call = ModelCall(model=str(getattr(self.client, 'model', '')),
                             prompt_chars=len(prompt), output_chars=0,
                             elapsed_ms=elapsed, ok=False,
                             error=f'{type(exc).__name__}: {exc}')
            raise ModelPlannerError(call.error) from exc
        elapsed = int((time.monotonic() - started) * 1000)
        call = ModelCall(model=str(getattr(self.client, 'model', '')),
                         prompt_chars=len(prompt), output_chars=len(text),
                         elapsed_ms=elapsed, ok=True)
        payload = _extract_json(text)
        questions = parse_questions(payload)
        created_at = now_iso()
        research_id = stable_id('research_', {
            'lead_id': lead.lead_id, 'title': lead.title,
            'planner': 'model', 'created_at': created_at})
        plan = ResearchPlan(research_id=research_id, lead=lead,
                            questions=questions, sources=candidates,
                            planner='model', created_at=created_at)
        return plan, call

    @staticmethod
    def _prompt(lead: ResearchLead) -> str:
        lines = [SYSTEM_PROMPT, '', '线索：']
        lines.append(f'- 标题：{lead.title}')
        if lead.description and lead.description != lead.title:
            lines.append(f'- 描述：{lead.description[:300]}')
        if lead.game:
            lines.append(f'- 游戏：{lead.game}')
        if lead.event_type:
            lines.append(f'- 事件类型：{lead.event_type}')
        lines.append('')
        lines.append('请输出 JSON。')
        return '\n'.join(lines)


__all__ = ['MAX_KEYWORDS', 'MAX_QUESTIONS', 'MODEL_PLAN_SCHEMA', 'ModelCall', 'ModelPlanner',
           'ModelPlannerError', 'SYSTEM_PROMPT', 'parse_questions']
