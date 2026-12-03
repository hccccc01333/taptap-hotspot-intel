"""缺口驱动的自主研究循环：线索 → 多来源取证 → 覆盖判断 → 核验 → 产出。

循环语义（与 V4 架构 4.4 / 9.x 一致）：

1. 按计划顺序遍历候选来源；每个来源构造一个只含**当前未覆盖问题**的
   :class:`acquisition.model.ResearchGoal`，交给现有
   :class:`acquisition.harness.AcquisitionHarness` 执行。
2. harness 负责预算、幂等、阻塞页拦截、租约与恢复；本循环不重复实现这些，
   只维护「问题是否已有候选证据」的研究状态。
3. 一个问题只有在证据文本中抽到能回答它的句子后才标记 ``covered``；
   ``covered`` 仍是候选，必须经 :mod:`research.verifier` 才能 ``verified``。
4. 全部 required 问题覆盖、预算耗尽、或来源耗尽时停止；未解决的问题进入
   ``unknowns``。任何来源失败都记录在 ``source_runs``，不重试到成功。

预算与成本：``Budget.units`` 是跨来源累计的硬上限；每个来源拿到的子预算
是「总预算 − 已花」，所以多个来源不会各自重复使用同一份预算。
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable

from acquisition.harness import AcquisitionHarness
from acquisition.model import (
    DATE_RE,
    Budget,
    Evidence,
    PageDriver,
    ResearchGoal,
    TaskTrace,
    now_iso,
)
from acquisition.policy import AdaptiveObservationPolicy
from acquisition.store import AcquisitionStore

from .model import (
    CandidateFact,
    CandidateSource,
    ResearchOutcome,
    ResearchPlan,
    ResearchQuestion,
    ResearchState,
    normalize_text,
    sentence_split,
    stable_id,
)
from .verifier import DeterministicFactVerifier, verify_facts


class ResearchRunnerError(RuntimeError):
    """研究循环无法继续（配置错误或不可恢复状态）。"""


DriverFactory = Callable[[CandidateSource], PageDriver]

#: 永远排除的噪声标记：版权、站点信息等，任何问题都不该把它们当证据。
_NOISE_ALWAYS = ('©', '版权所有', 'copyright', 'all rights reserved')
#: 只有短句才排除的导航词：长句里出现「登录」可能是「登录后可参与」这类有用信息。
_NOISE_SHORT = ('首页', '登录', '注册', '菜单', '导航', '客服', '隐私政策', '用户协议', '下载客户端')
#: 页面元信息（浏览数、点赞数等）：不是正文事实。
_NOISE_META_RE = re.compile(r'\d+\s*(?:浏览|点赞|收藏|回复|阅读)')
#: 登录/引导类强噪声短语：出现在句子里就说明这是页面提示，不是内容。
_NOISE_PROMPT_RE = re.compile(r'确认登录|点击登录|扫码登录|下载\s*app|app\s*下载|打开\s*app|'
                              r'客户端下载|点击下载|立即下载', re.I)
#: 纯时间戳行（如 2026-10-20 11:12:56）：单独出现不是事实。
_TIMESTAMP_RE = re.compile(r'^\d{4}[-/]\d{1,2}[-/]\d{1,2}'
                           r'(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?$')
#: 「日期（平台）」形式的元信息行（如 2026年10月23日（PC））。
_DATE_PLATFORM_RE = re.compile(r'^\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日\s*[（(][^）)]{1,20}[)）]$')
#: 广告/福利诱导：含这些词且很短，通常不是正文。
_PROMO_RE = re.compile(r'(抽奖|福利|大奖|领取礼包|限时活动.*(?:领取|抽))')


def _usable_sentence(sentence: str, question: ResearchQuestion) -> bool:
    """句级噪声过滤：只排除明显的导航/元信息/登录提示/广告，不做语义判断。

    这是召回级启发式，宁可保留可疑句交给核验，也不在这里替模型判断事实。
    """
    text = normalize_text(sentence)
    if not text:
        return False
    lowered = text.lower()
    if any(token in lowered for token in _NOISE_ALWAYS):
        return False
    if _NOISE_META_RE.search(text):
        return False
    if _NOISE_PROMPT_RE.search(text):
        return False
    if _TIMESTAMP_RE.match(text) or _DATE_PLATFORM_RE.match(text):
        return False
    if _PROMO_RE.search(text) and len(text) < 30:
        return False
    if text.startswith('#') and question.kind != 'date':
        # 话题标签行不是正文事实；日期类问题仍允许从中召回（标签里可能含日期）。
        return False
    if '登录' in text and len(text) < 20:
        return False
    if len(text) < 12 and any(token in lowered for token in _NOISE_SHORT):
        return False
    if question.kind not in ('date', 'count') and len(text) < 6:
        return False
    return True


#: 事实引文的目标长度上限；超长句优先取能回答该问题的最短子句窗口。
_QUOTE_MAX_CHARS = 80
_CLAUSE_RE = re.compile(r'(?<=[，,、：:])\s*')


def _fact_quote(sentence: str, question: ResearchQuestion) -> str:
    """从候选句里选一段逐字引文：短句原样返回，长句取最相关的子句。

    只做子串选择，不改写、不拼接；找不到更短的相关子句时保留原句，
    宁可长一点也不能破坏「引文可回到原文」的约束。
    """
    if len(sentence) <= _QUOTE_MAX_CHARS:
        return sentence
    clauses = [item.strip() for item in _CLAUSE_RE.split(sentence) if item.strip()]
    hits = [item for item in clauses if question.matches(item)]
    if hits:
        return min(hits, key=len)
    return sentence


def _has_context(quote: str, question: ResearchQuestion) -> bool:
    """日期型引文必须带上下文：孤立的「11月13日」不是可交付事实。

    ``text`` / ``presence`` 型不受此限制（它们的关键词门槛已经提供上下文）。
    """
    if question.kind != 'date':
        return True
    stripped = DATE_RE.sub('', quote).strip(' ，,。.、：:；;()（）[]【】')
    return len(stripped) >= 2


def _safe_event_id(value: str) -> str:
    import re
    slug = re.sub(r'[^A-Za-z0-9_.-]+', '_', str(value or '')).strip('._-')
    return slug[:80] or 'research'


class ResearchRunner:
    """把计划执行成研究产出。

    :param driver_factory: 每个候选来源返回一个 :class:`PageDriver`
        （真实浏览器或冻结回放）；循环不关心具体后端。
    :param store: 共享的 :class:`AcquisitionStore`；证据按 capture_id 引用。
    :param policy: 观察策略，缺省 ``AdaptiveObservationPolicy``（动态观察基线）。
    :param router: 可选 :class:`acquisition.router.AcquisitionRouter`。
    :param budgets: 跨来源的总预算，缺省 24 units / 8 captures / 30 steps。
    :param fact_limit: 每个问题每个来源最多抽取的候选事实数（控制输出规模）。
    :param verifier: 事实核验器，缺省确定性引文核验。
    """

    def __init__(self, *, driver_factory: DriverFactory, store: AcquisitionStore,
                 policy: Any | None = None, router: Any | None = None,
                 budgets: Budget | None = None, fact_limit: int = 3,
                 verifier: DeterministicFactVerifier | None = None) -> None:
        if not callable(driver_factory):
            raise TypeError('driver_factory 必须可调用')
        if not isinstance(store, AcquisitionStore):
            raise TypeError('store 必须是 AcquisitionStore')
        if fact_limit < 1:
            raise ValueError('fact_limit 必须为正整数')
        self.driver_factory = driver_factory
        self.store = store
        self.policy = policy if policy is not None else AdaptiveObservationPolicy()
        self.router = router
        self.budgets = budgets or Budget(max_units=24, max_captures=8,
                                         max_ocr_calls=8, max_vlm_calls=0,
                                         max_steps=30)
        self.fact_limit = fact_limit
        self.verifier = verifier or DeterministicFactVerifier()

    # ------------------------------------------------------------------ 入口
    def run(self, plan: ResearchPlan, *, state_path: str | Path | None = None,
            resume: bool = False) -> ResearchOutcome:
        """执行计划并返回研究产出。

        ``resume=True`` 且 ``state_path`` 存在时，从状态文件恢复：
        跳过已记录运行的来源，继续未覆盖的问题。计划漂移（同一研究 id
        但问题/来源变化）会拒绝恢复，避免把两份不同计划的状态混在一起。
        """
        if not isinstance(plan, ResearchPlan):
            raise TypeError('plan 必须是 ResearchPlan')
        state = self._load_or_create(plan, state_path, resume)
        state.started_at = state.started_at or now_iso()
        done_sources = {item['source_id'] for item in state.source_runs
                        if item.get('status') in ('succeeded', 'blocked', 'failed')}

        stopped = ''
        for source in plan.sources:
            if state.done():
                stopped = 'questions_covered'
                break
            if source.source_id in done_sources:
                continue
            remaining = self._remaining_budget(state)
            if remaining is None:
                stopped = 'budget_exhausted'
                break
            try:
                trace = self._run_source(plan, state, source, remaining)
            except Exception as exc:  # 单个来源失败不能拖垮整次研究
                state.record_run(source.source_id, task_id=f'{plan.research_id}:{source.source_id}',
                                 status='failed', stop_reason='runner_error',
                                 gap='runner_error', cost={}, evidence_count=0,
                                 error=f'{type(exc).__name__}: {exc}')
                self._save(state, state_path)
                continue
            self._absorb(plan, state, source, trace)
            self._save(state, state_path)

        if not stopped:
            if state.done():
                stopped = 'questions_covered'
            elif self._remaining_budget(state) is None:
                stopped = 'budget_exhausted'
            else:
                stopped = 'sources_exhausted'
        state.stop_reason = stopped
        state.finished_at = now_iso()
        self._save(state, state_path)
        return self._outcome(plan, state)

    # ------------------------------------------------------------- 单来源执行
    def _run_source(self, plan: ResearchPlan, state: ResearchState,
                    source: CandidateSource, budgets: Budget) -> TaskTrace:
        open_questions = state.open_all()
        if not open_questions:
            raise ResearchRunnerError('没有待覆盖的问题，不应调用来源执行')
        goal = ResearchGoal(
            task_id=f'{plan.research_id}:{source.source_id}',
            question=plan.lead.title,
            objectives=tuple(item.to_objective() for item in open_questions),
            allowed_hosts=source.allowed_hosts or (source.host,),
            policy_note=f'={source.role}:{source.label}')
        driver = self.driver_factory(source)
        harness = AcquisitionHarness(driver, self.policy, self.store,
                                     backend=getattr(driver, 'backend', 'playwright'),
                                     budgets=budgets, router=self.router)
        try:
            return harness.run(goal)
        finally:
            try:
                driver.close()
            except Exception:
                pass

    def _absorb(self, plan: ResearchPlan, state: ResearchState,
                source: CandidateSource, trace: TaskTrace) -> None:
        """把一次来源执行结果吸收进研究状态：只标记「有候选证据」。"""
        open_questions = {item.question_id: item for item in state.open_all()}
        evidence_list = list(trace.evidence)
        for evidence in evidence_list:
            if evidence.capture_id not in state.evidence_ids:
                state.evidence_ids.append(evidence.capture_id)
        covered: dict[str, list[str]] = {}
        for evidence in evidence_list:
            for question in plan.questions:
                if question.question_id not in open_questions:
                    continue
                if not self._evidence_answers(question, evidence):
                    continue
                covered.setdefault(question.question_id, []).append(evidence.capture_id)
        for question_id, capture_ids in covered.items():
            state.mark_covered(question_id, capture_ids, source_id=source.source_id)
        for question in open_questions.values():
            if question.question_id not in covered:
                state.mark_insufficient(
                    question.question_id,
                    f'来源 {source.source_id} 执行结束但未取得可回答该问题的证据',
                    source_id=source.source_id)
        state.record_run(source.source_id, task_id=f'{plan.research_id}:{source.source_id}',
                         status=trace.status, stop_reason=trace.stop_reason,
                         gap=trace.gap, cost=trace.cost.as_dict(),
                         evidence_count=len(evidence_list))

    @staticmethod
    def _evidence_answers(question: ResearchQuestion, evidence: Evidence) -> bool:
        """证据里是否至少有一句可能回答该问题（召回级，不是事实核验）。"""
        if not evidence.text.strip():
            return False
        for sentence in sentence_split(evidence.text):
            if not _usable_sentence(sentence, question):
                continue
            if question.matches(sentence):
                return True
        return False

    # ------------------------------------------------------------------ 产出
    def _outcome(self, plan: ResearchPlan, state: ResearchState) -> ResearchOutcome:
        facts = self._extract_facts(plan, state)
        evidence_by_capture: dict[str, Evidence] = {}
        for fact in facts:
            if fact.capture_id in evidence_by_capture:
                continue
            evidence = self.store.evidence_by_capture(fact.capture_id)
            if evidence is not None:
                evidence_by_capture[fact.capture_id] = evidence
        questions = {item.question_id: item for item in plan.questions}
        verified, verifications = verify_facts(facts, evidence_by_capture, questions,
                                               verifier=self.verifier)
        unknowns = tuple(item.question_id for item in plan.required_questions
                         if not state.question(item.question_id).satisfied())
        for question_id in unknowns:
            state.question(question_id).reason = (
                state.question(question_id).reason
                or '未取得可回答该问题的候选证据')
        not_applicable = tuple(item.question_id for item in state.not_applicable())
        attempted = tuple(item['source_id'] for item in state.source_runs)
        notes = list(state.notes)
        notes.append(f'共尝试 {len(attempted)} 个来源，停止原因 {state.stop_reason}；'
                     '覆盖判定为召回级，事实核验为确定性代理，均不代表运营可用')
        if not_applicable:
            notes.append(f'规划器判定 {len(not_applicable)} 个问题不适用于本线索，'
                         '不参与覆盖统计：' + ', '.join(not_applicable))
        return ResearchOutcome(
            research_id=plan.research_id, plan=plan,
            questions=tuple(state.questions[key] for key in
                            [item.question_id for item in plan.questions]),
            facts=verified, unknowns=unknowns, sources_attempted=attempted,
            stop_reason=state.stop_reason, cost=dict(state.spent),
            evidence_ids=tuple(state.evidence_ids),
            not_applicable=not_applicable,
            started_at=state.started_at, finished_at=state.finished_at,
            notes=tuple(notes))

    def _extract_facts(self, plan: ResearchPlan,
                       state: ResearchState) -> tuple[CandidateFact, ...]:
        """从已覆盖问题的证据里抽候选事实：整句 + 逐字引文，不跨句拼接。"""
        facts: list[CandidateFact] = []
        seen: set[tuple[str, str]] = set()
        for question in plan.questions:
            question_state = state.question(question.question_id)
            if not question_state.satisfied():
                continue
            picked = 0
            for capture_id in question_state.evidence_ids:
                if picked >= self.fact_limit:
                    break
                evidence = self.store.evidence_by_capture(capture_id)
                if evidence is None:
                    continue
                for sentence in sentence_split(evidence.text):
                    if picked >= self.fact_limit:
                        break
                    if not _usable_sentence(sentence, question):
                        continue
                    if not question.matches(sentence):
                        continue
                    quote = normalize_text(_fact_quote(sentence, question))
                    if not quote:
                        continue
                    if not _has_context(quote, question):
                        continue
                    key = (question.question_id, quote)
                    if key in seen:
                        continue
                    seen.add(key)
                    facts.append(CandidateFact(
                        fact_id=stable_id('fact_', {'question': question.question_id,
                                                    'capture': capture_id,
                                                    'quote': quote}),
                        question_id=question.question_id,
                        text=quote, quote=quote, capture_id=capture_id,
                        page_version=evidence.page_version,
                        source_url=evidence.source_url,
                        extraction=evidence.extraction,
                        note='确定性抽取：整句候选，不是事实结论'))
                    picked += 1
        return tuple(facts)

    # ------------------------------------------------------------------ 预算
    def _remaining_budget(self, state: ResearchState) -> Budget | None:
        units = self.budgets.max_units - int(state.spent.get('units') or 0)
        captures = self.budgets.max_captures - int(state.spent.get('captures') or 0)
        ocr = self.budgets.max_ocr_calls - int(state.spent.get('ocr_calls') or 0)
        if units <= 0 or captures <= 0:
            return None
        return Budget(max_units=units, max_captures=max(0, captures),
                      max_ocr_calls=max(0, ocr),
                      max_vlm_calls=max(0, self.budgets.max_vlm_calls
                                        - int(state.spent.get('vlm_calls') or 0)),
                      max_steps=self.budgets.max_steps)

    # ------------------------------------------------------------------ 状态
    def _load_or_create(self, plan: ResearchPlan, state_path: str | Path | None,
                        resume: bool) -> ResearchState:
        if resume and state_path:
            path = Path(state_path)
            if path.exists():
                try:
                    payload = json.loads(path.read_text(encoding='utf-8'))
                except (OSError, json.JSONDecodeError) as exc:
                    raise ResearchRunnerError(f'研究状态文件无法读取: {exc}') from exc
                state = ResearchState.from_dict(payload)
                if state.research_id != plan.research_id:
                    raise ResearchRunnerError(
                        f'状态文件属于另一研究 {state.research_id}，拒绝混用')
                if state.plan.fingerprint() != plan.fingerprint():
                    raise ResearchRunnerError(
                        '计划已变化（问题或来源不同），拒绝恢复旧状态；'
                        '请换一个 state_path 或重新开始')
                return state
        return ResearchState(research_id=plan.research_id, plan=plan)

    def _save(self, state: ResearchState, state_path: str | Path | None) -> None:
        if not state_path:
            return
        path = Path(state_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + '.tmp')
        tmp.write_text(json.dumps(state.as_dict(), ensure_ascii=False,
                                  indent=2, sort_keys=True), encoding='utf-8')
        tmp.replace(path)


__all__ = ['ResearchRunner', 'ResearchRunnerError']
