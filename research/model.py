"""V4 自主研究层的跨模块冻结契约（research-contract-v0.1）。

本模块只定义数据结构与协议，不访问网络、不写数据库、不调用模型。
它是 ``research`` 包内各模块（planner / loop / verifier / pack）之间的唯一
共享边界；修改这里等于修改契约。

四条与 V4 架构一致的约束：

1. **研究问题是可核查的**。:class:`ResearchQuestion` 必须能映射为一个
   :class:`acquisition.model.Objective`；它描述「要核实什么」，不预置答案。
2. **覆盖不等于核验**。问题状态 ``covered`` 只表示已有候选证据（召回级判断），
   只有独立 :mod:`research.verifier` 才能把候选事实推进为 ``verified``。
3. **事实必须绑定逐字引文与页面版本**。:class:`CandidateFact` 同时携带
   ``quote``（页面原文）与 ``page_version``，不得用改写文本冒充原文。
4. **未知项显式保留**。未回答的 required 问题进入 ``unknowns``，不用推测填充。

本契约不复用 V3 的业务事实表：它只与 ``acquisition`` 的执行产物和
``context`` 的交付输入对接。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from acquisition.model import (
    DATE_RE,
    Objective,
    digest,
    now_iso,
    stable_id,
)

SCHEMA_VERSION = 'research-contract-v0.1'

#: 问题答案形态；与 ``acquisition.model.Objective.answer_kind`` 一一对应。
QUESTION_KINDS = ('date', 'text', 'presence', 'count')
#: 优先级：p0 必答、p1 应答、p2 可选补充。
PRIORITIES = ('p0', 'p1', 'p2')
#: 问题生命周期。``covered`` 仍是候选证据，``verified`` 才通过独立核验。
QUESTION_STATUSES = ('open', 'covered', 'verified', 'insufficient', 'skipped')
#: 来源角色只影响提示与排序，不代表事实权威性。
SOURCE_ROLES = ('official', 'media', 'community', 'store', 'database', 'unknown')
#: 研究停止原因（与 harness 的 stop_reason 语义兼容，可追加研究层专属原因）。
RESEARCH_STOP_REASONS = (
    'questions_covered',
    'questions_verified',
    'no_new_evidence',
    'sources_exhausted',
    'budget_exhausted',
    'max_steps',
    'blocked_page',
    'login_required',
    'open_failed',
    'planner_error',
    'runner_error',
)

_CJK_SPACE_RE = re.compile(r'(?<=[\u4e00-\u9fff])\s+|\s+(?=[\u4e00-\u9fff])')

#: 受控召回扩展：只为模板关键词补 1–2 个近义词，不做递归扩展。
#: 目的只是让「参与方式」这类问题也能召回「报名/参加」的句子；它不改变问题语义，
#: 也不进入事实核验——扩展词只影响候选证据召回，false positive 仍要过逐字核验。
_SYNONYMS: dict[str, tuple[str, ...]] = {
    '参与': ('报名', '参加'),
    '报名': ('参与', '参加'),
    '方式': ('方法', '途径'),
    '奖励': ('福利', '礼包', '道具'),
    '领取': ('获取', '兑换'),
    '玩家': ('用户', '网友'),
    '评论': ('留言', '反馈'),
    '反馈': ('回应', '评论'),
    # 「正式」不放进官方近义词：「正式开启」是时间表述，不是官方确认，会误报。
    '官方': ('官宣',),
    '公布': ('宣布', '公开'),
    '确认': ('证实', '官宣'),
    '宣布': ('公布', '官宣'),
    '争议': ('质疑', '风波'),
    '质疑': ('争议', '指责'),
    '风险': ('隐患', '警示'),
    '联动': ('联名', '合作'),
    '合作': ('联动', '联名'),
    '版本': ('更新', '补丁'),
    '更新': ('版本', '改动'),
    '时间': ('日期', '时段'),
    '开始': ('开启', '上线'),
    '结束': ('截止', '下线'),
    '截止': ('结束', '期限'),
    '公司': ('厂商', '企业'),
    # 「游戏」不放进产品近义词：几乎每篇游戏报道都会出现，等于没有约束。
    '产品': ('作品',),
    '影响': ('波及', '冲击'),
}


def expand_keywords(keywords: Iterable[str]) -> tuple[str, ...]:
    """原词 + 受控近义词，去重保序；只扩展一层。"""
    result: list[str] = []
    for keyword in keywords:
        word = str(keyword or '').strip()
        if not word:
            continue
        if word not in result:
            result.append(word)
        for synonym in _SYNONYMS.get(word, ()):
            if synonym not in result:
                result.append(synonym)
    return tuple(result)


def normalize_text(value: str) -> str:
    """空白归一：合并连续空白，去掉中文与数字之间的多余空格。

    与 ``context.engine.normalize`` 思路一致，但只做保守归整，不删标点、
    不做全半角转换——引文核验必须能回到页面原文。
    """
    text = str(value or '').replace('\u3000', ' ').replace('\xa0', ' ')
    text = re.sub(r'\s+', ' ', text).strip()
    return _CJK_SPACE_RE.sub('', text)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True)
class ResearchLead:
    """一条待研究的线索。它来自发现流、人工输入或上游事件，不是事实结论。"""

    lead_id: str
    title: str
    description: str = ''
    game: str = ''
    event_type: str = ''
    observed_at: str = ''
    source_urls: tuple[str, ...] = ()
    note: str = ''

    def __post_init__(self) -> None:
        _require(_nonempty(self.lead_id), 'lead_id 不能为空')
        _require(_nonempty(self.title), 'lead.title 不能为空')
        _require(isinstance(self.source_urls, tuple)
                 and all(isinstance(item, str) and item for item in self.source_urls),
                 'source_urls 须为非空字符串元组')
        if self.observed_at:
            _require(isinstance(self.observed_at, str), 'observed_at 必须为字符串')

    def as_dict(self) -> dict[str, Any]:
        return {'lead_id': self.lead_id, 'title': self.title,
                'description': self.description, 'game': self.game,
                'event_type': self.event_type, 'observed_at': self.observed_at,
                'source_urls': list(self.source_urls), 'note': self.note}


@dataclass(frozen=True)
class ResearchQuestion:
    """研究问题：要核实什么，而不是答案。

    ``keywords`` 只用于候选证据召回；缺少关键词时按 ``kind`` 的形态匹配
    （日期/数字/长度），仍然不是事实核验。
    """

    question_id: str
    text: str
    kind: str = 'text'
    priority: str = 'p1'
    required: bool = True
    region_hints: tuple[str, ...] = ()
    keywords: tuple[str, ...] = ()
    note: str = ''
    applicable: bool = True

    def __post_init__(self) -> None:
        _require(_nonempty(self.question_id), 'question_id 不能为空')
        _require(_nonempty(self.text), 'question.text 不能为空')
        _require(self.kind in QUESTION_KINDS, f'未知答案形态: {self.kind}')
        _require(self.priority in PRIORITIES, f'未知优先级: {self.priority}')
        _require(isinstance(self.region_hints, tuple)
                 and all(isinstance(item, str) for item in self.region_hints),
                 'region_hints 须为字符串元组')
        _require(isinstance(self.keywords, tuple)
                 and all(isinstance(item, str) and item.strip() for item in self.keywords),
                 'keywords 须为非空字符串元组')
        _require(isinstance(self.applicable, bool), 'applicable 必须为布尔值')

    def to_objective(self) -> Objective:
        """映射为取证目标；objective_id 直接复用 question_id，便于回填状态。"""
        return Objective(objective_id=self.question_id, question=self.text,
                         answer_kind=self.kind, region_hints=self.region_hints,
                         required=self.required)

    def matches(self, text: str) -> bool:
        """候选召回：这段文字是否可能回答本问题（不是事实核验）。

        ``date`` / ``count`` 的形态信号本身就是强召回，不受关键词门槛限制；
        ``text`` / ``presence`` 需要关键词聚焦，关键词为空时退化为长度判断。
        """
        normalized = normalize_text(text)
        if not normalized:
            return False
        if self.keywords and self.kind not in ('date', 'count'):
            if not any(normalize_text(word) in normalized for word in self.keywords):
                return False
        if self.kind == 'date':
            return bool(DATE_RE.search(normalized))
        if self.kind == 'count':
            return bool(re.search(r'\d+', normalized))
        if self.kind == 'presence':
            return len(normalized) >= 2
        return len(normalized) >= 6

    def as_dict(self) -> dict[str, Any]:
        return {'question_id': self.question_id, 'text': self.text, 'kind': self.kind,
                'priority': self.priority, 'required': self.required,
                'region_hints': list(self.region_hints),
                'keywords': list(self.keywords), 'note': self.note,
                'applicable': self.applicable}


@dataclass(frozen=True)
class CandidateSource:
    """一个候选来源页面。只允许公开 HTTPS 页面，且 host 必须在 allowlist 内。

    来源角色（official / media / community …）只用于排序与提示，不代表
    权威性，也不改变证据核验标准。
    """

    source_id: str
    url: str
    role: str = 'unknown'
    label: str = ''
    allowed_hosts: tuple[str, ...] = ()
    expected: tuple[str, ...] = ()
    note: str = ''

    def __post_init__(self) -> None:
        _require(_nonempty(self.source_id), 'source_id 不能为空')
        _require(_nonempty(self.url), 'source.url 不能为空')
        _require(self.role in SOURCE_ROLES, f'未知来源角色: {self.role}')
        _require(self.url.startswith('https://'), 'source.url 必须是公开 HTTPS 页面')
        _require(isinstance(self.allowed_hosts, tuple)
                 and all(isinstance(item, str) and item for item in self.allowed_hosts),
                 'allowed_hosts 须为非空字符串元组')
        _require(isinstance(self.expected, tuple)
                 and all(isinstance(item, str) and item for item in self.expected),
                 'expected 须为非空字符串元组')

    @property
    def host(self) -> str:
        from urllib.parse import urlsplit
        return (urlsplit(self.url).hostname or '').lower()

    def as_dict(self) -> dict[str, Any]:
        return {'source_id': self.source_id, 'url': self.url, 'role': self.role,
                'label': self.label, 'allowed_hosts': list(self.allowed_hosts),
                'expected': list(self.expected), 'note': self.note}


@dataclass(frozen=True)
class ResearchPlan:
    """一次研究任务的计划：要回答哪些问题、按什么顺序尝试哪些来源。

    ``trimmed`` 记录规划器判定「不适用于本线索」的问题及理由；被裁剪的问题
    仍保留在 ``questions`` 里（``applicable=False``），便于复查，不参与覆盖统计。
    """

    research_id: str
    lead: ResearchLead
    questions: tuple[ResearchQuestion, ...]
    sources: tuple[CandidateSource, ...]
    planner: str = 'template'
    created_at: str = ''
    trimmed: tuple[dict[str, Any], ...] = ()

    def __post_init__(self) -> None:
        _require(_nonempty(self.research_id), 'research_id 不能为空')
        _require(isinstance(self.questions, tuple) and bool(self.questions),
                 '计划至少需要一个研究问题')
        _require(isinstance(self.sources, tuple) and bool(self.sources),
                 '计划至少需要一个候选来源')
        ids = [item.question_id for item in self.questions]
        _require(len(ids) == len(set(ids)), 'question_id 必须唯一')
        source_ids = [item.source_id for item in self.sources]
        _require(len(source_ids) == len(set(source_ids)), 'source_id 必须唯一')
        known = set(ids)
        unknown = [item for source in self.sources for item in source.expected
                   if item not in known]
        _require(not unknown, f'source.expected 引用了未知问题: {unknown}')

    @property
    def required_questions(self) -> tuple[ResearchQuestion, ...]:
        return tuple(item for item in self.questions if item.required and item.applicable)

    def question(self, question_id: str) -> ResearchQuestion:
        for item in self.questions:
            if item.question_id == question_id:
                return item
        raise KeyError(question_id)

    def fingerprint(self) -> str:
        return stable_id('research_', {
            'lead': self.lead.as_dict(),
            'questions': [item.as_dict() for item in self.questions],
            'sources': [item.as_dict() for item in self.sources],
            'planner': self.planner,
            'trimmed': list(self.trimmed),
        })

    def as_dict(self) -> dict[str, Any]:
        return {'schema': SCHEMA_VERSION, 'research_id': self.research_id,
                'lead': self.lead.as_dict(),
                'questions': [item.as_dict() for item in self.questions],
                'sources': [item.as_dict() for item in self.sources],
                'planner': self.planner, 'created_at': self.created_at,
                'trimmed': list(self.trimmed)}


@dataclass
class QuestionState:
    """单个研究问题的运行时状态；由研究循环维护，策略/核验只读。"""

    question_id: str
    status: str = 'open'
    evidence_ids: list[str] = field(default_factory=list)
    attempts: int = 0
    last_source: str | None = None
    reason: str = ''

    def __post_init__(self) -> None:
        _require(self.status in QUESTION_STATUSES, f'未知问题状态: {self.status}')

    def open(self) -> bool:
        return self.status in ('open', 'insufficient')

    def satisfied(self) -> bool:
        """有候选证据或已核验；只用于决定是否继续花预算。"""
        return self.status in ('covered', 'verified')

    def as_dict(self) -> dict[str, Any]:
        return {'question_id': self.question_id, 'status': self.status,
                'evidence_ids': list(self.evidence_ids), 'attempts': self.attempts,
                'last_source': self.last_source, 'reason': self.reason}


@dataclass
class ResearchState:
    """可持久化的研究状态：问题进度、每个来源的执行摘要与预算。

    状态本身不保存证据原文；证据在 :class:`acquisition.store.AcquisitionStore`
    里按 capture_id 引用。这样恢复时不必重放页面，也能判断哪些问题仍缺证据。
    """

    research_id: str
    plan: ResearchPlan
    questions: dict[str, QuestionState] = field(default_factory=dict)
    source_runs: list[dict[str, Any]] = field(default_factory=list)
    spent: dict[str, int] = field(default_factory=lambda: {
        'units': 0, 'captures': 0, 'ocr_calls': 0, 'vlm_calls': 0})
    evidence_ids: list[str] = field(default_factory=list)
    steps: int = 0
    stop_reason: str = ''
    started_at: str = ''
    finished_at: str = ''
    notes: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        for key in ('units', 'captures', 'ocr_calls', 'vlm_calls'):
            self.spent[key] = int(self.spent.get(key) or 0)
        if not self.questions:
            self.questions = {item.question_id: QuestionState(item.question_id)
                              for item in self.plan.questions}
        missing = [item.question_id for item in self.plan.questions
                   if item.question_id not in self.questions]
        for question_id in missing:
            self.questions[question_id] = QuestionState(question_id)

    # ------------------------------------------------------------ 进度判断
    def question(self, question_id: str) -> QuestionState:
        return self.questions[question_id]

    def open_required(self) -> tuple[ResearchQuestion, ...]:
        """仍缺候选证据的必答问题，按计划顺序返回。"""
        return tuple(item for item in self.plan.required_questions
                     if self.questions[item.question_id].open())

    def open_all(self) -> tuple[ResearchQuestion, ...]:
        """所有仍缺候选证据且适用于本线索的问题（含可选问题）。"""
        return tuple(item for item in self.plan.questions
                     if item.applicable and self.questions[item.question_id].open())

    def not_applicable(self) -> tuple[ResearchQuestion, ...]:
        """规划器判定不适用于本线索的问题；不参与覆盖统计。"""
        return tuple(item for item in self.plan.questions if not item.applicable)

    def satisfied_required(self) -> int:
        return sum(1 for item in self.plan.required_questions
                   if self.questions[item.question_id].satisfied())

    def done(self) -> bool:
        """required 问题都有候选证据（不代表已核验，也不代表研究结论成立）。"""
        return not self.open_required()

    def mark_covered(self, question_id: str, evidence_ids: Iterable[str],
                     *, source_id: str | None = None) -> None:
        state = self.questions[question_id]
        for capture_id in evidence_ids:
            if capture_id and capture_id not in state.evidence_ids:
                state.evidence_ids.append(capture_id)
        if state.evidence_ids:
            state.status = 'covered'
            state.reason = '候选证据已获得，等待独立核验'
        if source_id:
            state.last_source = source_id

    def mark_insufficient(self, question_id: str, reason: str,
                          *, source_id: str | None = None) -> None:
        state = self.questions[question_id]
        state.attempts += 1
        if source_id:
            state.last_source = source_id
        if state.status != 'covered':
            state.status = 'insufficient'
            state.reason = reason

    def record_run(self, source_id: str, *, task_id: str, status: str,
                   stop_reason: str, gap: str | None, cost: Mapping[str, int],
                   evidence_count: int, error: str | None = None) -> None:
        self.source_runs.append({'source_id': source_id, 'task_id': task_id,
                                 'status': status, 'stop_reason': stop_reason,
                                 'gap': gap, 'cost': dict(cost),
                                 'evidence_count': evidence_count,
                                 'error': error, 'at': now_iso()})
        for key in ('units', 'captures', 'ocr_calls', 'vlm_calls'):
            self.spent[key] = self.spent.get(key, 0) + max(0, int(cost.get(key) or 0))
        self.steps += 1

    # ------------------------------------------------------------ 序列化
    def as_dict(self) -> dict[str, Any]:
        return {'schema': SCHEMA_VERSION, 'research_id': self.research_id,
                'plan': self.plan.as_dict(),
                'questions': {key: value.as_dict() for key, value in self.questions.items()},
                'source_runs': list(self.source_runs),
                'spent': dict(self.spent), 'steps': self.steps,
                'evidence_ids': list(self.evidence_ids),
                'stop_reason': self.stop_reason, 'started_at': self.started_at,
                'finished_at': self.finished_at, 'notes': list(self.notes)}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> 'ResearchState':
        plan = _plan_from_dict(value['plan'])
        questions = {}
        for key, item in (value.get('questions') or {}).items():
            questions[key] = QuestionState(
                question_id=key, status=item.get('status', 'open'),
                evidence_ids=list(item.get('evidence_ids') or []),
                attempts=int(item.get('attempts') or 0),
                last_source=item.get('last_source'),
                reason=str(item.get('reason') or ''))
        return cls(research_id=str(value['research_id']), plan=plan,
                   questions=questions,
                   source_runs=list(value.get('source_runs') or []),
                   spent=dict(value.get('spent') or {}),
                   evidence_ids=list(value.get('evidence_ids') or []),
                   steps=int(value.get('steps') or 0),
                   stop_reason=str(value.get('stop_reason') or ''),
                   started_at=str(value.get('started_at') or ''),
                   finished_at=str(value.get('finished_at') or ''),
                   notes=list(value.get('notes') or []))


@dataclass(frozen=True)
class CandidateFact:
    """一条候选事实：陈述 + 逐字引文 + 页面版本绑定。

    ``verified`` 默认 ``False``；只有 :mod:`research.verifier` 的确定性核验
    通过后才置真。核验是**代理判断**（引文逐字出现 + 答案形态相符），
    不声明语义层面的真假。
    """

    fact_id: str
    question_id: str
    text: str
    quote: str
    capture_id: str
    page_version: str
    source_url: str
    extraction: str
    verified: bool = False
    verifier: str | None = None
    note: str = ''

    def __post_init__(self) -> None:
        _require(_nonempty(self.fact_id), 'fact_id 不能为空')
        _require(_nonempty(self.question_id), 'fact.question_id 不能为空')
        _require(_nonempty(self.text), 'fact.text 不能为空')
        _require(_nonempty(self.quote), 'fact.quote 不能为空')
        _require(_nonempty(self.capture_id), 'fact.capture_id 不能为空')
        _require(_nonempty(self.page_version), 'fact.page_version 不能为空')
        _require(isinstance(self.extraction, str) and self.extraction, 'fact.extraction 不能为空')
        _require(not self.verified or bool(self.verifier), 'verified 事实必须记录 verifier')

    def as_dict(self) -> dict[str, Any]:
        return {'fact_id': self.fact_id, 'question_id': self.question_id,
                'text': self.text, 'quote': self.quote,
                'capture_id': self.capture_id, 'page_version': self.page_version,
                'source_url': self.source_url, 'extraction': self.extraction,
                'verified': self.verified, 'verifier': self.verifier, 'note': self.note}


@dataclass(frozen=True)
class ResearchOutcome:
    """一次研究任务的最终产出；可直接交给打包器生成业务事件包。

    ``unknowns`` 必须显式列出未解决的 required 问题；``verified`` 只表示
    通过了确定性代理核验，不表示运营可用或事实绝对正确。
    """

    research_id: str
    plan: ResearchPlan
    questions: tuple[QuestionState, ...]
    facts: tuple[CandidateFact, ...]
    unknowns: tuple[str, ...]
    sources_attempted: tuple[str, ...]
    stop_reason: str
    cost: dict[str, int]
    evidence_ids: tuple[str, ...] = ()
    not_applicable: tuple[str, ...] = ()
    started_at: str = ''
    finished_at: str = ''
    notes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _require(_nonempty(self.research_id), 'outcome.research_id 不能为空')
        _require(self.stop_reason in RESEARCH_STOP_REASONS, f'未知研究停止原因: {self.stop_reason}')
        _require(isinstance(self.facts, tuple)
                 and all(isinstance(item, CandidateFact) for item in self.facts),
                 'facts 须为 CandidateFact 元组')
        _require(isinstance(self.unknowns, tuple), 'unknowns 须为元组')

    @property
    def verified_facts(self) -> tuple[CandidateFact, ...]:
        return tuple(item for item in self.facts if item.verified)

    def coverage(self) -> tuple[int, int]:
        required = self.plan.required_questions
        covered = sum(1 for item in required
                      if self._state(item.question_id).satisfied())
        return covered, len(required)

    def _state(self, question_id: str) -> QuestionState:
        for item in self.questions:
            if item.question_id == question_id:
                return item
        return QuestionState(question_id)

    def as_dict(self) -> dict[str, Any]:
        return {'schema': SCHEMA_VERSION, 'research_id': self.research_id,
                'plan': self.plan.as_dict(),
                'questions': [item.as_dict() for item in self.questions],
                'facts': [item.as_dict() for item in self.facts],
                'unknowns': list(self.unknowns),
                'sources_attempted': list(self.sources_attempted),
                'evidence_ids': list(self.evidence_ids),
                'not_applicable': list(self.not_applicable),
                'stop_reason': self.stop_reason, 'cost': dict(self.cost),
                'started_at': self.started_at, 'finished_at': self.finished_at,
                'notes': list(self.notes)}


def _plan_from_dict(value: Mapping[str, Any]) -> ResearchPlan:
    lead = ResearchLead(
        lead_id=str(value['lead']['lead_id']), title=str(value['lead']['title']),
        description=str(value['lead'].get('description') or ''),
        game=str(value['lead'].get('game') or ''),
        event_type=str(value['lead'].get('event_type') or ''),
        observed_at=str(value['lead'].get('observed_at') or ''),
        source_urls=tuple(value['lead'].get('source_urls') or ()),
        note=str(value['lead'].get('note') or ''))
    questions = tuple(ResearchQuestion(
        question_id=str(item['question_id']), text=str(item['text']),
        kind=str(item.get('kind') or 'text'),
        priority=str(item.get('priority') or 'p1'),
        required=bool(item.get('required', True)),
        region_hints=tuple(item.get('region_hints') or ()),
        keywords=tuple(item.get('keywords') or ()),
        note=str(item.get('note') or ''),
        applicable=bool(item.get('applicable', True)))
        for item in value['questions'])
    sources = tuple(CandidateSource(
        source_id=str(item['source_id']), url=str(item['url']),
        role=str(item.get('role') or 'unknown'),
        label=str(item.get('label') or ''),
        allowed_hosts=tuple(item.get('allowed_hosts') or ()),
        expected=tuple(item.get('expected') or ()),
        note=str(item.get('note') or ''))
        for item in value['sources'])
    return ResearchPlan(research_id=str(value['research_id']), lead=lead,
                        questions=questions, sources=sources,
                        planner=str(value.get('planner') or 'template'),
                        created_at=str(value.get('created_at') or ''),
                        trimmed=tuple(item for item in (value.get('trimmed') or ())
                                      if isinstance(item, dict)))


def plan_digest(plan: ResearchPlan) -> str:
    """计划指纹（不含 created_at），用于判断恢复时的计划是否漂移。"""
    return digest({'lead': plan.lead.as_dict(),
                   'questions': [item.as_dict() for item in plan.questions],
                   'sources': [item.as_dict() for item in plan.sources],
                   'planner': plan.planner})


_SENTENCE_END_RE = re.compile(r'(?<=[。！？!?；;])\s*')
_CLAUSE_SPLIT_RE = re.compile(r'(?<=[，,、：:])\s*')


def sentence_split(text: str, *, max_chars: int = 120) -> tuple[str, ...]:
    """按「行 → 句 → 子句」切分，供从证据正文中抽取候选事实与逐字引文。

    真实 TapTap 正文常用换行分隔段落，且单段可能很长；先保留换行，再按句末标点
    切分，超长句按逗号/顿号/冒号切子句后重新聚合到 ``max_chars`` 以内。只做确定性
    切分，不删词、不改写，保证 ``quote`` 能回到原文。
    """
    parts: list[str] = []
    for line in re.split(r'[\r\n]+', str(text or '')):
        normalized = normalize_text(line)
        if not normalized:
            continue
        for sentence in _SENTENCE_END_RE.split(normalized):
            sentence = sentence.strip()
            if not sentence:
                continue
            if len(sentence) <= max_chars:
                parts.append(sentence)
                continue
            buffer = ''
            for clause in _CLAUSE_SPLIT_RE.split(sentence):
                clause = clause.strip()
                if not clause:
                    continue
                if buffer and len(buffer) + len(clause) > max_chars:
                    parts.append(buffer)
                    buffer = clause
                else:
                    buffer += clause
            if buffer:
                parts.append(buffer)
    return tuple(parts)


__all__ = [
    'SCHEMA_VERSION', 'QUESTION_KINDS', 'PRIORITIES', 'QUESTION_STATUSES',
    'SOURCE_ROLES', 'RESEARCH_STOP_REASONS',
    'CandidateFact', 'CandidateSource', 'QuestionState', 'ResearchLead',
    'ResearchOutcome', 'ResearchPlan', 'ResearchQuestion', 'ResearchState',
    'expand_keywords', 'normalize_text', 'plan_digest', 'sentence_split',
]
