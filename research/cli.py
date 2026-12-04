"""端到端研究入口：线索 → 规划 → 取证 → 核验 → 事件包 → 三类交付。

用法示例::

    # 回放模式（确定性、离线、可复现）：用冻结页面样本回答研究问题
    python -X utf8 -m research.cli \
        --title "合成活动上线公告" --event-type event \
        --urls https://www.taptap.cn/example/activity-lazy-002 \
        --fixtures acquisition/fixtures/pages \
        --event-id demo_activity --out data/v4/research/demo_activity

    # 真实模式（需要可直连公网的网络环境；默认不开启）
    python -X utf8 -m research.cli --lead-file lead.json --live \
        --event-id real_event --out data/v4/research/real_event

    # 真实工具 provider 模式（DeepSeek Search/Fetch/OCR；线索没有 URL 时用搜索发现来源）
    python -X utf8 -m research.cli --title "《明日方舟》制作组通讯#70期" \
        --urls https://ak.hypergryph.com/news/0799 --provider deepseek \
        --event-id evt_demo --out data/v4/research/evt_demo

规划器（``--planner``）：

- ``auto``（默认）：有可用模型客户端时走旧 ``plan_research``，失败回退模板（行为不变）；
- ``model``：V4.20 适配器 ``plan_with_model`` + ``DeepSeekModelCaller``；无 key / 调用失败 /
  输出不合法都降级模板并记录，**不中断研究**；
- ``model-legacy``：显式保留旧 ``ModelPlanner`` 路径（客户端不可用时退出码 3）；
- ``template``：确定性模板，零模型调用。

本命令不发布、不改生产默认；取证来源可以是回放样本、真实浏览器或真实工具 provider；
所有失败与未解决问题原样保留。
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from acquisition.driver import FixtureDriver  # noqa: E402
from acquisition.model import Budget, now_iso  # noqa: E402
from acquisition.policy import AdaptiveObservationPolicy  # noqa: E402
from acquisition.store import AcquisitionStore  # noqa: E402
from context.file_io import atomic_write_json  # noqa: E402

from .loop import ResearchRunner  # noqa: E402
from .model import (  # noqa: E402
    CandidateSource,
    ResearchLead,
    normalize_text,
    stable_id,
)
from .model_planner import (  # noqa: E402
    MODEL_ADAPTER_SCHEMA,
    DeepSeekModelCaller,
    plan_with_model,
)
from .pack import (  # noqa: E402
    MIN_INGEST_BODY_CHARS,
    PackError,
    build_event_pack,
    select_primary_evidence,
    write_delivery,
    write_event_pack,
)
from .planner import (  # noqa: E402
    PlannerError,
    lead_from_text,
    plan_research,
    plan_with_template,
    resolve_sources,
)
from .provider_source import provider_driver_factory  # noqa: E402


class PlannerUnavailable(RuntimeError):
    """模型规划器不可用；显式 legacy 路径沿用旧的退出码 3，不静默换模板。"""


def _event_id_from(title: str, explicit: str | None) -> str:
    if explicit:
        return explicit
    slug = stable_id('evt_', normalize_text(title))[4:20]
    return slug or 'event'


def _load_lead(args: argparse.Namespace) -> ResearchLead:
    if args.lead_file:
        payload = json.loads(Path(args.lead_file).read_text(encoding='utf-8'))
        if not isinstance(payload, dict):
            raise SystemExit('--lead-file 必须是 JSON 对象')
        return ResearchLead(
            lead_id=str(payload.get('lead_id') or stable_id('lead_', payload)),
            title=str(payload['title']),
            description=str(payload.get('description') or ''),
            game=str(payload.get('game') or ''),
            event_type=str(payload.get('event_type') or args.event_type or ''),
            observed_at=str(payload.get('observed_at') or ''),
            source_urls=tuple(payload.get('source_urls') or ()),
        )
    if not args.title:
        raise SystemExit('必须提供 --title 或 --lead-file')
    urls = tuple(item.strip() for item in (args.urls or '').split(',') if item.strip())
    return lead_from_text(args.title, urls=urls,
                          event_type=args.event_type or '')


def _fixture_factory(fixtures_dir: Path):
    """按 URL 精确匹配冻结样本；匹配不到直接报错，不伪造页面。"""
    pages: dict[str, dict[str, Any]] = {}
    for path in sorted(fixtures_dir.glob('*.json')):
        payload = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(payload, dict) and payload.get('url'):
            pages[str(payload['url'])] = payload

    def factory(source: CandidateSource) -> FixtureDriver:
        page = pages.get(source.url)
        if page is None:
            raise FileNotFoundError(
                f'fixture 模式缺少 {source.url} 的冻结样本：不会用其它页面冒充')
        return FixtureDriver(page)

    return factory


def _live_factory(timeout: float):
    from acquisition.live_driver import PlaywrightDriver

    def factory(source: CandidateSource) -> PlaywrightDriver:
        return PlaywrightDriver(url=source.url, allow_network=True,
                                egress_allowlist=source.allowed_hosts or (source.host,),
                                timeout=timeout)

    return factory


def _provider_router(args: argparse.Namespace):
    """构造只挂 DeepSeek 官方工具的 ToolRouter；凭证不可用直接退出。"""
    from acquisition.providers import ProviderRegistry, ToolRouter  # noqa: PLC0415
    from acquisition.providers.deepseek import DeepSeekProvider  # noqa: PLC0415

    provider = DeepSeekProvider(timeout=args.provider_timeout,
                                fetch_timeout=args.fetch_timeout)
    available, reason = provider.available()
    if not available:
        raise SystemExit(f'provider 不可用：{reason}')
    registry = ProviderRegistry()
    registry.register(provider)
    return ToolRouter(registry, limits={'search': 2,
                                        'fetch': max(2, args.budget_units),
                                        'ocr': 4})


def _openai_client() -> Any:
    """旧路径的 OpenAI 兼容客户端（延迟导入，避免无凭证环境付导入成本）。"""
    from research.model_client import OpenAICompatibleClient  # noqa: PLC0415

    return OpenAICompatibleClient()


def _client_available(client: Any) -> tuple[bool, str]:
    """客户端自检；没有 ``available`` 视为可用，自检异常按不可用处理。"""
    checker = getattr(client, 'available', None)
    if not callable(checker):
        return True, 'ok'
    try:
        result = checker()
    except Exception as exc:  # noqa: BLE001 - 自检失败按不可用降级，不拖垮规划
        return False, f'{type(exc).__name__}: {exc}'
    if isinstance(result, tuple) and result:
        return bool(result[0]), str(result[1] if len(result) > 1 else '')
    return bool(result), 'ok'


def _plan(args: argparse.Namespace, lead: ResearchLead, *, index: Any, router: Any,
          planner_caller: Any = None,
          legacy_client: Any = None) -> tuple[Any, dict[str, Any]]:
    """按 ``--planner`` 选择规划路径，返回 ``(plan, planner_info)``。

    ``planner_caller`` / ``legacy_client`` 只用于测试注入，生产为 ``None``。
    模型失败一律降级模板并写进 ``planner_info``，不向上抛研究级异常；只有
    「没有候选来源」这类规划前提不满足才抛 :class:`PlannerError`。
    """
    if args.planner == 'template':
        return plan_with_template(lead, index=index, router=router), {'planner': 'template'}
    if args.planner == 'model-legacy':
        client = legacy_client if legacy_client is not None else _openai_client()
        available, reason = _client_available(client)
        if not available:
            raise PlannerUnavailable(f'模型规划不可用: {reason}')
        return plan_research(lead, client=client, index=index, router=router)
    if args.planner == 'model':
        caller = planner_caller if planner_caller is not None else DeepSeekModelCaller()
        sources = resolve_sources(lead, index=index, router=router)
        result = plan_with_model(lead, caller=caller, sources=sources,
                                 budget_units=args.budget_units)
        info: dict[str, Any] = {'planner': 'model',
                                'adapter': MODEL_ADAPTER_SCHEMA,
                                'degraded': result.degraded,
                                'call': result.call.as_dict()}
        if result.degraded:
            info['planner'] = 'template_fallback'
            info['model_error'] = result.error
        if result.dropped:
            info['dropped'] = [dict(item) for item in result.dropped]
        return result.plan, info
    # auto：行为与旧版一致——客户端可用才交给 plan_research，否则纯模板。
    client = legacy_client if legacy_client is not None else _openai_client()
    available, _reason = _client_available(client)
    return plan_research(lead, client=(client if available else None),
                         index=index, router=router)


def _write_provider_log(router, out_root: Path,
                        fallbacks: Sequence[dict[str, Any]] = ()) -> Path:
    """把本次 provider 调用（含搜索候选、抓取尝试、降级审计与成本）写进研究目录。"""
    path = out_root / 'provider-calls.json'
    payload: dict[str, Any] = {
        'schema': 'research-provider-calls-v0.1', 'at': now_iso(),
        'provider': 'deepseek', 'limits': dict(router.limits),
        'calls': [call.as_dict() for call in router.history]}
    if fallbacks:
        payload['fallbacks'] = [dict(item) for item in fallbacks]
    atomic_write_json(path, payload)
    return path


def _build_delivery_pack(pack_root: Path, delivery_dir: Path) -> dict[str, Any]:
    """复用现有 ``scripts/v4_delivery_pack.build_pack`` 生成完整交付目录与索引。"""
    scripts_dir = str(ROOT / 'scripts')
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import v4_delivery_pack  # noqa: PLC0415 - 复用脚本入口，避免复制交付逻辑

    return v4_delivery_pack.build_pack(pack_root, delivery_dir)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='V4 自主研究端到端入口（不发布）')
    parser.add_argument('--lead-file', help='线索 JSON：{title, description, game, event_type, source_urls}')
    parser.add_argument('--title', help='内联线索标题（与 --urls 配合）')
    parser.add_argument('--urls', help='逗号分隔的候选来源 URL（HTTPS）')
    parser.add_argument('--replay', help='回放真实取证产物 evidence.json（离线单事件，不访问网络）')
    parser.add_argument('--knowledge-index', default='',
                        help='可选：游戏索引 JSON，用于无 URL 线索的离线来源发现')
    parser.add_argument('--event-type', default='', help='事件类型：collab/patch/event/controversy/industry')
    parser.add_argument('--event-id', default='', help='事件 id（默认由标题派生）')
    parser.add_argument('--fixtures', default='acquisition/fixtures/pages',
                        help='回放模式的冻结样本目录')
    parser.add_argument('--live', action='store_true', help='真实浏览器模式（需可直连公网）')
    parser.add_argument('--provider', choices=('deepseek',),
                        help='真实工具 provider 模式（DeepSeek Search/Fetch/OCR）；'
                             '无 URL 线索会用 search 发现来源')
    parser.add_argument('--out', default='data/v4/research', help='研究输出根目录')
    parser.add_argument('--delivery-dir', default='data/v4/deliveries', help='交付包输出目录')
    parser.add_argument('--budget-units', type=int, default=24, help='跨来源总预算单位')
    parser.add_argument('--max-steps', type=int, default=30, help='单来源最大步数')
    parser.add_argument('--provider-timeout', type=float, default=30.0,
                        help='provider 搜索/超时（秒）')
    parser.add_argument('--fetch-timeout', type=float, default=90.0,
                        help='provider 抓取超时（秒）')
    parser.add_argument('--resume', action='store_true', help='从既有研究状态恢复')
    parser.add_argument('--plan-only', action='store_true', help='只输出计划，不执行取证')
    parser.add_argument('--planner',
                        choices=('auto', 'model', 'model-legacy', 'template'),
                        default='auto',
                        help='auto=有模型就用模型出题（失败回退模板）；'
                             'model=DeepSeek 适配器出题（无 key/失败降级模板并记录）；'
                             'model-legacy=旧的 ModelPlanner 路径；template=模板')
    parser.add_argument('--no-delivery', action='store_true', help='只写事件包，不生成交付包')
    parser.add_argument('--json', action='store_true', help='输出机器可读结果')
    return parser


def _load_index(path: str):
    """按需加载游戏索引；为空时返回 None。"""
    if not path:
        return None
    from research.knowledge import load_game_index  # noqa: PLC0415 - 仅在需要时导入

    try:
        return load_game_index(path)
    except ValueError as exc:
        print(f'游戏索引无效: {exc}', file=sys.stderr)
        return None


def main(argv: Sequence[str] | None = None, *,
         planner_caller: Any = None,
         legacy_client: Any = None) -> int:
    """CLI 入口。

    ``planner_caller`` / ``legacy_client`` 是测试注入点：前者替换 ``--planner model``
    的 :class:`~research.model_planner.ModelCaller`，后者替换旧 OpenAI 兼容客户端；
    生产调用保持 ``main()`` 无参形式。
    """
    args = build_parser().parse_args(argv)
    if args.live and args.replay:
        print('--live 与 --replay 不能同时使用', file=sys.stderr)
        return 2
    if args.provider and (args.live or args.replay):
        print('--provider 不能与 --live / --replay 同时使用', file=sys.stderr)
        return 2
    replay_event = None
    if args.replay:
        from .replay import ReplayDriver, ReplayError, load_replay_event  # noqa: PLC0415

        try:
            replay_event = load_replay_event(args.replay)
        except ReplayError as exc:
            print(f'回放证据无效: {exc}', file=sys.stderr)
            return 2
        try:
            lead = ResearchLead(
                lead_id=f'lead_{replay_event.event_id}',
                title=replay_event.title, event_type=args.event_type or 'event',
                observed_at=replay_event.published_at,
                source_urls=(replay_event.url,))
        except ValueError as exc:
            print(f'回放线索无效: {exc}', file=sys.stderr)
            return 2
    else:
        try:
            lead = _load_lead(args)
        except (OSError, ValueError, KeyError) as exc:
            print(f'线索无效: {exc}', file=sys.stderr)
            return 2

    event_id = _event_id_from(lead.title, args.event_id or
                              (replay_event.event_id if replay_event else None))
    out_root = Path(args.out) / event_id
    out_root.mkdir(parents=True, exist_ok=True)
    state_path = out_root / 'research-state.json'

    index = _load_index(args.knowledge_index)
    router = _provider_router(args) if args.provider else None
    planner_info: dict[str, Any] = {'planner': 'template'}
    try:
        plan, planner_info = _plan(args, lead, index=index, router=router,
                                   planner_caller=planner_caller,
                                   legacy_client=legacy_client)
    except PlannerUnavailable as exc:
        print(str(exc), file=sys.stderr)
        return 3
    except PlannerError as exc:
        print(f'规划失败: {exc}', file=sys.stderr)
        return 3
    if args.planner == 'model' and planner_info.get('planner') == 'template_fallback':
        print(f"模型规划降级模板：{planner_info.get('model_error', '')}",
              file=sys.stderr)
    if args.plan_only:
        payload = {'ok': True, 'plan': plan.as_dict(), 'event_id': event_id,
                   'planner': planner_info}
        if router is not None:
            payload['provider_log'] = str(_write_provider_log(router, out_root))
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if router is not None:
        driver_factory = provider_driver_factory(router)
    elif args.live:
        driver_factory = _live_factory(timeout=45.0)
    elif replay_event is not None:
        driver_factory = lambda source: ReplayDriver(replay_event)  # noqa: E731
    else:
        driver_factory = _fixture_factory(Path(args.fixtures))

    store = AcquisitionStore(out_root / 'acquisition.sqlite3')
    fallbacks: list[dict[str, Any]] = []
    try:
        runner = ResearchRunner(
            driver_factory=driver_factory, store=store,
            policy=AdaptiveObservationPolicy(),
            budgets=Budget(max_units=args.budget_units, max_captures=8,
                           max_ocr_calls=8, max_vlm_calls=0, max_steps=args.max_steps))
        outcome = runner.run(plan, state_path=state_path, resume=args.resume)
        if router is not None:
            # 降级审计与 provider 调用一起落盘：degraded 来源不能只出现在日志文本里。
            fallbacks = driver_factory.fallback_records()
            _write_provider_log(router, out_root, fallbacks=fallbacks)

        primary = select_primary_evidence(outcome, store.evidence_by_capture)
        pack: dict[str, Any] | None = None
        delivery: dict[str, Any] | None = None
        if primary is None:
            print('警告：没有可用的主来源证据，未写事件包', file=sys.stderr)
        else:
            captures = [{'capture_id': primary.capture_id,
                         'page_version': primary.page_version,
                         'region': primary.region,
                         'extraction': primary.extraction,
                         'source_url': primary.source_url,
                         'verified': primary.verified,
                         'bbox': list(primary.bbox) if primary.bbox else None}]
            for fact in outcome.facts:
                if fact.page_version != primary.page_version:
                    continue
                evidence = store.evidence_by_capture(fact.capture_id)
                if evidence is None:
                    continue
                if any(item['capture_id'] == evidence.capture_id for item in captures):
                    continue
                captures.append({'capture_id': evidence.capture_id,
                                 'page_version': evidence.page_version,
                                 'region': evidence.region,
                                 'extraction': evidence.extraction,
                                 'source_url': evidence.source_url,
                                 'verified': evidence.verified,
                                 'bbox': list(evidence.bbox) if evidence.bbox else None})
            try:
                pack = build_event_pack(
                    outcome, event_id=event_id, body=primary.text,
                    page_version=primary.page_version, captures=captures,
                    title=lead.title, url=primary.source_url,
                    published_at=(replay_event.published_at if replay_event else ''),
                    fetched_at=((replay_event.fetched_at if replay_event else '')
                                or primary.at),
                    source=('V4 research 回放既有真实取证产物（未重新访问站点）'
                            if replay_event else
                            'V4 research 公开页面取证（研究循环）；发布时间未确认'))
                write_event_pack(pack, out_root / 'pack')
                if not args.no_delivery:
                    body_chars = len(primary.text)
                    if body_chars >= MIN_INGEST_BODY_CHARS:
                        built = _build_delivery_pack(out_root / 'pack',
                                                     Path(args.delivery_dir))
                        row = next((item for item in built.get('events') or []
                                    if item.get('event_id') == event_id), {})
                        delivery = {'status': row.get('status', ''),
                                    'checks_passed': bool(row.get('checks_passed'))}
                    else:
                        # 正文不足 200 字时交付索引会跳过该事件；只写单事件预览。
                        delivery = write_delivery(pack, out_root / 'pack',
                                                  Path(args.delivery_dir))
                        delivery['note'] = (f'正文 {body_chars} 字，低于入库门槛 '
                                            f'{MIN_INGEST_BODY_CHARS}；仅单事件预览，未进索引')
            except PackError as exc:
                print(f'事件包组装失败: {exc}', file=sys.stderr)
                pack = None
    finally:
        store.close()

    result = {
        'ok': pack is not None,
        'event_id': event_id,
        'research_id': outcome.research_id,
        'stop_reason': outcome.stop_reason,
        'coverage': outcome.coverage(),
        'unknowns': list(outcome.unknowns),
        'not_applicable': list(outcome.not_applicable),
        'facts_total': len(outcome.facts),
        'facts_verified': len(outcome.verified_facts),
        'sources_attempted': list(outcome.sources_attempted),
        'cost': dict(outcome.cost),
        'pack_dir': str(out_root / 'pack') if pack else '',
        'delivery_status': (delivery or {}).get('status', ''),
        'cross_source_facts': len((pack or {}).get('final', {}).get('parsed', {}).get(
            'cross_source_facts') or []),
        'conflicts': len((pack or {}).get('final', {}).get('parsed', {}).get(
            'conflicts') or []),
        'body_chars': len(primary.text) if primary is not None else 0,
        'ingestible': bool(primary is not None
                           and len(primary.text) >= MIN_INGEST_BODY_CHARS),
        'state_path': str(state_path),
        'planner': planner_info,
        'provider': args.provider or '',
        'provider_calls': len(router.history) if router is not None else 0,
        'provider_log': (str(out_root / 'provider-calls.json')
                         if router is not None else ''),
        'degraded_sources': [item.get('url', '') for item in fallbacks
                             if item.get('degraded')],
        'note': '确定性研究闭环：覆盖判定为召回级，引文核验为确定性代理，未发布',
    }
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"事件 {event_id}：停止原因 {outcome.stop_reason}，"
              f"覆盖 {outcome.coverage()[0]}/{outcome.coverage()[1]}，"
              f"事实 {len(outcome.verified_facts)}/{len(outcome.facts)} 通过确定性核验")
        print(f"未解决问题：{', '.join(outcome.unknowns) or '无'}")
        if result['degraded_sources']:
            print(f"降级来源（degraded，不等于成功）：{', '.join(result['degraded_sources'])}")
        if pack:
            print(f"事件包：{out_root / 'pack'}")
            print(f"交付状态：{result['delivery_status'] or '未生成'}")
        print(f"研究状态：{state_path}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
