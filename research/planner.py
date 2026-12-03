"""线索 → 研究计划：确定性模板优先，模型增强留作可选扩展。

设计原则（与 V4 架构 1.4 / 7.3 一致）：

1. **先确定性、后可学习**。模板是冻结基线：同一线索永远得到同一计划，
   没有模型调用、没有网络请求，可离线复现。模型规划只能作为候选策略，
   必须与模板在同一批线索上对照后才有资格替换默认路径。
2. **不编造来源**。规划器只接受显式来源（调用方传入或线索自带 URL）；
   没有来源时抛 :class:`PlannerError`，把缺口留给上游（来源发现能力属
   V4.01 的 search 通道，尚未实现，不能在这里假装有）。
3. **问题是可核查的**。每个问题必须能映射为 ``acquisition.model.Objective``，
   并声明答案形态与召回关键词；它们只描述「要核实什么」。

真实热点验证前，本模块只在合成线索与 fixture 来源上使用。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Iterable, Sequence
from urllib.parse import urlsplit

from acquisition.model import now_iso, stable_id

from .model import (
    CandidateSource,
    ResearchLead,
    ResearchPlan,
    ResearchQuestion,
    expand_keywords,
    normalize_text,
)


class PlannerError(ValueError):
    """线索不满足规划前提（例如没有任何候选来源）。"""


#: 事件类型 → 问题模板。``kind`` 与 Objective.answer_kind 对应；
#: ``priority`` p0/p1 默认必答，p2 默认可选；``regions`` 是证据区域先验
#: （与 ``acquisition.model.REGION_ROLES`` 一致），只影响观察顺序与候选区域，
#: 不产生事实结论。
_EVENT_TEMPLATES: dict[str, tuple[dict, ...]] = {
    'collab': (
        {'id': 'confirmed', 'text': '该联动是否已由官方正式确认？', 'kind': 'presence',
         'priority': 'p0', 'keywords': ('官方', '确认', '公布', '宣布', '联动'),
         'regions': ('article_body',)},
        {'id': 'partner', 'text': '联动对象或合作方是谁？', 'kind': 'text',
         'priority': 'p0', 'keywords': ('联动', '合作', '对象'),
         'regions': ('article_body',)},
        {'id': 'window', 'text': '活动开始与结束时间是什么？', 'kind': 'date',
         'priority': 'p0', 'keywords': (),
         'regions': ('activity_rules', 'article_body')},
        {'id': 'participation', 'text': '参与方式是什么？', 'kind': 'text',
         'priority': 'p1', 'keywords': ('参与', '报名', '方式'),
         'regions': ('activity_rules', 'article_body')},
        {'id': 'rewards', 'text': '参与奖励是什么？', 'kind': 'text',
         'priority': 'p1', 'keywords': ('奖励', '领取', '获得'),
         'regions': ('activity_rules', 'article_body')},
        {'id': 'player_voice', 'text': '玩家主要讨论什么？', 'kind': 'text',
         'priority': 'p1', 'keywords': ('玩家', '评论', '反馈', '讨论'),
         'regions': ('comments',)},
        {'id': 'risk', 'text': '是否存在争议、版权或授权风险？', 'kind': 'presence',
         'priority': 'p0', 'keywords': ('争议', '质疑', '风险', '版权', '授权'),
         'regions': ('article_body', 'comments')},
    ),
    'patch': (
        {'id': 'confirmed', 'text': '该版本更新是否已由官方确认？', 'kind': 'presence',
         'priority': 'p0', 'keywords': ('官方', '确认', '更新', '公告'),
         'regions': ('article_body',)},
        {'id': 'release_time', 'text': '版本上线时间是什么？', 'kind': 'date',
         'priority': 'p0', 'keywords': (),
         'regions': ('article_body', 'activity_rules')},
        {'id': 'changes', 'text': '本次更新的核心改动是什么？', 'kind': 'text',
         'priority': 'p0', 'keywords': ('更新', '调整', '改动', '新增'),
         'regions': ('article_body',)},
        {'id': 'activities', 'text': '版本配套活动有哪些？', 'kind': 'text',
         'priority': 'p1', 'keywords': ('活动', '版本'),
         'regions': ('activity_rules', 'article_body')},
        {'id': 'player_voice', 'text': '玩家对新版本的主要反馈是什么？', 'kind': 'text',
         'priority': 'p1', 'keywords': ('玩家', '评论', '反馈'),
         'regions': ('comments',)},
        {'id': 'risk', 'text': '是否存在争议或风险信号？', 'kind': 'presence',
         'priority': 'p1', 'keywords': ('争议', '质疑', '风险', 'bug'),
         'regions': ('article_body', 'comments')},
    ),
    'event': (
        {'id': 'confirmed', 'text': '该活动是否已正式公布？', 'kind': 'presence',
         'priority': 'p0', 'keywords': ('官方', '公布', '确认', '宣布'),
         'regions': ('article_body',)},
        {'id': 'window', 'text': '活动开始与结束时间是什么？', 'kind': 'date',
         'priority': 'p0', 'keywords': ('时间', '开始', '结束', '截止'),
         'regions': ('activity_rules', 'article_body')},
        {'id': 'participation', 'text': '参与方式是什么？', 'kind': 'text',
         'priority': 'p1', 'keywords': ('参与', '报名', '方式'),
         'regions': ('activity_rules', 'article_body')},
        {'id': 'rewards', 'text': '活动奖励是什么？', 'kind': 'text',
         'priority': 'p1', 'keywords': ('奖励', '领取', '获得'),
         'regions': ('activity_rules', 'article_body')},
        {'id': 'player_voice', 'text': '玩家主要讨论什么？', 'kind': 'text',
         'priority': 'p2', 'keywords': ('玩家', '评论', '反馈'),
         'regions': ('comments',)},
    ),
    'controversy': (
        {'id': 'what', 'text': '争议的具体内容是什么？', 'kind': 'text',
         'priority': 'p0', 'keywords': ('争议', '质疑', '投诉', '问题'),
         'regions': ('article_body',)},
        {'id': 'response', 'text': '官方是否作出回应？', 'kind': 'presence',
         'priority': 'p0', 'keywords': ('官方', '回应', '声明', '致歉'),
         'regions': ('article_body',)},
        {'id': 'player_reaction', 'text': '玩家群体的主要反应是什么？', 'kind': 'text',
         'priority': 'p0', 'keywords': ('玩家', '评论', '反馈', '不满'),
         'regions': ('comments', 'article_body')},
        {'id': 'timeline', 'text': '争议发生与回应的关键时间点是什么？', 'kind': 'date',
         'priority': 'p1', 'keywords': (),
         'regions': ('article_body',)},
        {'id': 'risk', 'text': '是否存在合规、版权或舆情扩散风险？', 'kind': 'presence',
         'priority': 'p0', 'keywords': ('风险', '版权', '合规', '扩散'),
         'regions': ('article_body', 'comments')},
    ),
    'industry': (
        {'id': 'what', 'text': '该行业事件的具体内容是什么？', 'kind': 'text',
         'priority': 'p0', 'keywords': ('宣布', '发布', '收购', '合作', '裁员'),
         'regions': ('article_body',)},
        {'id': 'who', 'text': '涉及哪些公司或产品？', 'kind': 'text',
         'priority': 'p0', 'keywords': ('公司', '产品', '品牌'),
         'regions': ('article_body',)},
        {'id': 'when', 'text': '事件发生时间是什么？', 'kind': 'date',
         'priority': 'p1', 'keywords': (),
         'regions': ('article_body',)},
        {'id': 'impact', 'text': '对玩家或市场可能的影响是什么？', 'kind': 'text',
         'priority': 'p2', 'keywords': ('影响', '玩家', '市场'),
         'regions': ('article_body', 'comments')},
    ),
}

#: 默认模板：线索类型未知时使用的通用问题集。
_DEFAULT_TEMPLATE: tuple[dict, ...] = (
    {'id': 'what', 'text': '这件事的具体内容是什么？', 'kind': 'text',
     'priority': 'p0', 'keywords': (), 'regions': ('article_body',)},
    {'id': 'who', 'text': '涉及哪些主体（游戏、公司、角色等）？', 'kind': 'text',
     'priority': 'p0', 'keywords': (), 'regions': ('article_body',)},
    {'id': 'when', 'text': '关键日期或时间点是什么？', 'kind': 'date',
     'priority': 'p0', 'keywords': (), 'regions': ('article_body',)},
    {'id': 'confirmed', 'text': '是否已由官方或权威来源确认？', 'kind': 'presence',
     'priority': 'p0', 'keywords': ('官方', '确认', '公布', '宣布'),
     'regions': ('article_body',)},
    {'id': 'player_voice', 'text': '玩家或社区的主要讨论是什么？', 'kind': 'text',
     'priority': 'p1', 'keywords': ('玩家', '评论', '讨论', '社区'),
     'regions': ('comments',)},
)

_EVENT_ALIASES = {
    'collab': 'collab', '联动': 'collab', '合作': 'collab',
    'patch': 'patch', 'update': 'patch', 'update_event': 'patch', '版本': 'patch', '更新': 'patch',
    'event': 'event', 'activity': 'event', '活动': 'event', '节日': 'event',
    'controversy': 'controversy', 'dispute': 'controversy', '争议': 'controversy', '舆情': 'controversy',
    'industry': 'industry', 'market': 'industry', '行业': 'industry',
}

#: 活动语境标记：线索里出现这些词时，不裁剪参与/奖励问题（宁可多问，不可少问）。
_ACTIVITY_MARKERS = ('活动', '联动', '联名', '版本', '更新', '上线', '开启',
                     '预约', '福利', '赛季')

#: 内容驱动的裁剪规则：线索特征命中时，把对应问题标为「不适用于本线索」。
#: 只降低适用范围，不删除问题；裁剪理由会写进计划，便于复查。
_TRIM_RULES: tuple[dict, ...] = (
    {
        'id': 'revenue_report',
        'markers': ('营收', '收入', '流水', '畅销', '销量', '财报'),
        'drop': ('participation', 'rewards', 'player_voice'),
        'reason': '营收/榜单类线索通常不含活动规则、奖励或玩家讨论',
    },
    {
        'id': 'leak_rumor',
        'markers': ('爆料', '泄露', '传闻', '疑似', '据传', '未证实', '舅舅'),
        'drop': ('participation', 'rewards'),
        'reason': '爆料/传闻类线索通常没有正式的活动规则与奖励',
    },
    {
        'id': 'controversy_report',
        'markers': ('争议', '质疑', '投诉', '道歉', '抄袭', '翻车', '下架'),
        'drop': ('participation', 'rewards'),
        'reason': '争议类线索不适用活动参与与奖励问题',
    },
)


def trim_questions(lead: ResearchLead,
                   questions: Sequence[ResearchQuestion]) -> tuple[tuple[ResearchQuestion, ...],
                                                                   tuple[dict, ...]]:
    """按线索内容把不适用的问题标为 ``applicable=False``（不删除）。

    只有**规划器**能声明「不适用于本线索」；研究循环永远不会把「没找到证据」
    升级成「不适用」——那会掩盖覆盖不足。活动语境存在时一律不裁剪。
    """
    text = f'{lead.title} {lead.description}'
    if any(marker in text for marker in _ACTIVITY_MARKERS):
        return tuple(questions), ()
    trimmed: list[dict] = []
    result: list[ResearchQuestion] = []
    for question in questions:
        reason = ''
        for rule in _TRIM_RULES:
            if question.question_id not in rule['drop']:
                continue
            if any(marker in text for marker in rule['markers']):
                reason = str(rule['reason'])
                break
        if reason:
            result.append(replace(question, applicable=False,
                                  note=f'不适用于本线索（{reason}）'))
            trimmed.append({'question_id': question.question_id, 'reason': reason})
        else:
            result.append(question)
    return tuple(result), tuple(trimmed)


def normalize_event_type(value: str | None) -> str:
    """把中文/别名映射为冻结事件类型；未知类型落到 ``'event'`` 通用模板。"""
    text = normalize_text(str(value or '')).lower()
    if not text:
        return 'event'
    if text in _EVENT_ALIASES:
        return _EVENT_ALIASES[text]
    for alias, target in _EVENT_ALIASES.items():
        if alias and alias in text:
            return target
    return 'event'


#: 召回扩展的启用策略（``expand_policy``）。
#: ``all`` 全部扩展；``tuned`` 只对分层实验中有正收益的事件类型扩展；
#: ``none`` 全部不扩展（等价 ``expand=False``）。
EXPAND_POLICIES = ('all', 'tuned', 'none')
_TUNED_EXPAND: dict[str, bool] = {
    'event': True, 'patch': True, 'collab': True,
    # 争议类关键词本身已集中，扩展收益 +0.013 未达阈值，暂不启用。
    'controversy': False,
    'industry': True,
}


#: 按事件类型放宽必答：这些问题在真实内容里**普遍不存在**，保留为可选问题
#: （仍会尝试召回、仍进 watch_next），但不计入「必答未覆盖」。
#: 依据：2026-12-02 模板归因中 156 个未覆盖全部是「正文无相关内容」。
_RELAX_REQUIRED: dict[str, tuple[str, ...]] = {
    'event': ('participation', 'rewards'),
    'patch': ('risk',),
    'collab': ('risk',),
}


def relax_required_questions(event_type: str, questions: Sequence[ResearchQuestion]
                             ) -> tuple[tuple[ResearchQuestion, ...], tuple[dict, ...]]:
    """把该类事件中普遍缺失的问题降为可选；不删除、不标 N/A。"""
    relax_ids = set(_RELAX_REQUIRED.get(normalize_event_type(event_type), ()))
    result: list[ResearchQuestion] = []
    relaxed: list[dict] = []
    for question in questions:
        if question.question_id in relax_ids and question.required:
            result.append(replace(
                question, required=False,
                note=(question.note + '；' if question.note else '')
                + '按模板归因放宽为可选：真实内容常无该信息'))
            relaxed.append({'question_id': question.question_id,
                            'reason': '模板归因显示该类事件常无此信息'})
        else:
            result.append(question)
    return tuple(result), tuple(relaxed)


def should_expand(event_type: str | None, policy: str = 'all') -> bool:
    """按策略决定该事件类型是否启用召回扩展。"""
    if policy not in EXPAND_POLICIES:
        raise ValueError(f'未知扩展策略: {policy}')
    if policy == 'none':
        return False
    if policy == 'all':
        return True
    return _TUNED_EXPAND.get(normalize_event_type(event_type), True)


def template_for(event_type: str | None) -> tuple[dict, ...]:
    return _EVENT_TEMPLATES.get(normalize_event_type(event_type), _DEFAULT_TEMPLATE)


#: 自动流水线用的事件类型推断关键词；只用于选模板，不改变事实判定。
_INFER_MARKERS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ('collab', ('联动', '联名', '合作', '×')),
    ('patch', ('版本', '更新', '补丁', '维护', '赛季', '上线')),
    ('controversy', ('争议', '质疑', '投诉', '道歉', '抄袭', '翻车', '下架', '抵制的')),
    ('industry', ('营收', '财报', '收购', '裁员', '融资', '上市')),
)


def infer_event_type(title: str, description: str = '') -> str:
    """从标题/摘要推断事件类型（确定性关键词），用于批量流水线选模板。

    推断只影响问题模板，不进入事实或交付判断；推断错了会体现在覆盖与
    ``unknowns`` 上，不会把错误内容写成事实。
    """
    text = f'{title} {description}'
    for event_type, markers in _INFER_MARKERS:
        if any(marker in text for marker in markers):
            return event_type
    return 'event'


def _source_from_url(url: str, index: int, *, role: str = 'unknown',
                     label: str = '', expected: Iterable[str] = ()) -> CandidateSource:
    host = (urlsplit(url).hostname or '').lower()
    if not host:
        raise PlannerError(f'来源 URL 缺少主机: {url!r}')
    return CandidateSource(source_id=f'src{index + 1}', url=url, role=role,
                           label=label or host, allowed_hosts=(host,),
                           expected=tuple(expected))


def sources_from_lead(lead: ResearchLead, *, roles: Sequence[str] | None = None) -> tuple[CandidateSource, ...]:
    """从线索自带的 URL 生成候选来源；没有 URL 时抛 :class:`PlannerError`。"""
    urls = [url for url in lead.source_urls if url]
    if not urls:
        raise PlannerError(
            f'线索 {lead.lead_id} 没有任何候选来源；来源发现（search）尚未实现，'
            '规划器不会编造 URL')
    sources = []
    for index, url in enumerate(urls):
        role = roles[index] if roles and index < len(roles) else 'unknown'
        sources.append(_source_from_url(url, index, role=role))
    return tuple(sources)


@dataclass
class TemplatePlanner:
    """确定性规划器：事件类型模板 → 研究问题；显式来源 → 候选来源。

    :param sources: 可选的固定来源；缺省时使用 ``lead.source_urls``。
    :param roles: 与来源顺序对应的角色提示（official / media / community …）。
    :param index: 可选的 :class:`research.knowledge.GameIndex`；线索没有 URL 时，
        从历史索引里复用同游戏事件的来源（离线发现，不是联网检索）。
    """

    name: str = 'template'
    sources: tuple[CandidateSource, ...] = ()
    roles: tuple[str, ...] = ()
    index: Any = None
    router: Any = None

    def plan(self, lead: ResearchLead, *,
             sources: Sequence[CandidateSource] | None = None,
             trim: bool = True, expand: bool = True,
             expand_policy: str = 'all',
             relax_required: bool = False) -> ResearchPlan:
        if not isinstance(lead, ResearchLead):
            raise TypeError('lead 必须是 ResearchLead')
        if expand_policy not in EXPAND_POLICIES:
            raise ValueError(f'未知扩展策略: {expand_policy}')
        candidates = tuple(sources) if sources else self.sources
        if not candidates and lead.source_urls:
            candidates = sources_from_lead(lead, roles=self.roles or None)
        if not candidates and (self.index is not None or self.router is not None):
            from .discovery import discover_any  # noqa: PLC0415 - 避免顶层耦合

            found = discover_any(lead, index=self.index, router=self.router)
            candidates = found.sources
            if not candidates:
                raise PlannerError(
                    '线索没有来源，历史索引与搜索也未发现可用候选：'
                    + '；'.join(found.notes))
        if not candidates:
            raise PlannerError('规划器没有任何候选来源')
        event_type = normalize_event_type(lead.event_type)
        use_expand = expand and should_expand(event_type, expand_policy)
        questions = tuple(
            ResearchQuestion(
                question_id=str(item['id']),
                text=str(item['text']),
                kind=str(item['kind']),
                priority=str(item['priority']),
                required=str(item['priority']) != 'p2',
                region_hints=tuple(item.get('regions') or ()),
                keywords=(expand_keywords(tuple(item.get('keywords') or ()))
                          if use_expand else tuple(item.get('keywords') or ())),
            )
            for item in template_for(event_type)
        )
        relaxed: tuple[dict, ...] = ()
        if relax_required:
            questions, relaxed = relax_required_questions(event_type, questions)
        trimmed: tuple[dict, ...] = ()
        if trim:
            questions, trimmed = trim_questions(lead, questions)
        created_at = now_iso()
        research_id = stable_id('research_', {
            'lead_id': lead.lead_id, 'title': lead.title,
            'event_type': event_type, 'created_at': created_at})
        return ResearchPlan(research_id=research_id, lead=lead, questions=questions,
                            sources=candidates, planner=self.name,
                            created_at=created_at, trimmed=trimmed + relaxed)


def plan_with_template(lead: ResearchLead, *,
                       sources: Sequence[CandidateSource] | None = None,
                       roles: Sequence[str] | None = None,
                       trim: bool = True,
                       expand: bool = True,
                       expand_policy: str = 'all',
                       relax_required: bool = False,
                       index: Any = None,
                       router: Any = None) -> ResearchPlan:
    """便捷入口：用默认模板规划一条线索。

    ``trim=False`` 关闭内容驱动裁剪；``expand=False`` 关闭召回扩展；
    ``expand_policy='tuned'`` 只对分层实验中有正收益的事件类型扩展；
    ``relax_required=True`` 按模板归因把常缺信息降为可选（不删问题、不标 N/A）；
    ``index`` / ``router`` 提供历史索引或工具路由时，无 URL 线索会自动发现来源。
    """
    return TemplatePlanner(roles=tuple(roles) if roles else (),
                           index=index, router=router).plan(
        lead, sources=sources, trim=trim, expand=expand,
        expand_policy=expand_policy, relax_required=relax_required)


def resolve_sources(lead: ResearchLead, *,
                    sources: Sequence[CandidateSource] | None = None,
                    index: Any = None, router: Any = None
                    ) -> tuple[CandidateSource, ...]:
    """解析可用来源：显式 > 线索 URL > 历史索引 > 搜索。"""
    if sources:
        return tuple(sources)
    if lead.source_urls:
        return sources_from_lead(lead)
    if index is not None or router is not None:
        from .discovery import discover_any  # noqa: PLC0415

        found = discover_any(lead, index=index, router=router)
        if found.sources:
            return found.sources
        raise PlannerError('线索没有来源，索引与搜索也未发现可用候选：'
                           + '；'.join(found.notes))
    raise PlannerError('线索没有来源；请提供 URL、历史索引或搜索通道')


def plan_research(lead: ResearchLead, *, client: Any = None,
                  sources: Sequence[CandidateSource] | None = None,
                  index: Any = None, router: Any = None,
                  trim: bool = True, expand: bool = True,
                  expand_policy: str = 'all',
                  relax_required: bool = False
                  ) -> tuple[ResearchPlan, dict[str, Any]]:
    """默认规划入口：**有可用模型客户端时用模型出题，失败自动回退模板**。

    返回 ``(plan, info)``：``info['planner']`` 为 ``model`` / ``template`` /
    ``template_fallback``，``info['model_error']`` 在回退时给出原因。
    模型规划只影响「问什么」，不改变证据核验与交付口径。
    """
    info: dict[str, Any] = {}
    if client is not None:
        available, reason = (True, 'ok')
        checker = getattr(client, 'available', None)
        if callable(checker):
            try:
                available, reason = checker()
            except Exception as exc:  # 客户端自检异常按不可用处理
                available, reason = False, f'{type(exc).__name__}: {exc}'
        if available:
            try:
                resolved = resolve_sources(lead, sources=sources,
                                           index=index, router=router)
                from .model_planner import ModelPlanner, ModelPlannerError  # noqa: PLC0415

                plan, call = ModelPlanner(client=client).plan(lead, sources=resolved)
                info.update({'planner': 'model', 'model': getattr(client, 'model', ''),
                             'call': call.as_dict()})
                return plan, info
            except Exception as exc:  # 模型失败统一回退，不阻断研究
                info['model_error'] = f'{type(exc).__name__}: {exc}'
        else:
            info['model_error'] = f'客户端不可用：{reason}'
    plan = plan_with_template(lead, sources=sources, index=index, router=router,
                              trim=trim, expand=expand,
                              expand_policy=expand_policy,
                              relax_required=relax_required)
    info['planner'] = 'template_fallback' if info.get('model_error') else 'template'
    return plan, info


def lead_from_text(text: str, *, urls: Sequence[str] = (), lead_id: str | None = None,
                   event_type: str = '') -> ResearchLead:
    """从一段自由文本线索构造 :class:`ResearchLead`（不调用模型）。

    只做最小结构化：标题取首行/首句；游戏名与事件类型留给调用方显式传入，
    不从文本猜测——猜测会污染后续问题模板。
    """
    body = str(text or '').strip()
    if not body:
        raise PlannerError('线索文本不能为空')
    first_line = body.splitlines()[0].strip()
    title = first_line[:120] or body[:120]
    return ResearchLead(lead_id=lead_id or stable_id('lead_', body),
                        title=title, description=body,
                        event_type=event_type, observed_at=now_iso(),
                        source_urls=tuple(urls))


__all__ = [
    'EXPAND_POLICIES', 'PlannerError', 'TemplatePlanner', 'infer_event_type',
    'lead_from_text', 'normalize_event_type', 'plan_research',
    'plan_with_template', 'relax_required_questions', 'resolve_sources',
    'should_expand', 'sources_from_lead', 'template_for', 'trim_questions',
]
