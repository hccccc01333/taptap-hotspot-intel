"""导出 V4.0 展示页数据：从仓库证据聚合出一份可复核的静态 JSON。

设计口径：

- 只读仓库内真实文件；**缺失文件写 null 并记入 gaps，不伪造字段**；
- ``build_showcase(root, generated_at)`` 是纯函数，可在临时目录上离线测试；
- ``--check`` 只校验、不写文件：重建结果与磁盘 JSON 比对（忽略顶层 generated_at）；
- 展示的是仓库证据快照，不是线上实时状态；生产默认仍为 V3。

用法::

    python -X utf8 scripts/export_v4_showcase.py
    python -X utf8 scripts/export_v4_showcase.py --check
    python -X utf8 scripts/export_v4_showcase.py --out spatial/public/v4-showcase.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:  # 仓库自带门禁实现；缺失时退回读 gate.json / 判 gap，不复制一套规则。
    from release.gate import GateError
    from release.gate import evaluate as evaluate_release
except Exception:  # noqa: BLE001 - 仅在脚本被单独拷走时发生  # pragma: no cover
    GateError = ValueError  # type: ignore[assignment,misc]
    evaluate_release = None  # type: ignore[assignment]

SCHEMA = 'v4-showcase-v1.0'
TZ = timezone(timedelta(hours=8))

STATUS_LABELS = {
    'implemented': '已实现',
    'partial': '部分',
    'gap': '缺口',
}
STATUS_ORDER = ('implemented', 'partial', 'gap')

# 12 个架构模块。progress 由 docs/V4-里程碑复核.md 的「综合完成度估计」表解析；
# 共享前端与官方参考库不在该表内，使用下面声明的保守状态。
MODULES: tuple[dict[str, Any], ...] = (
    {
        'id': 'architecture-contract',
        'name': '架构与契约',
        'layer': '契约层',
        'progress_name': '架构与契约',
        'declared_status': 'implemented',
        'responsibility': '冻结 V4 分层、验收口径与 V3 兼容边界，采用绞杀者迁移而不是重写生产链路。',
        'limits': '契约冻结不等于实现完成；各阶段仍以业务交付与冻结样本对照为退出条件。',
        'evidence': (
            ('docs/V4_ARCHITECTURE.md', '冻结架构'),
            ('docs/V4-交付层与共享前端契约.md', '交付契约'),
            ('docs/V4-里程碑复核.md', '进度复核'),
        ),
    },
    {
        'id': 'acquisition-harness',
        'name': 'Acquisition Harness',
        'layer': '执行层',
        'progress_name': 'Acquisition Harness',
        'declared_status': 'partial',
        'responsibility': '统一动作空间、工具路由、收据、预算、会话恢复与页面版本守卫。',
        'limits': '真实站点受本机 fake-IP 限制；Provider 真实调用未接通；VLM / Tabbit / 交互重放未实现。',
        'evidence': (
            ('acquisition/model.py', '契约与动作空间'),
            ('acquisition/harness.py', '执行循环'),
            ('acquisition/live_driver.py', '真实浏览器驱动'),
            ('docs/V4-里程碑复核.md', '进度复核'),
        ),
    },
    {
        'id': 'research-loop',
        'name': '研究循环',
        'layer': '研究层',
        'progress_name': '研究循环',
        'declared_status': 'partial',
        'responsibility': '问题规划、缺口驱动多来源取证、确定性引文核验、事件包组装。',
        'limits': '默认模板规划；模型规划仍是候选；真实正文全量覆盖仍有限。',
        'evidence': (
            ('research/loop.py', '研究循环'),
            ('research/planner.py', '问题规划'),
            ('research/verifier.py', '确定性核验'),
            ('docs/V4-研究循环.md', '循环记录'),
        ),
    },
    {
        'id': 'event-engine',
        'name': '事件与时效引擎',
        'layer': '证据层',
        'progress_name': '事件引擎',
        'declared_status': 'partial',
        'responsibility': '事件身份、时间线、事实版本、过期检测与跨来源冲突候选。',
        'limits': '同一事件不同 URL 的合并尚未完成；真实多来源样本有限。',
        'evidence': (
            ('context/engine.py', '事件版本'),
            ('context/event_match.py', '同事件候选'),
            ('context/timeliness.py', '时效补查'),
            ('docs/V4.08-多来源事件研究.md', '多来源研究'),
        ),
    },
    {
        'id': 'context-engineering',
        'name': 'Context Engineering',
        'layer': '上下文层',
        'progress_name': 'Context Engineering',
        'declared_status': 'partial',
        'responsibility': '按问题检索、字符预算、保底覆盖与 Context Card 压缩。',
        'limits': '紧预算下事实保留有提升，但无语义重排/压缩；未与「不选择」做质量对照。',
        'evidence': (
            ('research/context_engineering.py', '上下文选择'),
            ('research/context_recall.py', '事实保留评测'),
            ('docs/V4.09-Context事实保留率.md', '实测记录'),
        ),
    },
    {
        'id': 'business-knowledge',
        'name': 'TapTap 业务知识引擎',
        'layer': '知识层',
        'progress_name': 'TapTap 业务知识',
        'declared_status': 'partial',
        'responsibility': '官方文档、运营案例与玩家需求观察的结构化知识单元，按阶段检索并注入。',
        'limits': '51 条单元覆盖 12/12 知识包（KB07–10 已补 19 条）；各包深度不均衡，不能宣称知识库已建成。',
        'evidence': (
            ('business_knowledge/seeds/taptap-v4.05.1.jsonl', '结构化知识单元'),
            ('business_knowledge/seeds/taptap-v4.05.6-kb07-10.jsonl', 'KB07–10 扩充'),
            ('business_knowledge/store.py', '知识库校验'),
            ('docs/V4.25-知识包补全与官方参考库.md', '补全记录'),
        ),
    },
    {
        'id': 'official-reference-library',
        'name': '官方内容参考库',
        'layer': '知识层',
        'progress_name': None,
        'declared_status': 'partial',
        'responsibility': '官方文章、活动案例与表达规范的双路径登记（自采集公开页 / 授权签名）。',
        'limits': '自采公开库 10 来源 / 4 结构模式（structure only，不含原文）；公开页不是转载许可，语义复核仍需人工。',
        'evidence': (
            ('context/official_reference_library.py', '双路径契约'),
            ('scripts/build_official_reference_library.py', '自采构建'),
            ('docs/V4.25-知识包补全与官方参考库.md', '来源与模式'),
            ('docs/V4_OFFICIAL_REFERENCE_LIBRARY.md', '边界与现状'),
        ),
    },
    {
        'id': 'delivery',
        'name': '交付层',
        'layer': '交付层',
        'progress_name': '业务交付',
        'declared_status': 'partial',
        'responsibility': '三类型交付包、自动检查、审核状态与公开静态导出。',
        'limits': '所有交付仍为 draft/needs_review；自动检查通过不等于事实核验或发布许可。',
        'evidence': (
            ('context/delivery.py', '交付契约'),
            ('context/delivery_review.py', '人工审核状态'),
            ('scripts/v4_delivery_pack.py', '交付组装'),
            ('spatial/public/v4-deliveries/index.json', '公开静态索引'),
        ),
    },
    {
        'id': 'shared-frontend',
        'name': '共享前端',
        'layer': '前端层',
        'progress_name': None,
        'declared_status': 'implemented',
        'responsibility': 'V1 / V2 / V3 与 V4 交付页共用同一静态前端，读取只读导出数据。',
        'limits': '静态页只展示已导出内容；人工审核需连接登录后端。',
        'evidence': (
            ('spatial/src/main.tsx', '版本路由'),
            ('spatial/src/V3Workspace.tsx', 'V3 工作台'),
            ('spatial/src/V4Deliveries.tsx', 'V4 交付页'),
        ),
    },
    {
        'id': 'evaluation',
        'name': 'Evaluation Harness',
        'layer': '评测层',
        'progress_name': 'Evaluation Harness',
        'declared_status': 'partial',
        'responsibility': '冻结样本、确定性代理评分、分层评测与失败归因。',
        'limits': 'ABCD 为单次运行、人工构造线索为主；确定性评分只覆盖结构与关键词。',
        'evidence': (
            ('ops_eval/config.yaml', '评测配置'),
            ('scripts/v4_system_evaluation.py', '系统评测入口'),
            ('docs/V4.10-OpsEval四组实验.md', '四组实验'),
        ),
    },
    {
        'id': 'adaptive-learning',
        'name': '策略学习',
        'layer': '学习层',
        'progress_name': '策略学习',
        'declared_status': 'partial',
        'responsibility': '把可机械判定的评测失败归类为待审批的策略提案，不自动改配置。',
        'limits': '只生成 proposal；未做冻结对照，未修改任何 prompt、知识库或生产配置。',
        'evidence': (
            ('research/adaptive_learning.py', '失败归类与提案'),
            ('docs/V4.12-AdaptiveLearning提案.md', '提案说明'),
            ('docs_local/evaluations/v4.12-adaptive-20261204/proposals.json', '本地提案记录'),
        ),
    },
    {
        'id': 'production-migration',
        'name': '生产迁移',
        'layer': '迁移层',
        'progress_name': '生产迁移',
        'declared_status': 'partial',
        'responsibility': 'V3 继续生产、V4 只做影子输出；迁移以证据增益和人工核查为前提。',
        'limits': '生产默认仍为 V3；V4 未替换任何生产职责，生产晋升计数为 0。',
        'evidence': (
            ('release/evidence.json', '发布证据'),
            ('docs/V4.14-发布门禁.md', '门禁与回滚'),
            ('docs/V4.13-V3V4影子对照.md', '影子对照'),
        ),
    },
)

PROGRESS_NAME_TO_ID = {
    str(module['progress_name']): module['id']
    for module in MODULES
    if module['progress_name']
}

KB_PACKAGES: tuple[dict[str, Any], ...] = (
    {'kb': 'KB01', 'name': '平台商业模式', 'suggested_words': 20000},
    {'kb': 'KB02', 'name': '分发与推荐', 'suggested_words': 30000},
    {'kb': 'KB03', 'name': '用户生命周期', 'suggested_words': 40000},
    {'kb': 'KB04', 'name': '社区运营', 'suggested_words': 50000},
    {'kb': 'KB05', 'name': '发行与生命周期', 'suggested_words': 40000},
    {'kb': 'KB06', 'name': '内容生态', 'suggested_words': 40000},
    {'kb': 'KB07', 'name': '热点传播', 'suggested_words': 50000},
    {'kb': 'KB08', 'name': '增长创意与案例', 'suggested_words': 80000},
    {'kb': 'KB09', 'name': '玩家需求与画像', 'suggested_words': 50000},
    {'kb': 'KB10', 'name': '品类与行业', 'suggested_words': 60000},
    {'kb': 'KB11', 'name': '指标与评估', 'suggested_words': 30000},
    {'kb': 'KB12', 'name': '内容安全与风险', 'suggested_words': 20000},
)

SEED_SPECS: tuple[dict[str, str], ...] = (
    {
        'key': 'units',
        'path': 'business_knowledge/seeds/taptap-v4.05.1.jsonl',
        'label': '结构化知识单元',
    },
    {
        'key': 'units_extra',
        'path': 'business_knowledge/seeds/taptap-v4.05.6-kb07-10.jsonl',
        'label': 'KB07–KB10 扩充',
    },
    {
        'key': 'cases',
        'path': 'business_knowledge/seeds/taptap-cases-v4.05.3.jsonl',
        'label': '公开运营案例',
    },
    {
        'key': 'needs',
        'path': 'business_knowledge/seeds/taptap-needs-v4.05.4.jsonl',
        'label': '玩家需求观察',
    },
)


# ---------------------------------------------------------------------------
# 基础读写与路径
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec='seconds')


def _rel(root: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _gap(area: str, kind: str, path: str, detail: str) -> dict[str, str]:
    return {'area': area, 'kind': kind, 'path': path, 'detail': detail}


def _read_json(root: Path, rel: str, area: str,
               gaps: list[dict[str, str]]) -> dict[str, Any] | None:
    path = root / rel
    if not path.is_file():
        gaps.append(_gap(area, 'missing_file', rel, '文件不存在，相关区块写 null。'))
        return None
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        gaps.append(_gap(area, 'invalid_json', rel,
                         f'读取或解析失败（{exc.__class__.__name__}），相关区块写 null。'))
        return None
    if not isinstance(value, dict):
        gaps.append(_gap(area, 'invalid_shape', rel, '顶层不是 JSON 对象，相关区块写 null。'))
        return None
    return value


def _read_jsonl(root: Path, rel: str, area: str,
                gaps: list[dict[str, str]]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    path = root / rel
    meta: dict[str, Any] = {'path': rel, 'exists': False, 'records': 0,
                            'parse_errors': 0, 'schemas': []}
    if not path.is_file():
        gaps.append(_gap(area, 'missing_file', rel, '文件不存在，统计按 0 条处理。'))
        return [], meta
    meta['exists'] = True
    try:
        text = path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        gaps.append(_gap(area, 'invalid_jsonl', rel,
                         f'读取失败（{exc.__class__.__name__}），统计按 0 条处理。'))
        return [], meta
    records: list[dict[str, Any]] = []
    errors = 0
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            errors += 1
            continue
        if not isinstance(value, dict):
            errors += 1
            continue
        records.append(value)
    meta['records'] = len(records)
    meta['parse_errors'] = errors
    meta['schemas'] = sorted({str(item.get('schema')) for item in records
                              if item.get('schema')})
    if errors:
        gaps.append(_gap(area, 'invalid_jsonl', rel,
                         f'{errors} 行无法解析为 JSON 对象，已跳过且未补造。'))
    return records, meta


# ---------------------------------------------------------------------------
# 进度表 / 模块
# ---------------------------------------------------------------------------


def _load_progress(root: Path, gaps: list[dict[str, str]]) -> dict[str, int]:
    rel = 'docs/V4-里程碑复核.md'
    path = root / rel
    if not path.is_file():
        gaps.append(_gap('modules', 'missing_file', rel,
                         '缺少进度复核文档，模块 progress 写 null（按保守状态展示）。'))
        return {}
    try:
        text = path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        gaps.append(_gap('modules', 'invalid_document', rel,
                         f'读取失败（{exc.__class__.__name__}），模块 progress 写 null。'))
        return {}
    pattern = re.compile(r'^\|\s*([^|*]+?)\s*\|\s*(\d{1,3})\s*%\s*\|\s*$')
    progress: dict[str, int] = {}
    for line in text.splitlines():
        match = pattern.match(line)
        if not match:
            continue
        name = match.group(1).strip()
        module_id = PROGRESS_NAME_TO_ID.get(name)
        if not module_id:
            continue
        value = int(match.group(2))
        if 0 <= value <= 100:
            progress[module_id] = value
    if not progress:
        gaps.append(_gap('modules', 'progress_table_missing', rel,
                         '未能从「综合完成度估计」表解析出模块进度，progress 写 null。'))
    return progress


def _status_for(progress: int | None, declared: str, evidence_present: int) -> str:
    if evidence_present <= 0:
        return 'gap'
    if progress is None:
        return declared
    if progress >= 80:
        return 'implemented'
    if progress >= 10:
        # 有实现但覆盖不足的模块记「部分」；只有真实能力为空（如官方参考库）
        # 才记「缺口」，避免把 32 条知识单元说成完全没有。
        return 'partial'
    return 'gap'


def _build_modules(root: Path, progress: dict[str, int],
                   gaps: list[dict[str, str]]) -> list[dict[str, Any]]:
    modules: list[dict[str, Any]] = []
    for definition in MODULES:
        evidence: list[dict[str, Any]] = []
        for rel, label in definition['evidence']:
            exists = (root / rel).is_file()
            evidence.append({'path': rel, 'label': label, 'exists': exists})
            if not exists:
                gaps.append(_gap(f"module:{definition['id']}", 'missing_evidence', rel,
                                 '模块证据文件缺失，卡片按缺口展示。'))
        present = sum(1 for item in evidence if item['exists'])
        value = progress.get(str(definition['id']))
        status = _status_for(value, str(definition['declared_status']), present)
        modules.append({
            'id': definition['id'],
            'name': definition['name'],
            'layer': definition['layer'],
            'responsibility': definition['responsibility'],
            'status': status,
            'status_label': STATUS_LABELS[status],
            'progress': value,
            'progress_source': ('docs/V4-里程碑复核.md#综合完成度估计'
                                if value is not None else None),
            'evidence': evidence,
            'evidence_present': present,
            'evidence_total': len(evidence),
            'limits': definition['limits'],
        })
    return modules


# ---------------------------------------------------------------------------
# 知识库
# ---------------------------------------------------------------------------


def _count_values(values: Iterable[Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for value in values:
        if value is None:
            continue
        text = str(value)
        if not text:
            continue
        counts[text] = counts.get(text, 0) + 1
    return dict(sorted(counts.items()))


def _build_knowledge(root: Path, gaps: list[dict[str, str]]) -> dict[str, Any]:
    records: dict[str, list[dict[str, Any]]] = {}
    files: list[dict[str, Any]] = []
    for spec in SEED_SPECS:
        loaded, meta = _read_jsonl(root, spec['path'], 'knowledge', gaps)
        records[spec['key']] = loaded
        files.append({**meta, 'key': spec['key'], 'label': spec['label']})
    records['units'] = records['units'] + records.pop('units_extra', [])
    units = records['units']
    cases = records['cases']
    needs = records['needs']
    available = any(item['records'] for item in files)
    by_kb = _count_values(item.get('kb') for item in units)
    packages = []
    for package in KB_PACKAGES:
        count = by_kb.get(str(package['kb']), 0)
        packages.append({**package, 'count': count,
                         'status': 'partial' if count else 'gap',
                         'status_label': STATUS_LABELS['partial'] if count else STATUS_LABELS['gap']})
    stages: dict[str, int] = {}
    for unit in units:
        for stage in unit.get('applicable_stage') or []:
            stages[str(stage)] = stages.get(str(stage), 0) + 1
    review_dates = sorted(str(item.get('review_date')) for item in units
                          if item.get('review_date'))
    return {
        'available': available,
        'files': files,
        'units': {
            'total': len(units),
            'by_kb': by_kb,
            'by_stage': dict(sorted(stages.items())),
            'by_domain': _count_values(item.get('domain') for item in units),
            'source_types': _count_values(item.get('source_type') for item in units),
            'with_source_url': sum(1 for item in units if item.get('source_url')),
            'review_date_min': review_dates[0] if review_dates else None,
            'review_date_max': review_dates[-1] if review_dates else None,
        },
        'packages': packages,
        'packages_covered': sum(1 for item in packages if item['count']),
        'packages_total': len(packages),
        'cases': {
            'total': len(cases),
            'activity_types': _count_values(item.get('activity_type') for item in cases),
            'effect_data': _count_values(item.get('effect_data') for item in cases),
            'with_public_signals': sum(1 for item in cases if item.get('public_signals')),
        },
        'needs': {
            'total': len(needs),
            'categories': _count_values(item.get('category') for item in needs),
            'channels': _count_values(item.get('channel') for item in needs),
            'prevalence_claims': sum(1 for item in needs if item.get('prevalence_claim') is True),
        },
        'notes': [
            '知识统计来自 business_knowledge/seeds/*.jsonl 的实际行数，不按建议规模估算补齐。',
            '12 个知识包的建议规模来自 docs/V4.05-业务知识引擎.md 第 5 节；当前覆盖远低于建议规模。',
            '玩家需求观察是非代表性样本，不能推断总体比例。',
        ],
    }


# ---------------------------------------------------------------------------
# 交付 / 研究
# ---------------------------------------------------------------------------


def _delivery_items(index: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not index or not isinstance(index.get('deliveries'), list):
        return []
    items = []
    for raw in index['deliveries']:
        if not isinstance(raw, dict):
            continue
        items.append({
            'event_id': raw.get('event_id'),
            'title': raw.get('title'),
            'kind': raw.get('kind'),
            'status': raw.get('status'),
            'checks_passed': raw.get('checks_passed'),
            'review_status': raw.get('review_status'),
            'review_risks': raw.get('review_risks') or [],
            'published_at': raw.get('published_at'),
        })
    return items


def _latest_research_index(root: Path,
                           gaps: list[dict[str, str]]) -> tuple[str | None, dict[str, Any] | None]:
    base = root / 'data/v4/research-deliveries'
    candidates = sorted(base.glob('*/index.json')) if base.is_dir() else []
    if not candidates:
        gaps.append(_gap('deliveries.research', 'missing_file',
                         'data/v4/research-deliveries/*/index.json',
                         '没有找到研究交付索引，最近研究区块写 null。'))
        return None, None
    parsed: list[tuple[str, str, Path, dict[str, Any]]] = []
    for path in candidates:
        try:
            value = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            gaps.append(_gap('deliveries.research', 'invalid_json',
                             _rel(root, path),
                             f'读取或解析失败（{exc.__class__.__name__}），候选被跳过。'))
            continue
        if not isinstance(value, dict):
            gaps.append(_gap('deliveries.research', 'invalid_shape', _rel(root, path),
                             '顶层不是 JSON 对象，候选被跳过。'))
            continue
        generated = str(value.get('generated_at') or '')
        parsed.append((generated, path.parent.name, path, value))
    if not parsed:
        return None, None
    parsed.sort(key=lambda item: (item[0], item[1]))
    _, _, path, value = parsed[-1]
    return _rel(root, path), value


def _build_deliveries(root: Path, gaps: list[dict[str, str]]) -> dict[str, Any]:
    public_rel = 'spatial/public/v4-deliveries/index.json'
    public = _read_json(root, public_rel, 'deliveries.public', gaps)
    public_items = _delivery_items(public)
    public_block: dict[str, Any] | None
    if public is None:
        public_block = None
    else:
        public_block = {
            'path': public_rel,
            'available': True,
            'schema': public.get('schema'),
            'generated_at': public.get('generated_at'),
            'total': len(public_items),
            'needs_review': sum(1 for item in public_items
                                if (item.get('review_status') or item.get('status')) == 'needs_review'),
            'checks_passed': sum(1 for item in public_items if item.get('checks_passed') is True),
            'items': public_items,
            'note': public.get('note'),
        }

    research_rel, research = _latest_research_index(root, gaps)
    research_block: dict[str, Any] | None = None
    if research_rel and research is not None:
        items = _delivery_items(research)
        pipeline_rel = None
        pipeline: dict[str, Any] | None = None
        if research_rel.startswith('data/v4/research-deliveries/'):
            run_name = research_rel.split('/')[-2]
            pipeline_rel = f'data/v4/research-pipeline/{run_name}/pipeline-report.json'
            pipeline = _read_json(root, pipeline_rel, 'deliveries.research', gaps)
        research_block = {
            'path': research_rel,
            'pipeline_path': pipeline_rel,
            'available': True,
            'schema': research.get('schema'),
            'generated_at': research.get('generated_at'),
            'total': len(items),
            'needs_review': sum(1 for item in items
                                if (item.get('review_status') or item.get('status')) == 'needs_review'),
            'checks_passed': sum(1 for item in items if item.get('checks_passed') is True),
            'items': items,
            'summary': (pipeline or {}).get('summary'),
            'note': research.get('note'),
        }
    return {'public_index': public_block, 'research': research_block}


# ---------------------------------------------------------------------------
# 评测 / 提案
# ---------------------------------------------------------------------------


def _shadow_group(root: Path, rel: str, group_id: str,
                  gaps: list[dict[str, str]]) -> dict[str, Any] | None:
    data = _read_json(root, rel, 'evaluations.shadow', gaps)
    if data is None:
        return None
    summary = data.get('summary') if isinstance(data.get('summary'), dict) else {}
    return {
        'id': group_id,
        'path': rel,
        'available': True,
        'total': summary.get('total'),
        'matched': summary.get('total') if isinstance(summary.get('total'), int)
        and isinstance(summary.get('comparable_fact_rows'), int)
        and summary.get('total') == summary.get('comparable_fact_rows') else None,
        'comparable_fact_rows': summary.get('comparable_fact_rows'),
        'avg_facts_v3': summary.get('avg_facts_v3'),
        'avg_facts_v4': summary.get('avg_facts_v4'),
        'v4_zero_fact_rows': summary.get('v4_zero_fact_rows'),
        'v4_more_facts_rows': summary.get('v4_more_facts_rows'),
        'avg_latency_v3_s': summary.get('avg_latency_v3_s'),
        'note': data.get('note'),
    }


def _build_shadow(root: Path, release_evidence: dict[str, Any] | None,
                  gaps: list[dict[str, str]]) -> dict[str, Any] | None:
    groups = [
        group for group in (
            _shadow_group(root, 'docs_local/evaluations/v4.13-shadow6-20261204/summary.json',
                          'production_history', gaps),
            _shadow_group(root, 'docs_local/evaluations/v4.13-bench-20261204/summary.json',
                          'benchmark', gaps),
        ) if group is not None
    ]
    declared = (release_evidence or {}).get('shadow')
    declared = declared if isinstance(declared, dict) else {}
    has_declared = any(key in declared for key in
                       ('pairs_total', 'matched_total', 'production_history_pairs',
                        'benchmark_pairs', 'v3_same_input_rerun'))
    if not groups and not has_declared:
        return None
    if groups:
        pairs_total = sum(int(group['total'] or 0) for group in groups)
        matched_total = sum(int(group.get('comparable_fact_rows') or 0) for group in groups)
    else:
        pairs_total = declared.get('pairs_total')
        matched_total = declared.get('matched_total')
    return {
        'available': True,
        'details_available': bool(groups),
        'pairs_total': pairs_total,
        'matched_total': matched_total,
        'production_history_pairs': declared.get('production_history_pairs'),
        'benchmark_pairs': declared.get('benchmark_pairs'),
        'v3_same_input_rerun': declared.get('v3_same_input_rerun'),
        'groups': groups,
        'note': ('只做字段级描述统计；不是质量结论，也不是规模化影子运行。'
                 + ('V3 同输入重跑已用官方公告取得真实交付（G3），但仅 1 个事件；'
                    '仍不是规模化影子运行。' if declared.get('v3_same_input_rerun')
                    else 'V3 无同输入重跑入口，现有对照不能当作影子运行。')),
    }


def _build_evaluations(root: Path, release_evidence: dict[str, Any] | None,
                       gaps: list[dict[str, str]]) -> dict[str, Any]:
    abcd_rel = 'docs_local/evaluations/v4.10-abcd20-20261204/summary.json'
    abcd_raw = _read_json(root, abcd_rel, 'evaluations.abcd', gaps)
    abcd: dict[str, Any] | None = None
    if abcd_raw is not None:
        arms = abcd_raw.get('arms') if isinstance(abcd_raw.get('arms'), dict) else {}
        arm_rows = []
        for arm_id in ('A', 'B', 'C', 'D'):
            value = arms.get(arm_id)
            if not isinstance(value, dict):
                continue
            arm_rows.append({
                'id': arm_id,
                'label': str(((abcd_raw.get('contexts') or {}).get(arm_id) or {}).get('label')
                             or arm_id),
                'n': value.get('n'),
                'valid_json_rate': value.get('valid_json_rate'),
                'stage_match_rate': value.get('stage_match_rate'),
                'constraints_rate': value.get('constraints_rate'),
                'avg_mechanism_terms': value.get('avg_mechanism_terms'),
                'knowledge_refs_total': value.get('knowledge_refs_total'),
                'avg_chars': value.get('avg_chars'),
            })
        cost = abcd_raw.get('cost') if isinstance(abcd_raw.get('cost'), dict) else {}
        usage = abcd_raw.get('usage') if isinstance(abcd_raw.get('usage'), dict) else {}
        abcd = {
            'path': abcd_rel,
            'available': True,
            'schema': abcd_raw.get('schema'),
            'at': abcd_raw.get('at'),
            'model': abcd_raw.get('model'),
            'clues': abcd_raw.get('clues'),
            'rows': abcd_raw.get('rows'),
            'repeats': abcd_raw.get('repeats'),
            'arms': arm_rows,
            'cost': {'total_yuan': cost.get('total_yuan'),
                     'assumption': cost.get('assumption')},
            'usage': {'total_tokens': usage.get('total_tokens')},
            'note': abcd_raw.get('note'),
        }

    adaptive_rel = 'docs_local/evaluations/v4.12-adaptive-20261204/proposals.json'
    adaptive_raw = _read_json(root, adaptive_rel, 'evaluations.adaptive', gaps)
    adaptive: dict[str, Any] | None = None
    if adaptive_raw is not None:
        proposals = []
        for raw in adaptive_raw.get('proposals') or []:
            if not isinstance(raw, dict):
                continue
            proposals.append({
                'proposal_id': raw.get('proposal_id'),
                'kind': raw.get('kind'),
                'target': raw.get('target'),
                'rationale': raw.get('rationale'),
                'expected_metric': raw.get('expected_metric'),
                'status': raw.get('status'),
                'guardrails': raw.get('guardrails') or [],
                'evidence_count': len(raw.get('evidence') or []),
            })
        adaptive = {
            'path': adaptive_rel,
            'available': True,
            'schema': adaptive_raw.get('schema'),
            'generated_at': adaptive_raw.get('generated_at'),
            'proposals': proposals,
            'failures': adaptive_raw.get('failures'),
            'guardrails': adaptive_raw.get('guardrails'),
        }
    return {
        'abcd': abcd,
        'shadow': _build_shadow(root, release_evidence, gaps),
        'adaptive': adaptive,
    }


# ---------------------------------------------------------------------------
# 发布门禁 / 数据边界
# ---------------------------------------------------------------------------


def _build_release_gate(root: Path, release_evidence: dict[str, Any] | None,
                        gaps: list[dict[str, str]]) -> dict[str, Any] | None:
    if release_evidence is None:
        return None
    if evaluate_release is None:  # pragma: no cover
        gaps.append(_gap('release_gate', 'gate_module_missing', 'release/gate.py',
                         '无法导入 release.gate，门禁区块写 null。'))
        return None
    try:
        result = evaluate_release(release_evidence)
    except (GateError, ValueError, TypeError, KeyError) as exc:
        gaps.append(_gap('release_gate', 'invalid_evidence', 'release/evidence.json',
                         f'门禁证据无效（{exc.__class__.__name__}），门禁区块写 null。'))
        return None
    gates = result.get('gates') or []
    passed = sum(1 for gate in gates if gate.get('status') == 'pass')
    waived = sum(1 for gate in gates if gate.get('status') == 'waived')
    return {
        'source': 'release.gate.evaluate',
        'evidence_path': 'release/evidence.json',
        'evidence_generated_at': release_evidence.get('generated_at'),
        'schema': result.get('schema'),
        'ready_for_release': result.get('ready_for_release'),
        'blocking_gates': result.get('blocking_gates') or [],
        'total': len(gates),
        'passed': passed,
        'waived': waived,
        'failed': len(gates) - passed - waived,
        'gates': gates,
        'note': result.get('note'),
    }


def _build_boundaries(release_evidence: dict[str, Any] | None) -> dict[str, Any]:
    evidence = release_evidence or {}
    production = evidence.get('production') if isinstance(evidence.get('production'), dict) else {}
    review = evidence.get('review') if isinstance(evidence.get('review'), dict) else {}
    data = evidence.get('data') if isinstance(evidence.get('data'), dict) else {}
    shadow = evidence.get('shadow') if isinstance(evidence.get('shadow'), dict) else {}
    production_default = production.get('default')
    auto_publish = production.get('auto_publish') if isinstance(production.get('auto_publish'), bool) else None
    human_reviewed = (review.get('human_reviewed_deliveries')
                      if isinstance(review.get('human_reviewed_deliveries'), int) else None)
    raw_content = data.get('raw_content_in_repo') if isinstance(data.get('raw_content_in_repo'), bool) else None
    internal_data = data.get('internal_data') if isinstance(data.get('internal_data'), bool) else None
    same_input = (shadow.get('v3_same_input_rerun')
                  if isinstance(shadow.get('v3_same_input_rerun'), bool) else None)

    statements = ['本页展示的是仓库证据快照，不是线上实时运行状态。']
    if production_default:
        statements.append(
            f'生产默认仍为 {production_default}；自动发布：'
            f'{"开启" if auto_publish else "关闭" if auto_publish is False else "未知"}。')
    else:
        statements.append('生产默认与自动发布状态以 release/evidence.json 为准，本页不推断。')
    if human_reviewed == 0:
        statements.append('人工评审 0 条；自动检查通过不等于人工审核通过。')
    elif human_reviewed is None:
        statements.append('人工评审数量未在证据中出现，本页不推断为 0。')
    if raw_content is False and internal_data is False:
        statements.append('公开仓库不含原文与内部数据；原文只留在本地忽略目录。')
    if same_input is False:
        statements.append('影子对照不是同一冻结输入重跑，不能作为质量结论。')
    statements.append('缺失文件与数据在 gaps 中列出，不补造字段。')
    return {
        'is_realtime': False,
        'production_default': production_default,
        'auto_publish': auto_publish,
        'human_reviewed_deliveries': human_reviewed,
        'raw_content_in_repo': raw_content,
        'internal_data': internal_data,
        'v3_same_input_rerun': same_input,
        'source': 'release/evidence.json',
        'statements': statements,
    }


# ---------------------------------------------------------------------------
# 汇总 / 导出
# ---------------------------------------------------------------------------


def _summary(modules: list[dict[str, Any]], knowledge: dict[str, Any],
             deliveries: dict[str, Any], evaluations: dict[str, Any],
             release_gate: dict[str, Any] | None) -> dict[str, Any]:
    module_counts = {status: sum(1 for item in modules if item['status'] == status)
                     for status in STATUS_ORDER}
    public_index = deliveries.get('public_index')
    research = deliveries.get('research')
    abcd = evaluations.get('abcd')
    shadow = evaluations.get('shadow')
    adaptive = evaluations.get('adaptive')
    return {
        'modules': {'total': len(modules), **module_counts},
        'knowledge': {
            'units': knowledge['units']['total'] if knowledge['available'] else None,
            'cases': knowledge['cases']['total'] if knowledge['available'] else None,
            'needs': knowledge['needs']['total'] if knowledge['available'] else None,
            'packages_covered': knowledge['packages_covered'],
            'packages_total': knowledge['packages_total'],
        },
        'deliveries': {
            'public_total': public_index['total'] if public_index else None,
            'research_total': research['total'] if research else None,
        },
        'evaluations': {
            'abcd_rows': abcd['rows'] if abcd else None,
            'shadow_pairs': shadow['pairs_total'] if shadow else None,
            'adaptive_proposals': len(adaptive['proposals']) if adaptive else None,
        },
        'release_gate': {
            'total': release_gate['total'] if release_gate else None,
            'passed': release_gate['passed'] if release_gate else None,
            'waived': release_gate.get('waived') if release_gate else None,
            'failed': release_gate['failed'] if release_gate else None,
            'blocking_gates': release_gate['blocking_gates'] if release_gate else None,
            'ready_for_release': release_gate['ready_for_release'] if release_gate else None,
        },
    }


def _sources(root: Path, deliveries: dict[str, Any]) -> list[dict[str, Any]]:
    research_path = (deliveries.get('research') or {}).get('path')
    specs = [
        ('release_evidence', 'release/evidence.json', '发布门禁 / 数据边界'),
        ('public_deliveries', 'spatial/public/v4-deliveries/index.json', '最近交付'),
        ('research_deliveries', research_path, '最近研究'),
        ('abcd_summary', 'docs_local/evaluations/v4.10-abcd20-20261204/summary.json',
         'A/B/C/D 评测'),
        ('shadow_summary', 'docs_local/evaluations/v4.13-shadow6-20261204/summary.json',
         '影子对照（6 对）'),
        ('bench_summary', 'docs_local/evaluations/v4.13-bench-20261204/summary.json',
         '影子对照（19 对）'),
        ('adaptive_proposals', 'docs_local/evaluations/v4.12-adaptive-20261204/proposals.json',
         '学习提案'),
        ('milestone_progress', 'docs/V4-里程碑复核.md', '模块进度'),
    ]
    rows = []
    for source_id, rel, section in specs:
        rows.append({
            'id': source_id,
            'path': rel,
            'section': section,
            'exists': bool(rel) and (root / str(rel)).is_file(),
        })
    return rows


def _dedupe_gaps(gaps: Sequence[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[tuple[str, str, str]] = set()
    result: list[dict[str, str]] = []
    for gap in gaps:
        key = (gap['area'], gap['kind'], gap['path'])
        if key in seen:
            continue
        seen.add(key)
        result.append(gap)
    return result


def build_showcase(root: str | Path = ROOT,
                   generated_at: str | None = None) -> dict[str, Any]:
    """从 ``root`` 下的真实文件构建展示数据；不写任何文件。"""
    root_path = Path(root).resolve()
    gaps: list[dict[str, str]] = []
    release_evidence = _read_json(root_path, 'release/evidence.json', 'release_gate', gaps)
    progress = _load_progress(root_path, gaps)
    modules = _build_modules(root_path, progress, gaps)
    knowledge = _build_knowledge(root_path, gaps)
    deliveries = _build_deliveries(root_path, gaps)
    evaluations = _build_evaluations(root_path, release_evidence, gaps)
    release_gate = _build_release_gate(root_path, release_evidence, gaps)
    boundaries = _build_boundaries(release_evidence)
    return {
        'schema': SCHEMA,
        'generated_at': generated_at or _now(),
        'title': 'V4.0 证据展示页',
        'source': {
            'kind': 'repository_evidence',
            'root': '.',
            'note': '聚合仓库内文档、种子库、静态导出与本地评测证据；不是线上实时数据。',
        },
        'summary': _summary(modules, knowledge, deliveries, evaluations, release_gate),
        'modules': modules,
        'knowledge': knowledge,
        'deliveries': deliveries,
        'evaluations': evaluations,
        'release_gate': release_gate,
        'boundaries': boundaries,
        'gaps': _dedupe_gaps(gaps),
        'sources': _sources(root_path, deliveries),
    }


def validate_showcase(data: dict[str, Any]) -> list[str]:
    """校验生成结果的硬性不变量；返回错误列表（空列表表示通过）。"""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ['顶层必须是 JSON 对象']
    if data.get('schema') != SCHEMA:
        errors.append(f"schema 必须为 {SCHEMA}")
    for key in ('generated_at', 'summary', 'modules', 'knowledge', 'deliveries',
                'evaluations', 'release_gate', 'boundaries', 'gaps', 'sources'):
        if key not in data:
            errors.append(f'缺少顶层字段：{key}')
    modules = data.get('modules')
    if not isinstance(modules, list):
        errors.append('modules 必须是数组')
    else:
        if len(modules) != 12:
            errors.append(f'modules 必须为 12 个，当前 {len(modules)} 个')
        ids = [item.get('id') for item in modules if isinstance(item, dict)]
        if len(set(ids)) != len(ids):
            errors.append('modules 存在重复 id')
        for item in modules:
            if not isinstance(item, dict):
                errors.append('modules 包含非对象条目')
                continue
            if item.get('status') not in STATUS_LABELS:
                errors.append(f"模块 {item.get('id')} 的 status 不合法")
            elif item.get('status_label') != STATUS_LABELS[item['status']]:
                errors.append(f"模块 {item.get('id')} 的 status_label 与 status 不一致")
            if not isinstance(item.get('evidence'), list) or not item['evidence']:
                errors.append(f"模块 {item.get('id')} 缺少证据列表")
    knowledge = data.get('knowledge')
    if not isinstance(knowledge, dict):
        errors.append('knowledge 必须是对象')
    elif not isinstance(knowledge.get('packages'), list) or len(knowledge['packages']) != 12:
        errors.append('knowledge.packages 必须为 12 个知识包')
    gate = data.get('release_gate')
    if gate is not None:
        if not isinstance(gate, dict):
            errors.append('release_gate 必须是对象或 null')
        else:
            gates = gate.get('gates')
            if not isinstance(gates, list) or len(gates) != 8:
                errors.append('release_gate.gates 必须为 8 项')
            else:
                gate_ids = [item.get('gate_id') for item in gates]
                expected = [f'G{index}' for index in range(1, 9)]
                if gate_ids != expected:
                    errors.append('release_gate 门禁编号必须为 G1..G8')
                passed = sum(1 for item in gates if item.get('status') == 'pass')
                if gate.get('passed') != passed:
                    errors.append('release_gate.passed 与门禁明细不一致')
                blocking = [item['gate_id'] for item in gates
                            if item.get('required') and item.get('status') not in ('pass', 'waived')]
                if gate.get('blocking_gates') != blocking:
                    errors.append('release_gate.blocking_gates 与门禁明细不一致')
                if gate.get('ready_for_release') != (not blocking):
                    errors.append('release_gate.ready_for_release 与阻断门禁不一致')
    summary = data.get('summary')
    if isinstance(summary, dict) and isinstance(modules, list):
        counts = summary.get('modules') or {}
        for status in STATUS_ORDER:
            actual = sum(1 for item in modules if item.get('status') == status)
            if counts.get(status) != actual:
                errors.append(f'summary.modules.{status} 与模块明细不一致')
        if counts.get('total') != len(modules):
            errors.append('summary.modules.total 与模块数量不一致')
    if not isinstance(data.get('gaps'), list):
        errors.append('gaps 必须是数组')
    return errors


def _comparable(data: dict[str, Any]) -> dict[str, Any]:
    copied = json.loads(json.dumps(data, ensure_ascii=False))
    copied.pop('generated_at', None)
    return copied


def _diff(left: Any, right: Any, prefix: str = '',
          result: list[str] | None = None, limit: int = 50) -> list[str]:
    if result is None:
        result = []
    if len(result) >= limit:
        return result
    if type(left) is not type(right):
        result.append(f'{prefix or "$"}: 类型不同')
        return result
    if isinstance(left, dict):
        for key in sorted(set(left) | set(right)):
            child = f'{prefix}.{key}' if prefix else str(key)
            if key not in left:
                result.append(f'{child}: 仅新结果中存在')
            elif key not in right:
                result.append(f'{child}: 仅磁盘文件存在')
            else:
                _diff(left[key], right[key], child, result, limit)
            if len(result) >= limit:
                break
    elif isinstance(left, list):
        if len(left) != len(right):
            result.append(f'{prefix}: 长度 {len(left)} != {len(right)}')
        for index, (left_item, right_item) in enumerate(zip(left, right)):
            _diff(left_item, right_item, f'{prefix}[{index}]', result, limit)
            if len(result) >= limit:
                break
    elif left != right:
        result.append(f'{prefix}: {left!r} != {right!r}')
    return result


def compare_showcase(existing: dict[str, Any], fresh: dict[str, Any]) -> list[str]:
    """比较磁盘 JSON 与重新构建结果（忽略顶层 generated_at）。"""
    return _diff(_comparable(existing), _comparable(fresh))


def write_showcase(data: dict[str, Any], out_path: str | Path) -> bool:
    """原子写入 JSON；内容未变化时返回 False。"""
    path = Path(out_path)
    text = json.dumps(data, ensure_ascii=False, indent=2) + '\n'
    if path.is_file():
        try:
            if path.read_text(encoding='utf-8') == text:
                return False
        except (OSError, UnicodeDecodeError):
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + '.tmp')
    temp.write_text(text, encoding='utf-8', newline='\n')
    os.replace(temp, path)
    return True


def _print_summary(data: dict[str, Any], out: str, changed: bool | None) -> None:
    summary = data.get('summary') or {}
    payload = {
        'out': out,
        'changed': changed,
        'modules': summary.get('modules'),
        'knowledge': summary.get('knowledge'),
        'deliveries': summary.get('deliveries'),
        'evaluations': summary.get('evaluations'),
        'release_gate': summary.get('release_gate'),
        'gaps': len(data.get('gaps') or []),
    }
    print(json.dumps(payload, ensure_ascii=False))


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='导出 V4.0 展示页静态 JSON（只读仓库证据）。')
    parser.add_argument('--root', default=None, help='仓库根目录（默认脚本上一级）')
    parser.add_argument('--out', default=None,
                        help='输出路径（默认 <root>/spatial/public/v4-showcase.json）')
    parser.add_argument('--check', action='store_true',
                        help='只校验：重建并与磁盘 JSON 比对，不写文件')
    args = parser.parse_args(argv)

    root = Path(args.root).resolve() if args.root else ROOT
    out = (Path(args.out).resolve() if args.out
           else root / 'spatial/public/v4-showcase.json')

    try:
        data = build_showcase(root)
    except Exception as exc:  # noqa: BLE001 - 防御性兜底  # pragma: no cover
        print(f'生成失败：{exc}', file=sys.stderr)
        return 2

    errors = validate_showcase(data)
    if errors:
        print('展示数据校验失败：', file=sys.stderr)
        for error in errors:
            print(f' - {error}', file=sys.stderr)
        return 2

    if args.check:
        if not out.is_file():
            print(f'缺少 {out}；请先运行 python scripts/export_v4_showcase.py', file=sys.stderr)
            return 1
        try:
            existing = json.loads(out.read_text(encoding='utf-8'))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            print(f'读取 {out} 失败（{exc.__class__.__name__}）', file=sys.stderr)
            return 1
        if not isinstance(existing, dict):
            print(f'{out} 顶层不是 JSON 对象', file=sys.stderr)
            return 1
        diffs = compare_showcase(existing, data)
        if diffs:
            print(f'{out} 已过期：{len(diffs)} 处差异（最多显示 20 条）', file=sys.stderr)
            for line in diffs[:20]:
                print(f' - {line}', file=sys.stderr)
            return 1
        print(json.dumps({'check': 'ok', 'out': str(out),
                          'modules': len(data['modules']),
                          'gates': (data.get('release_gate') or {}).get('total'),
                          'gaps': len(data['gaps'])}, ensure_ascii=False))
        return 0

    changed = write_showcase(data, out)
    _print_summary(data, str(out), changed)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
