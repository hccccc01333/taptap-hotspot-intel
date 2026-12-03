"""研究产出 → 业务事件包 → 三类交付。

这一层是 V4.01/V4.02 与研究结果之间的「交付适配层」，不是新模型：

- 事件包格式严格对齐 ``context.engine.ingest_pack`` 的消费契约
  （``<event_id>/evidence.json`` + ``final.json`` + ``summary.json``）；
- ``final.parsed.facts`` 只写入**引文能在主来源正文中逐字找到**的事实，
  避免把跨来源引文混进同一 ``page_version``，破坏 stale 判定；
- 未回答问题进入 ``unknowns``，不补写、不猜测；
- 交付包复用 ``context.delivery.build_delivery`` 的确定性字段与校验，
  不调用模型、不发布、不改生产默认。

术语提醒：``facts[].verified`` 在这里表示「通过确定性引文核验」，不是
语义事实核验，也不是运营可用性结论。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from acquisition.model import DATE_RE, Evidence, now_iso
from context.delivery import build_delivery, build_growth_creative
from context.engine import browser_page_version, normalize as delivery_normalize
from context.file_io import atomic_write_json, atomic_write_text

from .knowledge import extract_games, same_series
from .model import ResearchOutcome

PACK_SCHEMA = 'research-event-pack-v0.1'
#: ``ingest_pack`` 跳过正文不足 200 字的事件；低于它时事件包仍写出，但标记不可入库。
MIN_INGEST_BODY_CHARS = 200


class PackError(ValueError):
    """研究产出无法组装成满足交付契约的事件包。"""


@dataclass(frozen=True)
class PackResult:
    """一次打包的可复查结果；``delivered`` 只表示结构完整，不代表已发布。"""

    event_id: str
    pack_dir: Path
    facts_total: int
    facts_delivered: int
    facts_dropped: int
    body_chars: int
    ingestible: bool
    notes: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {'event_id': self.event_id, 'pack_dir': str(self.pack_dir),
                'facts_total': self.facts_total, 'facts_delivered': self.facts_delivered,
                'facts_dropped': self.facts_dropped, 'body_chars': self.body_chars,
                'ingestible': self.ingestible, 'notes': list(self.notes)}


def _clean(value: Any, limit: int = 0) -> str:
    text = str(value or '').strip()
    return text[:limit] if limit and len(text) > limit else text


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def select_primary_evidence(outcome: ResearchOutcome,
                            lookup: Callable[[str], Evidence | None]) -> Evidence | None:
    """选择主来源：优先整页 DOM 正文，其次 DOM 区域，再按正文长度。

    主来源确定事件的 ``page_version`` 与 ``body``；只有引文能在它里面逐字
    找到的事实才会进入交付，避免跨版本混引。
    """
    candidates: list[Evidence] = []
    seen: set[str] = set()
    for capture_id in outcome.evidence_ids:
        if capture_id in seen:
            continue
        seen.add(capture_id)
        evidence = lookup(capture_id)
        if evidence is not None and evidence.text.strip():
            candidates.append(evidence)
    if not candidates:
        # 兼容没有 evidence_ids 的旧状态：退回事实绑定证据。
        for fact in outcome.facts:
            if fact.capture_id in seen:
                continue
            seen.add(fact.capture_id)
            evidence = lookup(fact.capture_id)
            if evidence is not None and evidence.text.strip():
                candidates.append(evidence)
    if not candidates:
        return None

    def score(item: Evidence) -> tuple[int, int]:
        # Evidence.region 是区域 id 而不是角色；整页虚拟区域用固定 id 识别。
        whole_page = 1 if item.region == 'dom:body' else 0
        return (whole_page, len(item.text))

    return max(candidates, key=score)


def _question_text(outcome: ResearchOutcome, question_id: str) -> str:
    try:
        return outcome.plan.question(question_id).text
    except KeyError:
        return question_id


#: 问题 → 情报分区；未列出的问题落到 ``other``。分区只影响组织方式，不改事实。
_SECTION_BY_QUESTION: dict[str, str] = {
    'window': 'timeline', 'release_time': 'timeline', 'when': 'timeline',
    'timeline': 'timeline', 'start': 'timeline', 'end': 'timeline',
    'confirmed': 'confirmation', 'response': 'confirmation', 'release': 'confirmation',
    'participation': 'participation', 'activities': 'participation',
    'rewards': 'rewards',
    'risk': 'risk', 'controversy': 'risk', 'impact': 'risk',
    'player_voice': 'player_voice', 'player_reaction': 'player_voice',
    'partner': 'entities', 'who': 'entities', 'what': 'entities',
    'changes': 'changes', 'features': 'changes',
}

#: 分区展示顺序（固定，保证同一输入得到同一结构）。
_SECTION_ORDER = ('timeline', 'confirmation', 'participation', 'rewards',
                  'changes', 'entities', 'player_voice', 'risk', 'other')


def _build_sections(facts_by_question: Mapping[str, Sequence[Mapping[str, str]]]
                    ) -> dict[str, list[dict[str, str]]]:
    sections: dict[str, list[dict[str, str]]] = {}
    for question_id in sorted(facts_by_question):
        section = _SECTION_BY_QUESTION.get(question_id, 'other')
        for item in facts_by_question[question_id]:
            bucket = sections.setdefault(section, [])
            if any(existing['quote'] == item['quote'] for existing in bucket):
                continue
            bucket.append({'text': item['text'], 'quote': item['quote'],
                           'question_id': question_id})
    ordered = {name: sections[name] for name in _SECTION_ORDER if name in sections}
    return ordered


def _bigrams(text: str) -> set[str]:
    # 只保留中文与字母：数字/标点的 2-gram（如「2026」）会把无关新闻算成相关。
    normalized = re.sub(r'[^\u4e00-\u9fffa-zA-Z]', '', str(text or ''))
    return {normalized[i:i + 2] for i in range(max(0, len(normalized) - 1))}


def _relatedness(text: str, headline: str) -> int:
    """标题与事实的 2-gram 重叠数；只用于挑选「更像本事件」的事实。"""
    return len(_bigrams(text) & _bigrams(headline))


def _pick_related_fact(facts: Sequence[Mapping[str, str]], headline: str) -> str:
    """选与标题最相关的一条事实作一句话结论，避免页面多新闻时张冠李戴。"""
    if not facts:
        return ''
    best = max(facts, key=lambda item: (_relatedness(item['text'], headline),
                                        -len(item['text'])))
    return best['text']


def _rank_facts(facts: Sequence[Mapping[str, str]],
                headline: str) -> list[Mapping[str, str]]:
    """按与标题的相关度排序事实；相关度相同保持原顺序。

    页面侧栏常混入其它游戏的新闻，排序不能把它们删掉（那是区域识别的职责），
    但能让摘要与首屏优先展示与事件相关的内容。
    """
    return sorted(facts, key=lambda item: (-_relatedness(item['text'], headline),))


def sidebar_candidates(facts: Sequence[Mapping[str, str]],
                       headline: str) -> list[dict[str, Any]]:
    """标记疑似页面侧栏的事实（不删除）。

    判定：事实提到《某游戏》，而该游戏**不在事件标题**里，且标题本身不是多游戏名单。
    大小写差异与同系列续作不标记（如「现代战争3」对「现代战争4」）；
    游戏别名（如「碧蓝档案」/「蔚蓝档案」）无法自动消歧，仍可能误标。
    这是启发式，宁可标错也不自动删：最终判断留给人工。
    """
    title_games = [item for item in extract_games(headline)]
    if not title_games:
        # 标题里没有书名号游戏名（例如「蔚蓝档案新学生爆料」），无法判断侧栏，不标记。
        return []
    if len(title_games) >= 2:
        # 标题本身就是多游戏名单（如 TGA 提名），不按单游戏口径标记。
        return []
    marked: list[dict[str, Any]] = []
    for item in facts:
        fact_games = extract_games(item['text'])
        if not fact_games:
            continue
        if any(same_series(game, title) for game in fact_games
               for title in title_games):
            continue
        marked.append({'text': item['text'], 'quote': item['quote'],
                       'mentioned_games': sorted(fact_games),
                       'reason': '提到的游戏不在事件标题中，疑似页面侧栏或推荐内容'})
    return marked


def _build_intelligence(outcome: ResearchOutcome,
                        facts: Sequence[Mapping[str, str]],
                        facts_by_question: Mapping[str, Sequence[Mapping[str, str]]]
                        ) -> dict[str, Any]:
    unknown_texts = [_question_text(outcome, qid) for qid in outcome.unknowns]
    headline = _clean(outcome.plan.lead.title, 60) or '事件速览'
    ranked = _rank_facts(facts, headline)
    fact_texts = [item['text'] for item in ranked]
    one_line = _pick_related_fact(facts, headline) or '尚未取得可引用事实'
    summary = '；'.join(fact_texts[:5]) + '。' if fact_texts else '尚无通过核验的事实，保持未知。'
    sections = _build_sections(facts_by_question)
    return {
        'headline': headline,
        'one_line': _clean(one_line, 160),
        'summary': f'{summary}（确定性抽取：仅复述页面原文，未做语义改写）',
        'why_taptap': ('判断：当前只有公开页面证据，未验证玩家需求或增长效果；'
                       '是否适合 TapTap 承接需运营判断。'),
        'watch_next': unknown_texts or ['无未回答问题；仍需独立事实核验与人工审核'],
        'facts': list(ranked),
        'sections': sections,
        'sidebar_candidates': sidebar_candidates(facts, headline),
        'unknowns': unknown_texts,
    }


#: 互动问题模板：按事件类型给一个可直接替换的提问，不是最终文案。
_INTERACTION_QUESTIONS: dict[str, str] = {
    'collab': '这次联动里，你最期待哪个内容？',
    'patch': '这次更新，你最想先体验哪一点？',
    'event': '这件事里，你最关注哪一点？',
    'controversy': '你如何看待这次争议？',
    'industry': '这件事会影响你对这款游戏的判断吗？',
}
#: 发布前检查项：确定性提示，不替代人工审核。
_PRE_PUBLISH_CHECKS = (
    '确认引用事实与主来源正文逐字一致（见 facts.quote）',
    '确认未补写未公布信息、奖励、入口或官方背书',
    '确认未使用未授权素材或他人原文',
    '人工审核通过后再发布；自动检查不等于审核通过',
)


def _interaction_question(event_type: str) -> str:
    from .planner import normalize_event_type  # noqa: PLC0415 - 避免顶层循环依赖

    return _INTERACTION_QUESTIONS.get(normalize_event_type(event_type),
                                      _INTERACTION_QUESTIONS['event'])


def _build_material(outcome: ResearchOutcome,
                    intelligence: Mapping[str, Any]) -> dict[str, Any]:
    facts = intelligence.get('facts') or []
    headline = _clean(intelligence.get('headline'), 60)
    draft_lines = []
    for item in facts[:3]:
        draft_lines.append(f"· {item['text']}")
    draft = ('\n'.join(draft_lines) if draft_lines else '（暂无通过核验的事实，素材保持空白）')
    first = _pick_related_fact(facts, headline)
    title_candidates = [
        f'{headline}｜事实速览',
        f"{headline}：{(first or '已公布信息')[:24]}",
        f"{headline}，你怎么看？",
    ]
    # 去重并保序，避免三条候选完全一样。
    seen: list[str] = []
    for item in title_candidates:
        item = _clean(item, 60)
        if item and item not in seen:
            seen.append(item)
    event_type = outcome.plan.lead.event_type or 'event'
    hook = _clean(first or headline, 80)
    return {
        'title': seen[0] if seen else f'{headline}｜事实速览',
        'title_candidates': seen,
        'channel': '社区动态',
        'usage_scenarios': ['社区动态', '版本速览'],
        'hook': hook,
        'body_outline': [{'label': '事件', 'text': headline},
                         {'label': '关键事实', 'text': draft}],
        'interaction_question': _interaction_question(event_type),
        'placeholders': ['{游戏名}', '{活动名}', '{日期}'],
        'pre_publish_checks': list(_PRE_PUBLISH_CHECKS),
        'draft': draft,
        'usage_boundary': ('只使用与本事件主来源正文逐字对应的事实；'
                           '不补写未确认信息、奖励、入口或官方背书。'),
    }


def _build_growth_hypothesis(outcome: ResearchOutcome,
                             intelligence: Mapping[str, Any],
                             material: Mapping[str, Any]) -> dict[str, Any]:
    """结构化增长假设：只给可验证的假设骨架，不宣称效果。

    指标是常见社区运营代理指标，**未在真实业务中验证**；风险是硬门禁，
    不参与评分交易。
    """
    headline = _clean(intelligence.get('headline'), 60)
    one_line = _clean(intelligence.get('one_line'), 120)
    unknowns = intelligence.get('unknowns') or []
    preconditions = [str(item) for item in unknowns[:3]]
    preconditions.append('运营确认素材只使用已核验引文对应的事实')
    preconditions.append('运营确认不附带奖励、入口或官方背书承诺')
    return {
        'schema': 'research-growth-hypothesis-v0.1',
        'title': f'{headline}｜增长假设草案',
        'statement': (f'如果围绕「{headline}」发布一条{one_line}的社区话题，'
                      '并用一个低门槛问题引导讨论，那么可能提升社区内容参与率。'),
        'target_audience': '关注该游戏的 TapTap 活跃玩家（按公开讨论推断，未验证）',
        'primary_metric': '社区内容参与率',
        'secondary_metrics': ['内容点击率', '后续访问率'],
        'guardrail_metrics': ['举报率', '负反馈率'],
        'preconditions': preconditions,
        'status': 'hypothesis_only_not_validated',
        'note': '假设未执行、未取得业务数据；指标为代理设计，不是增长承诺',
    }


def _date_atoms(text: str) -> tuple[str, ...]:
    """提取文本里的日期原子；只用于冲突候选提示，不判定谁对。"""
    return tuple(sorted({match.group(0) for match in DATE_RE.finditer(str(text or ''))}))


def _split_outcome_facts(outcome: ResearchOutcome, primary_version: str,
                         body_normalized: str) -> tuple[list[Any], list[Any]]:
    """把产出事实分为「主来源事实」与「其他来源事实」。

    主来源事实：已核验、绑定主来源 ``page_version``、引文能在主正文逐字命中。
    其他来源事实保留原文与版本身份，单独作为跨来源补充，不混入同一事件版本。
    """
    primary: list[Any] = []
    cross: list[Any] = []
    seen: set[str] = set()
    for fact in outcome.facts:
        if not fact.verified:
            continue
        same_version = fact.page_version == primary_version
        in_body = delivery_normalize(fact.quote) in body_normalized
        if same_version and in_body:
            if fact.quote in seen:
                continue
            seen.add(fact.quote)
            primary.append(fact)
        else:
            cross.append(fact)
    return primary, cross


def _conflict_candidates(facts: Sequence[Any]) -> list[dict[str, Any]]:
    """同一问题的不同来源日期不一致时给出冲突候选。

    只比较日期原子；不比较措辞、不裁决正确性、不自动合并。同来源内的
    ``page_version`` 不同的历史快照也会被记为候选。
    """
    grouped: dict[str, list[Any]] = {}
    for fact in facts:
        grouped.setdefault(fact.question_id, []).append(fact)
    conflicts: list[dict[str, Any]] = []
    for question_id, items in grouped.items():
        by_version: dict[str, list[Any]] = {}
        for fact in items:
            by_version.setdefault(fact.page_version, []).append(fact)
        if len(by_version) < 2:
            continue
        atoms = {version: {atom for fact in version_facts
                           for atom in _date_atoms(fact.quote)}
                 for version, version_facts in by_version.items()}
        nonempty = {version: values for version, values in atoms.items() if values}
        if len(nonempty) < 2:
            continue
        value_sets = [set(values) for values in nonempty.values()]
        # 只有各来源日期集合两两不相交才算「冲突」；一个来源给出更完整的区间
        # （例如含结束日期）属于信息量差异，不报冲突。
        if len(set().union(*value_sets)) < 2:
            continue
        if set.intersection(*value_sets):
            continue
        conflicts.append({
            'question_id': question_id,
            'values': [{'page_version': version, 'source_url': by_version[version][0].source_url,
                        'dates': sorted(values), 'quote': by_version[version][0].quote}
                       for version, values in nonempty.items()],
            'note': '不同来源的日期原子不一致；只给候选，不裁决、不自动合并',
        })
    return conflicts


def build_event_pack(outcome: ResearchOutcome, *, event_id: str,
                     body: str, page_version: str,
                     captures: Sequence[Mapping[str, Any]],
                     title: str = '', url: str = '', published_at: str = '',
                     fetched_at: str = '', source: str = 'V4 research 公开页面取证',
                     objective: str = '') -> dict[str, Any]:
    """组装事件包字典（不落盘）。facts 只保留引文在主来源正文中的项。"""
    if not isinstance(outcome, ResearchOutcome):
        raise TypeError('outcome 必须是 ResearchOutcome')
    if not body or not body.strip():
        raise PackError('事件包正文不能为空：主来源证据缺失')
    if not page_version.startswith('sha256:'):
        raise PackError(f'page_version 必须是 sha256: 前缀，得到 {page_version!r}')

    body_normalized = delivery_normalize(body)
    primary_facts, cross_facts = _split_outcome_facts(outcome, page_version, body_normalized)
    delivered: list[dict[str, str]] = [{'text': fact.text, 'quote': fact.quote}
                                       for fact in primary_facts]
    dropped = len(outcome.facts) - len(delivered)
    cross_refs = [{'text': fact.text, 'quote': fact.quote,
                   'question_id': fact.question_id,
                   'page_version': fact.page_version,
                   'source_url': fact.source_url,
                   'extraction': fact.extraction,
                   'verified': fact.verified,
                   'reason': ('other_version' if fact.page_version != page_version
                              else 'not_in_primary_body'),
                   'note': '跨来源补充事实：绑定来源自身的 page_version，'
                           '不并入主来源正文与事件版本'}
                  for fact in cross_facts]
    conflicts = _conflict_candidates([fact for fact in outcome.facts if fact.verified])
    facts_by_question: dict[str, list[dict[str, str]]] = {}
    for fact in primary_facts:
        facts_by_question.setdefault(fact.question_id, []).append(
            {'text': fact.text, 'quote': fact.quote})

    intelligence = _build_intelligence(outcome, delivered, facts_by_question)
    material = _build_material(outcome, intelligence)
    hypothesis = _build_growth_hypothesis(outcome, intelligence, material)

    creative = build_growth_creative(intelligence, material, delivered)
    creative.setdefault('status', 'draft_needs_operational_confirmation')
    creative['used_pattern_ids'] = creative.get('used_pattern_ids') or []
    creative['quality'] = creative.get('quality') or {
        'checks': {'deterministic_draft': True}, 'passed': True,
        'note': '确定性草案；未经模型生成，也未做运营确认'}

    acquisition = {'schema': PACK_SCHEMA, 'page_version': page_version,
                   'body_sha256': _sha256(body),
                   'strategy': 'research-loop-v0.1',
                   'captures': [dict(item) for item in captures]}
    # 复用 ingest_pack 的同一校验函数：早失败好过写出一条不可入库的事件。
    browser_page_version(acquisition, body)

    final = {
        'schema': PACK_SCHEMA,
        'generator': 'deterministic-research',
        'model': 'deterministic-research-v0.1',
        'usage': {'completion_tokens': 0},
        'parsed': {
            'headline': intelligence['headline'],
            'one_line': intelligence['one_line'],
            'facts': delivered,
            'cross_source_facts': cross_refs,
            'conflicts': conflicts,
            'unknowns': intelligence['unknowns'],
            'intelligence': {key: intelligence[key] for key in
                             ('summary', 'why_taptap', 'watch_next', 'sections',
                              'sidebar_candidates')},
            'material': material,
            'growth_hypothesis': hypothesis,
            'quote_checks': {
                # 交付事实的引文支持率：只统计实际写进 facts 的条目。
                'facts_total': len(delivered),
                'facts_supported': len(delivered),
                'facts_dropped_from_outcome': dropped,
                'note': '逐字引文检查，不是语义事实核验',
            },
        },
        'quote_checks': {'facts_total': len(delivered),
                         'facts_supported': len(delivered)},
    }
    return {
        'schema': PACK_SCHEMA,
        'event_id': event_id,
        'evidence': {
            'event': {'event_id': event_id, 'url': url, 'title': title or outcome.plan.lead.title,
                      'source': source, 'published_at': published_at,
                      'objective': objective or outcome.plan.lead.description or outcome.plan.lead.title},
            'article': {'title': title or outcome.plan.lead.title, 'body': body,
                        'url': url, 'fetched_at': fetched_at or now_iso()},
            'acquisition': acquisition,
        },
        'final': final,
        'research': outcome.as_dict(),
    }


def write_event_pack(pack: Mapping[str, Any], out_dir: str | Path) -> Path:
    """写出 ``summary.json`` + ``<event_id>/evidence.json`` + ``final.json``。

    已存在的事件包按 ``event_id`` 覆盖（同一研究重跑应得到同一结果）；
    不写交付包、不碰交付索引，交付由 :func:`write_delivery` 单独执行。
    """
    out_dir = Path(out_dir)
    event_id = str(pack.get('event_id') or '')
    if not event_id:
        raise PackError('事件包缺少 event_id')
    folder = out_dir / event_id
    folder.mkdir(parents=True, exist_ok=True)
    atomic_write_json(folder / 'evidence.json', pack['evidence'])
    atomic_write_json(folder / 'final.json', pack['final'])
    summary_path = out_dir / 'summary.json'
    existing: list[dict[str, Any]] = []
    if summary_path.is_file():
        try:
            payload = json.loads(summary_path.read_text(encoding='utf-8'))
            if isinstance(payload, dict) and isinstance(payload.get('events'), list):
                existing = [item for item in payload['events']
                            if isinstance(item, dict) and item.get('event_id') != event_id]
        except (OSError, ValueError):
            existing = []
    entry = {'event_id': event_id,
             'title': str(pack['evidence']['event'].get('title') or ''),
             'delivered': True}
    atomic_write_json(summary_path, {'events': existing + [entry]})
    markdown = _render_markdown(pack)
    atomic_write_text(folder / 'intel-material.md', markdown)
    return folder


def _render_markdown(pack: Mapping[str, Any]) -> str:
    parsed = pack['final']['parsed']
    facts = parsed.get('facts') or []
    unknowns = parsed.get('unknowns') or []
    lines = [f"# {parsed.get('headline')}", '',
             f"- 一句话：{parsed.get('one_line')}", '',
             '## 事实（逐字引文）', '']
    for index, item in enumerate(facts, 1):
        lines.append(f"{index}. {item['text']}")
        lines.append(f"   > {item['quote']}")
    lines += ['', '## 未知', '']
    lines += [f'- {item}' for item in unknowns] or ['- 无']
    lines += ['', '## 素材草案', '', str(parsed['material'].get('draft') or ''), '',
              f"使用边界：{parsed['material'].get('usage_boundary')}", '',
              '> 本文件由确定性抽取生成；引文核验不等于事实核验，未发布。']
    return '\n'.join(lines) + '\n'


def write_delivery(pack: Mapping[str, Any], pack_dir: str | Path,
                   delivery_dir: str | Path, *,
                   reference_library: dict[str, Any] | None = None) -> dict[str, Any]:
    """生成三类交付并落盘（单事件）。

    ``build_delivery`` 内部会调用 ``review_package``：自动检查通过记
    ``needs_review``，失败记 ``draft``。这里不覆盖该状态——自动检查通过
    不等于运营审核通过，失败也不伪装成通过。
    """
    pack_dir = Path(pack_dir)
    delivery = build_delivery(pack['evidence']['event'],
                              {'article': pack['evidence']['article'],
                               'acquisition': pack['evidence'].get('acquisition')},
                              pack['final'], reference_library=reference_library)
    folder = Path(delivery_dir) / pack['event_id']
    folder.mkdir(parents=True, exist_ok=True)
    atomic_write_json(folder / 'delivery.json', delivery)
    return delivery


__all__ = ['MIN_INGEST_BODY_CHARS', 'PACK_SCHEMA', 'PackError', 'PackResult',
           'build_event_pack', 'select_primary_evidence', 'write_delivery',
           'write_event_pack']
