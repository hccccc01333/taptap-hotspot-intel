"""从 V4.25 同一批官方公开页构建「官方内容参考库」（自采集路径，仅结构与节奏）。

输入是 ``scripts/collect_v4_knowledge_v2.py`` 产出的 ``collection.json`` 与 ``raw/`` 证据：
两者都在 ``docs_local``（本地证据，不入库）。输出：

- ``docs_local/official-reference-library/library.json``：``self_collected_public`` 来源 +
  结构/节奏模式，经 ``context.official_reference_library.validate_official_library`` 校验；
- ``docs_local/official-reference-library/report.md``：来源清单、模式清单、校验结果与边界说明。

硬约束：

1. **只登记溯源与结构**：URL、标题、抓取时间、正文 SHA-256、页面形态与派生的结构描述；
   不写原文、不写摘要、不写图片；
2. ``rights_status`` 只能是 ``self_collected_public``：自采集公开页面不是版权授权，
   ``usage_boundary`` 必须同时写明「仅参考结构」与「不得复制原文」；
3. ``provenance.verified`` 固定为 ``false``：机械采集不等于事实核验；
4. 模式只引用库内来源 ``ref_id``，不得引用外部或未登记来源；
5. 构建后再做一次机械查重：库/报告里的任何文本与来源正文的最长连续重合不得超过
   ``MAX_VERBATIM_RUN`` 字（语义抄袭仍需人工复核，机械检查只是下限）。

用法::

    python -X utf8 scripts/build_official_reference_library.py \
        --collection docs_local/evaluations/v4.25-kb07-10-20261204/collection.json \
        --out docs_local/official-reference-library
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json, atomic_write_text, output_lock
from context.official_reference_library import (
    OFFICIAL_REFERENCE_SCHEMA,
    SELF_COLLECTED_RIGHTS,
    official_library_summary,
    validate_official_library,
)

TZ = timezone(timedelta(hours=8))
COLLECTION_SCHEMA = 'v4.25-kb07-10-collection-v0.1'
DEFAULT_COLLECTION = 'docs_local/evaluations/v4.25-kb07-10-20261204/collection.json'
DEFAULT_OUT = 'docs_local/official-reference-library'
MAX_VERBATIM_RUN = 16
#: 只接受这两个官方站点；来源库不接受第三方转载页或海外站。
ALLOWED_HOSTS = ('developer.taptap.cn', 'www.taptap.cn')
_URL_RE = re.compile(r'https?://\S+')
BOUNDARY = ('仅参考结构与节奏，不得复制原文、标题措辞、图片或数据表述；'
            '自采集公开页面不构成版权授权或转载许可，使用前须独立核验事实。')
#: 采集侧来源类型 → 参考库来源类型（参考库只认 official_* 四类）。
SOURCE_TYPE_MAP = {
    'official_document': 'official_guideline',
    'official_skill': 'official_guideline',
    'official_manifest': 'official_guideline',
    'official_article': 'official_article',
    'official_activity': 'official_activity',
    'official_guideline': 'official_guideline',
}
PATTERN_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        'id': 'pattern_devdoc_ops_sectioned',
        'name': '开发者运营文档：目标陈述 + 编号小节 + 后台路径',
        'keys': ('doc-info-dissemination', 'doc-op-suggestions', 'doc-in-game-events'),
        'structure': ('开篇先用一两句说明为什么值得做，随后按「1.、1.1」编号切小节；'
                      '小节内先给结论或清单，再补后台路径、量化区间或字段要求；结尾常落在可执行动作上。'),
        'rhythm': ('节奏是先立目标、再拆动作、最后给限制或数值；单节长度中等，'
                   '列表与表格交替出现，读起来像操作手册而不是宣传稿。'),
        'apply_keywords': ['目标陈述', '编号小节', '后台路径', '量化区间', '操作手册'],
        'do_not_copy': ['小节标题原文', '正文句子', '表格数值表述', '配图与后台截图'],
    },
    {
        'id': 'pattern_community_stage_checklist',
        'name': '社区运营指南：阶段化事项清单',
        'keys': ('doc-community-stages', 'doc-community-advanced', 'doc-community-features',
                 'doc-embedded-moments'),
        'structure': ('按运营阶段或功能模块分块，每块先一句阶段判断，再用「事项 / 说明」两列'
                      '把动作与理由并置；活动类内容额外按参与方式与适用阶段做矩阵。'),
        'rhythm': ('节奏是「阶段定位 → 动作清单 → 注意事项」，每块内部短句并列，'
                   '信息密度高但句式克制，不铺陈情绪。'),
        'apply_keywords': ['阶段定位', '事项说明两列', '动作清单', '适用阶段'],
        'do_not_copy': ['阶段标题措辞', '事项说明原句', '活动案例叙述', '示例截图'],
    },
    {
        'id': 'pattern_review_rule_define_process',
        'name': '平台规则页：定义 + 违规类型 + 处理流程 + 时效',
        'keys': ('doc-review-management', 'doc-review-astroturfers'),
        'structure': ('先给一句价值或原则声明，再列违规类型或运营策略，每条配定义与典型场景；'
                      '随后单独成节写处理流程、响应时限与生效日期，最后用自查/更新说明收尾。'),
        'rhythm': ('节奏是「原则 → 判定 → 处置 → 时效」，越往后越具体；'
                   '大量使用「若……则……」条件句，避免修辞。'),
        'apply_keywords': ['原则声明', '违规类型', '处理流程', '响应时限', '生效日期'],
        'do_not_copy': ['规则条款原文', '错误示范文案', '处罚表述', '页面表格排版'],
    },
    {
        'id': 'pattern_industry_report_post',
        'name': '站内官方行业长帖：结论要点 + 分区小节',
        'keys': ('moment-whitepaper-2024',),
        'structure': ('标题给事件与年份，开头一段说明目的与合作方，紧接着用要点列表把最硬的数字前置；'
                      '正文按行业大盘、营销、平台运营、开发者服务等分区展开，每区先观点后数据。'),
        'rhythm': ('节奏是先结论后解释、先总量后结构；每个分区三到五段，'
                   '段尾常以一句趋势判断收束，最后回到获取完整报告的行动指引。'),
        'apply_keywords': ['结论前置', '要点列表', '分区小节', '数据支撑', '行动指引'],
        'do_not_copy': ['报告原文', '标题与分区标题', '数据表述', '图表与二维码'],
    },
)


# --------------------------------------------------------------------------- 工具
def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec='seconds')


def _sha256(text: str) -> str:
    return hashlib.sha256(str(text).encode('utf-8')).hexdigest()


def _normalize_ws(text: str) -> str:
    return re.sub(r'\s+', '', str(text))


def _canonical_url(value: str) -> str:
    text = str(value or '').strip()
    parts = urlsplit(text)
    if parts.scheme != 'https' or not parts.hostname:
        raise ValueError(f'来源 URL 必须是 https：{text!r}')
    if parts.hostname.lower() not in ALLOWED_HOSTS:
        raise ValueError(f'来源 URL 不是允许的官方站点（{"/".join(ALLOWED_HOSTS)}）：{text!r}')
    if parts.query or parts.fragment or parts.username or parts.password:
        raise ValueError(f'来源 URL 不得含查询参数/片段/用户信息：{text!r}')
    if parts.port not in (None, 443):
        raise ValueError(f'来源 URL 端口非法：{text!r}')
    return text


def longest_shared_run(text: str, body: str, *, min_k: int = 6,
                       max_k: int = 80) -> int:
    """最长连续重合字数（空白不计）；单调可二分，用于机械查重下限。"""
    left = _normalize_ws(text)
    right = _normalize_ws(body)
    if not left or not right:
        return 0

    def has_common(k: int) -> bool:
        if k <= 0:
            return True
        if len(right) < k or len(left) < k:
            return False
        grams = {right[i:i + k] for i in range(len(right) - k + 1)}
        return any(left[i:i + k] in grams for i in range(len(left) - k + 1))

    if not has_common(min_k):
        return 0
    best, low, high = min_k, min_k, max_k
    while low <= high:
        middle = (low + high) // 2
        if has_common(middle):
            best, low = middle, middle + 1
        else:
            high = middle - 1
    return best


def _safe_id(value: str) -> str:
    text = re.sub(r'[^A-Za-z0-9_.-]+', '_', str(value or '')).strip('._-')
    if not text or not re.match(r'[A-Za-z0-9]', text):
        raise ValueError(f'无法生成安全标识：{value!r}')
    return text[:120]


def _structure_notes(text: str, page_shape: str) -> list[str]:
    """从正文派生非逐字的结构描述；不复制任何正文句子。"""
    lines = [line.strip() for line in str(text or '').splitlines() if line.strip()]
    if not lines:
        raise ValueError('来源正文为空，无法登记结构')
    headings = sum(1 for line in lines if line.startswith('#'))
    bullets = sum(1 for line in lines if line.startswith(('- ', '* ')))
    tables = sum(1 for line in lines if '|' in line)
    numbers = sum(1 for line in lines if re.search(r'\d', line))
    first = len(lines[0])
    if first <= 20:
        first_form = '首行为短标题式陈述（不超过 20 字）'
    elif first <= 60:
        first_form = '首行为中等长度的主题陈述（20-60 字）'
    else:
        first_form = '首行为展开式陈述（超过 60 字，含导航或装饰文本）'
    notes = [
        f'页面形态：{page_shape}',
        f'正文规模：{len(text)} 字符、{len(lines)} 个非空文本行',
        f'首行形态：{first_form}',
        f'结构密度：{headings} 行标题、{bullets} 行条目、{tables} 行表格/表格残片',
        f'数字密度：{numbers} 行含数字或日期（占比约 {round(numbers * 100 / len(lines))}%）',
        '只登记结构与节奏描述，不含原文、标题措辞或图片',
        '事实细节需回到来源页面逐字核验',
    ]
    return notes[:8]


def _load_collection(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict) or value.get('schema') != COLLECTION_SCHEMA:
        raise ValueError(f'collection schema 不支持：{path}')
    sources = value.get('sources')
    if not isinstance(sources, list) or not sources:
        raise ValueError('collection.sources 必须是非空数组')
    return value


def _load_evidence(evidence_dir: Path, source: dict[str, Any]) -> dict[str, Any]:
    key = str(source.get('key') or '')
    if not key:
        raise ValueError('collection.sources[] 缺少 key')
    path = evidence_dir / f'{key}.json'
    if not path.is_file():
        raise ValueError(f'缺少证据文件：{path}')
    record = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(record, dict) or not isinstance(record.get('text'), str):
        raise ValueError(f'证据结构非法：{path}')  # noqa: TRY004
    body = record['text']
    if not body.strip():
        raise ValueError(f'证据正文为空：{path}')
    actual = _sha256(body)
    if actual != str(source.get('text_sha256') or record.get('text_sha256') or ''):
        raise ValueError(f'{key} 的正文 SHA-256 与采集记录不一致，拒绝登记')
    if _canonical_url(str(record.get('url') or '')) != _canonical_url(str(source.get('url') or '')):
        raise ValueError(f'{key} 的 URL 与采集记录不一致')
    return record


# --------------------------------------------------------------------------- 构建
def build_library(collection_path: str | Path, *,
                  evidence_dir: str | Path | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """返回 (已校验的 library, 构建审计)；任何不一致都直接抛错，不写半成品。"""
    collection_path = Path(collection_path)
    collection = _load_collection(collection_path)
    evidence_root = Path(evidence_dir) if evidence_dir is not None else collection_path.parent / 'raw'
    sources: list[dict[str, Any]] = []
    bodies: dict[str, str] = {}
    audit: dict[str, Any] = {'sources': [], 'max_verbatim_run': 0}
    for index, source in enumerate(collection['sources']):
        label = f'sources[{index}]'
        if not isinstance(source, dict):
            raise ValueError(f'{label} 必须是对象')  # noqa: TRY004
        if source.get('status') != 'ok':
            continue
        evidence = _load_evidence(evidence_root, source)
        body = evidence['text']
        key = str(source['key'])
        ref_id = 'official_' + _safe_id(key)
        source_type = (str(source.get('library_source_type') or '')
                       or SOURCE_TYPE_MAP.get(str(source.get('source_type') or '')))
        if source_type not in ('official_article', 'official_activity', 'official_brand',
                               'official_guideline'):
            raise ValueError(f'{label}.source_type 无法映射到参考库来源类型')
        observed_at = str(source.get('fetched_at') or evidence.get('fetched_at') or '')
        if not observed_at:
            raise ValueError(f'{label} 缺少抓取时间')
        source_account = str(source.get('source_account') or '').strip()
        if not source_account:
            raise ValueError(f'{label} 缺少来源账号/站点说明')
        provenance = {
            'page_version': 'sha256:' + _sha256(_normalize_ws(body)),
            'capture_id': _safe_id(f"capture_{key}_{_sha256(body)[:12]}"),
            'body_sha256': _sha256(body),
            'collected_at': observed_at,
            'collection_method': 'public_http_observation',
            'verified': False,
            'source_account': source_account,
        }
        record = {
            'ref_id': ref_id,
            'source_type': source_type,
            'title': str(source.get('title') or '').strip(),
            'url': _canonical_url(str(source['url'])),
            'observed_at': observed_at,
            'rights_status': SELF_COLLECTED_RIGHTS,
            'structure_notes': _structure_notes(body, str(source.get('page_shape') or '公开官方页面')),
            'usage_boundary': BOUNDARY,
            'provenance': provenance,
        }
        sources.append(record)
        bodies[ref_id] = body
        audit['sources'].append({
            'ref_id': ref_id,
            'key': key,
            'url': record['url'],
            'observed_at': observed_at,
            'digest_prefix': provenance['body_sha256'][:12],
            'chars': len(body),
            'kbs': list(source.get('kbs') or []),
            'page_shape': str(source.get('page_shape') or ''),
        })
    if not sources:
        raise ValueError('没有任何成功抓取的官方来源，拒绝构建空参考库')

    by_key = {item['key']: item['ref_id'] for item in audit['sources']}
    patterns: list[dict[str, Any]] = []
    for definition in PATTERN_DEFINITIONS:
        refs = [by_key[key] for key in definition['keys'] if key in by_key]
        if not refs:
            continue
        patterns.append({
            'id': definition['id'],
            'name': definition['name'],
            'source_refs': refs,
            'structure': definition['structure'],
            'rhythm': definition['rhythm'],
            'apply_keywords': list(definition['apply_keywords']),
            'do_not_copy': list(definition['do_not_copy']),
        })
    if not patterns:
        raise ValueError('没有任何模式可登记，拒绝构建参考库')

    library = {
        'schema': OFFICIAL_REFERENCE_SCHEMA,
        'status': 'active_self_collected',
        'generated_at': now_iso(),
        'note': ('自采集公开官方页面参考库：来源溯源自 docs_local 采集证据，仅参考结构与节奏；'
                 '不声称版权授权，不含原文/图片，事实需独立核验。'),
        'sources': sources,
        'patterns': patterns,
    }
    validated = validate_official_library(library)
    audit['patterns'] = [{'id': pattern['id'], 'source_refs': list(pattern['source_refs'])}
                         for pattern in validated['patterns']]
    audit['summary'] = official_library_summary(validated)
    audit['bodies'] = bodies
    return validated, audit


def _titles(library: dict[str, Any]) -> list[str]:
    return [str(source.get('title') or '') for source in library.get('sources') or []]


def _scrub_titles(text: str, titles: Iterable[str]) -> str:
    """标题是契约允许登记的元数据，查重时从叙述文本里剔除，避免误报。"""
    value = str(text)
    for title in titles:
        if title:
            value = value.replace(title, '')
    return value


def verbatim_run(text: str, bodies: dict[str, str], titles: Iterable[str] = ()) -> int:
    """单段文本相对全部来源正文的最长连续重合字数。"""
    scrubbed = _scrub_titles(text, titles)
    worst = 0
    for body in bodies.values():
        worst = max(worst, longest_shared_run(scrubbed, body))
    return worst


def _narrative_texts(library: dict[str, Any]) -> list[tuple[str, str]]:
    """只取叙述字段做查重：标题/URL/哈希/时间等元数据不参与（契约允许登记）。"""
    texts: list[tuple[str, str]] = [('note', str(library.get('note') or ''))]
    for index, source in enumerate(library.get('sources') or []):
        for item_index, note in enumerate(source.get('structure_notes') or []):
            texts.append((f'sources[{index}].structure_notes[{item_index}]', str(note)))
        texts.append((f'sources[{index}].usage_boundary', str(source.get('usage_boundary') or '')))
    for index, pattern in enumerate(library.get('patterns') or []):
        for field in ('name', 'structure', 'rhythm'):
            texts.append((f'patterns[{index}].{field}', str(pattern.get(field) or '')))
        for field in ('apply_keywords', 'do_not_copy'):
            for item_index, item in enumerate(pattern.get(field) or []):
                texts.append((f'patterns[{index}].{field}[{item_index}]', str(item)))
    return texts


def assert_no_verbatim_copy(library: dict[str, Any], bodies: dict[str, str], *,
                            limit: int = MAX_VERBATIM_RUN) -> int:
    """对库内叙述字段做机械查重；返回最长连续重合字数（超标即抛错）。

    ``title`` / ``url`` / 哈希 / 时间是契约允许登记的元数据，不参与查重；
    ``structure_notes`` / ``rhythm`` / ``note`` 等叙述文本必须低于上限。
    """
    titles = _titles(library)
    worst = 0
    worst_path = ''
    for path, text in _narrative_texts(library):
        run = verbatim_run(text, bodies, titles)
        if run > worst:
            worst, worst_path = run, path
    if worst > limit:
        raise ValueError(
            f'参考库文本与来源正文最长连续重合 {worst} 字（上限 {limit}，字段 {worst_path}），疑似复制原文')
    return worst


def render_report(library: dict[str, Any], audit: dict[str, Any],
                  collection: dict[str, Any], max_run: int) -> str:
    summary = audit['summary']
    lines = [
        '# 官方内容参考库（自采集公开页面）构建报告',
        '',
        f'- 生成时间：`{library["generated_at"]}`',
        f'- 状态：`{library["status"]}`（自采集公开页面路径，**不构成版权授权**）',
        f'- 来源：**{len(library["sources"])}** 个；结构模式：**{len(library["patterns"])}** 个',
        f'- 机械查重：库内文本与来源正文最长连续重合 **{max_run}** 字（上限 {MAX_VERBATIM_RUN}）',
        '- 内容边界：不含原文、摘要、标题措辞、图片；只登记 URL、抓取时间、正文 SHA-256 与结构描述',
        '',
        '## 1. 来源清单',
        '',
        '| # | ref_id | 来源类型 | 标题（元数据） | URL | 抓取时间 | 正文 SHA-256（前 12） |',
        '| --- | --- | --- | --- | --- | --- | --- |',
    ]
    for index, item in enumerate(audit['sources'], start=1):
        title = str(library['sources'][index - 1]['title']).replace('|', '／')
        lines.append(
            f"| {index} | `{item['ref_id']}` | {library['sources'][index - 1]['source_type']} | "
            f"{title} | <{item['url']}> | {item['observed_at']} | `{item['digest_prefix']}` |")
    lines += [
        '',
        '> 标题与 URL 只作来源元数据登记；结构/节奏描述见下一节，正文不入库。',
        '',
        '## 2. 结构模式',
        '',
        '| id | 名称 | 引用来源数 | 适用关键词 |',
        '| --- | --- | --- | --- |',
    ]
    for pattern in library['patterns']:
        lines.append(
            f"| `{pattern['id']}` | {pattern['name']} | {len(pattern['source_refs'])} | "
            f"{'、'.join(pattern['apply_keywords'][:5])} |")
    lines += [
        '',
        '每个模式的 `structure` / `rhythm` 是结构与节奏描述，`do_not_copy` 明确禁止复制的部分：',
        '',
    ]
    for pattern in library['patterns']:
        lines.append(f"- **{pattern['name']}**（`{pattern['id']}`）：{pattern['structure']}")
        lines.append(f"  - 节奏：{pattern['rhythm']}")
        lines.append(f"  - 不得复制：{'、'.join(pattern['do_not_copy'])}")
    lines += [
        '',
        '## 3. 校验结果',
        '',
        f"- `validate_official_library`：通过（schema `{library['schema']}`）",
        f"- 自采集来源：{summary['self_collected_sources']}；授权来源：{summary['authorized_sources']}",
        (f"- 只允许结构边界：{summary['structure_only_boundary']}；"
         f"允许原文字段：{summary['raw_content_fields_allowed']}"),
        f"- 机械查重上限：{MAX_VERBATIM_RUN} 字；实测最长重合：{max_run} 字",
        '- 每条来源 `provenance.verified=false`：机械采集不等于事实核验',
        '',
        '## 4. 失败与未采用的候选',
        '',
    ]
    failures = collection.get('failures') or []
    probes = [item for item in (collection.get('probe_candidates') or [])
              if item.get('status') != 'ok']
    if failures or probes:
        lines.append('| URL | 原因 |')
        lines.append('| --- | --- |')
        for item in failures:
            lines.append(f"| <{item.get('url', '')}> | 采集失败：{item.get('reason', '')} |")
        for item in probes:
            lines.append(f"| <{item.get('url', '')}> | 候选页采集失败：{item.get('error', '')} |")
    else:
        lines.append('本轮没有采集失败。')
    lines += ['', '已否决候选（不抓取或不采用）：', '']
    for item in collection.get('rejected_candidates') or []:
        lines.append(f"- <{item.get('url', '')}>：{item.get('reason', '')}")
    lines += [
        '',
        '## 5. 版权与使用边界',
        '',
        '1. **公开可见 ≠ 转载许可**：自采集公开页面只支持结构与节奏参考，不产生复制、转载或商用授权；',
        '2. 不入库任何原文、摘要、标题措辞、图片或数据表；事实细节必须回到来源页面核验；',
        '3. 机械查重只能证明「没有长段照抄」，**不能证明语义上没有改写式抄袭**，成稿前仍需人工复核；',
        '4. 页面内容与结构会随平台改版变化，`observed_at` 之后必须重新采集；',
        '5. 生成内容不得声称来自官方或经官方认可。',
        '',
        '## 6. 复现',
        '',
        '```powershell',
        'python -X utf8 scripts/collect_v4_knowledge_v2.py --offline   # 复用 docs_local 证据',
        'python -X utf8 scripts/build_official_reference_library.py \\',
        '  --collection docs_local/evaluations/v4.25-kb07-10-20261204/collection.json \\',
        '  --out docs_local/official-reference-library --force',
        '```',
        '',
    ]
    return '\n'.join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='构建自采集官方内容参考库（仅结构）')
    parser.add_argument('--collection', default=DEFAULT_COLLECTION, help='采集审计 collection.json')
    parser.add_argument('--evidence-dir', default='', help='证据目录（默认 collection 同目录的 raw/）')
    parser.add_argument('--out', default=DEFAULT_OUT, help='输出目录（library.json + report.md）')
    parser.add_argument('--force', action='store_true', help='允许覆盖已存在的输出')
    args = parser.parse_args(argv)

    collection_path = Path(args.collection)
    if not collection_path.is_absolute():
        collection_path = ROOT / collection_path
    evidence_dir = None
    if args.evidence_dir:
        evidence_dir = Path(args.evidence_dir)
        if not evidence_dir.is_absolute():
            evidence_dir = ROOT / evidence_dir
    out_dir = Path(args.out)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir

    try:
        library, audit = build_library(collection_path, evidence_dir=evidence_dir)
        max_run = assert_no_verbatim_copy(library, audit['bodies'])
        collection = _load_collection(collection_path)
        report = render_report(library, audit, collection, max_run)
        scrubbed = _URL_RE.sub('', report)
        for token in _titles(library):
            if token:
                scrubbed = scrubbed.replace(token, '')
        worst_report = verbatim_run(scrubbed, audit['bodies'])
        if worst_report > MAX_VERBATIM_RUN:
            raise ValueError(f'报告与来源正文最长连续重合 {worst_report} 字，疑似复制原文')
        library_path = out_dir / 'library.json'
        report_path = out_dir / 'report.md'
        with output_lock(out_dir):
            if (library_path.exists() or report_path.exists()) and not args.force:
                raise ValueError(f'输出已存在，未覆盖（加 --force）：{out_dir}')
            atomic_write_json(library_path, library)
            atomic_write_text(report_path, report)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as error:
        print(f'官方参考库构建失败：{error}', file=sys.stderr)
        return 2
    print(json.dumps({
        'library': str(library_path),
        'report': str(report_path),
        'status': library['status'],
        'sources': len(library['sources']),
        'patterns': len(library['patterns']),
        'max_verbatim_run': max_run,
        'summary': audit['summary'],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
