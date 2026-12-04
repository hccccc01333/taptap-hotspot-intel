"""V4.06 DeepSeek 真实能力审计：把「能不能用、哪些边界会失败、失败长什么样」量化。

用法::

    # 真实调用（联网，约 12 次请求，费用见 BILLING_NOTE）
    python -X utf8 scripts/deepseek_capability_audit.py \
        --out docs_local/evaluations/v4.06-deepseek-audit-20261204

    # 离线跑通整条管线（固定假数据，0 次网络请求）
    python -X utf8 scripts/deepseek_capability_audit.py --dry-run --out /tmp/audit

    # 只跑前 N 个检查项
    python -X utf8 scripts/deepseek_capability_audit.py --limit 3

设计约束（对齐 ``docs/V4-Provider接入清单.md``）：

1. **只做一次**：每项检查最多一次调用，脚本里没有任何重试；失败原样记录；
2. **调用预算**：``MAX_NETWORK_CALLS = 40``，超出后剩余网络检查记为 ``skipped``，
   不会为了凑数反复打接口；
3. **凭证不落盘**：只从 :class:`DeepSeekProvider` 读取（环境变量 / Windows 注册表），
   写入 results 前统一过 :func:`redact`，请求摘要不含 Authorization；
4. **审计 ≠ 压测**：一次运行只证明「该时刻、该网络、该凭证」的链路行为，
   不能推断稳定性或线上成功率，报告里必须写明。

输出（写入 ``--out``）::

    results.json   # 逐项记录：capability/请求摘要/status/error/elapsed_ms/chars/cost/retries
    summary.json   # 成功率、延迟、字符数、计费口径与总估算
    report.md      # 人类可读表格
    ocr_sample.png # OCR 检查用的合成中英文图片（证据）

退出码：``0`` 全部符合预期；``2`` 有检查偏离预期（已原样记录）；``3`` 凭证缺失。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from acquisition.providers import deepseek as ds  # noqa: E402
from acquisition.providers.base import ProviderResult, failed  # noqa: E402
from acquisition.providers.deepseek import DeepSeekProvider  # noqa: E402
from context.file_io import atomic_write_json  # noqa: E402

TZ = timezone(timedelta(hours=8))
SCHEMA = 'v4.06-deepseek-capability-audit-v1'
EVALUATION_ROOT = 'docs_local/evaluations'
OUT_PREFIX = 'v4.06-deepseek-audit-'

#: Search / Fetch 各 5 元 / 1000 次成功请求。
SEARCH_PRICE_YUAN = 5.0 / 1000
FETCH_PRICE_YUAN = 5.0 / 1000
#: OCR 1.5 元 / 1000 页。
OCR_PRICE_YUAN_PER_PAGE = 1.5 / 1000
BILLING_NOTE = ('Search / Fetch 按成功请求各 5 元 / 1000 次；OCR 按识别成功页 1.5 元 / 1000 页；'
                '失败、无结果、超时不计费。')

#: 单次审计的真实网络调用硬上限（本表实际约 12 次）。
MAX_NETWORK_CALLS = 40

#: 本地拒绝用的超长 query（provider 上限 128 字符）。
LONG_QUERY = '明' * (ds.MAX_QUERY_CHARS + 1)

#: 合成 OCR 图片里写的三行文字（中英文混排）。
OCR_SAMPLE_LINES = ('明日方舟 预约 Teaser 预告',
                    'TapTap 官方运营手册 2026-12-04',
                    'capability audit: search fetch ocr')
OCR_SAMPLE_SIZE = (960, 360)
CJK_FONT_CANDIDATES = ('C:/Windows/Fonts/msyh.ttc', 'C:/Windows/Fonts/simsun.ttc',
                       'C:/Windows/Fonts/simhei.ttf',
                       '/System/Library/Fonts/PingFang.ttc',
                       '/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc')

_SECRET_PATTERNS = (
    re.compile(r'Bearer\s+[A-Za-z0-9._\-]+', re.IGNORECASE),
    re.compile(r'\bsk-[A-Za-z0-9._\-]{8,}'),
)

#: poster 签名与 provider 一致：URL、请求头、请求体、超时 → (状态码, 响应文本)。
Poster = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, str]]
OcrPoster = Callable[
    [str, dict[str, str], dict[str, str], dict[str, tuple[str, bytes, str]], float],
    tuple[int, str]]


@dataclass(frozen=True)
class AuditCheck:
    """一条审计项。``kind`` 决定怎么调 provider，``capability`` 决定统计归类。"""

    id: str
    capability: str
    kind: str
    title: str
    expectation: str
    request: dict[str, Any] = field(default_factory=dict)
    local_only: bool = False
    note: str = ''


AUDIT_CHECKS: tuple[AuditCheck, ...] = (
    AuditCheck(id='search_basic', capability='search', kind='search',
               title='普通查询（count=5）', expectation='ok',
               request={'query': '明日方舟 新活动', 'count': 5},),
    AuditCheck(id='search_count_1', capability='search', kind='search',
               title='count=1', expectation='ok',
               request={'query': '明日方舟 新活动', 'count': 1},),
    AuditCheck(id='search_count_50', capability='search', kind='search',
               title='count=50（上限）', expectation='ok',
               request={'query': '明日方舟 预约 Teaser', 'count': ds.MAX_COUNT},),
    AuditCheck(id='search_need_content', capability='search', kind='search',
               title='need_content=True', expectation='ok',
               request={'query': '明日方舟 新活动 公告', 'count': 3,
                        'need_content': True},),
    AuditCheck(id='search_site_operator', capability='search', kind='search',
               title='site: 操作符', expectation='ok',
               request={'query': 'site:developer.taptap.cn 预约'},),
    AuditCheck(id='search_blank', capability='search', kind='search',
               title='空白 query（本地拒绝）', expectation='failed',
               request={'query': '   '}, local_only=True,
               note='本地校验拒绝，不应发出请求',),
    AuditCheck(id='search_too_long', capability='search', kind='search',
               title='超长 query（本地拒绝）', expectation='failed',
               request={'query': LONG_QUERY}, local_only=True,
               note=f'本地校验拒绝（>{ds.MAX_QUERY_CHARS} 字符），不应发出请求',),
    AuditCheck(id='fetch_official', capability='fetch', kind='fetch',
               title='官方运营手册页', expectation='ok',
               request={'url': 'https://developer.taptap.cn/docs/store/operation/'
                               'teaser/reserve-handbook/'},),
    AuditCheck(id='fetch_taptap_moment', capability='fetch', kind='fetch',
               title='TapTap 动态页', expectation='ok',
               request={'url': 'https://www.taptap.cn/moment/874061760888309193'},),
    AuditCheck(id='fetch_third_party', capability='fetch', kind='fetch',
               title='第三方新闻页', expectation='ok',
               request={'url': 'https://www.3dmgame.com/news/202610/3956940.html'},),
    AuditCheck(id='fetch_404', capability='fetch', kind='fetch',
               title='明确不存在的 URL（404 映射）', expectation='failed',
               request={'url': 'https://www.python.org/does-not-exist-20261204/'},
               note='预期 HTTP 404；用稳定返回 404 的对照站，避免软 404 混淆映射',),
    AuditCheck(id='fetch_image', capability='fetch', kind='fetch',
               title='图片 URL（无正文）', expectation='failed',
               request={'url': 'https://www.python.org/static/img/python-logo.png'},
               note='图片不可提取正文；预期 failed 或空正文失败',),
    AuditCheck(id='ocr_synthetic', capability='ocr', kind='ocr',
               title='合成中英文 PNG（text_recognition）', expectation='ok',
               request={'purpose': 'text_recognition', 'image': 'ocr_sample.png'},),
    AuditCheck(id='auth_invalid_key', capability='search', kind='auth',
               title='无效 API Key（401 映射）', expectation='failed',
               request={'query': '鉴权失败探针', 'count': 1},
               note='api_key=invalid-key；鉴权失败请求不计费',),
)


# --------------------------------------------------------------------------- 纯函数
def redact(text: Any) -> str:
    """抹掉可能混进错误文本的凭证片段（Bearer / sk-）。"""
    value = str(text or '')
    for pattern in _SECRET_PATTERNS:
        value = pattern.sub('[redacted]', value)
    return value


def local_query_problem(query: Any) -> str:
    """本地查询校验；返回空串表示可发请求，否则返回拒绝原因（与 provider 一致）。"""
    if not isinstance(query, str):
        return 'query 必须是字符串'
    if not query.strip():
        return 'query 不能为空白'
    if len(query) > ds.MAX_QUERY_CHARS:
        return f'query 超过 {ds.MAX_QUERY_CHARS} 个字符'
    return ''


def estimated_network_calls(checks: Sequence[AuditCheck] = AUDIT_CHECKS) -> int:
    """按检查表估算真实网络调用次数（本地拒绝项为 0）。"""
    return sum(0 if check.local_only else 1 for check in checks)


def billing_for(capability: str, status: str, cost: dict[str, Any] | None) -> dict[str, Any]:
    """按计费口径算单条检查的费用；失败、无结果、跳过都记 0。"""
    cost = dict(cost or {})
    if status != 'ok':
        return {'billed_units': 0, 'unit': 'none', 'yuan': 0.0}
    if capability == 'search':
        units = int(cost.get('billed_requests', 0) or 0)
        return {'billed_units': units, 'unit': 'successful_requests',
                'yuan': round(units * SEARCH_PRICE_YUAN, 6)}
    if capability == 'fetch':
        return {'billed_units': 1, 'unit': 'successful_requests',
                'yuan': round(FETCH_PRICE_YUAN, 6)}
    if capability == 'ocr':
        pages = int(cost.get('pages', 0) or 0)
        return {'billed_units': pages, 'unit': 'pages',
                'yuan': round(pages * OCR_PRICE_YUAN_PER_PAGE, 6)}
    return {'billed_units': 0, 'unit': 'none', 'yuan': 0.0}


def public_request(check: AuditCheck) -> dict[str, Any]:
    """可写入结果文件的请求摘要：不含 Header / 凭证；超长 query 只留预览与长度。"""
    request = {key: value for key, value in check.request.items() if key != 'image'}
    if check.kind == 'ocr':
        request['image'] = str(check.request.get('image', 'ocr_sample.png'))
    query = request.get('query')
    if isinstance(query, str) and len(query) > 40:
        request.pop('query')
        request['query_preview'] = query[:24] + '…'
        request['query_chars'] = len(query)
    return request


def request_summary(check: AuditCheck) -> str:
    """报告表格里的一行请求摘要。"""
    request = check.request
    if check.kind in ('search', 'auth'):
        query = str(request.get('query', ''))
        if not query.strip():
            shown = '<空白>'
        else:
            shown = query if len(query) <= 24 else query[:24] + '…'
        parts = [f'query={shown}', f'count={request.get("count", 5)}']
        if request.get('need_content'):
            parts.append('need_content=True')
        if check.kind == 'auth':
            parts.append('api_key=invalid-key')
        return 'search(' + ', '.join(parts) + ')'
    if check.kind == 'fetch':
        return 'fetch(url=' + str(request.get('url', ''))[:70] + ')'
    if check.kind == 'ocr':
        return (f"ocr(purpose={request.get('purpose', 'text_recognition')}, "
                f"image={request.get('image', '')})")
    return str(request)


def matches_expectation(check: AuditCheck, status: str, requests_sent: int) -> bool:
    """预期一致性：状态要对上；本地拒绝项还要求确实没发出请求。"""
    if status == 'skipped':
        return False
    if status != check.expectation:
        return False
    if check.local_only and requests_sent != 0:
        return False
    return True


def build_record(check: AuditCheck, result: ProviderResult, *, elapsed_ms: float,
                 requests_sent: int, http_status: int | None,
                 retries: int = 0) -> dict[str, Any]:
    """把一次 provider 结果收敛成审计记录（凭证、Header 一律不进来）。"""
    cost = dict(result.cost or {})
    if check.capability == 'search':
        items = len(result.items or ())
    else:
        items = 0
    chars = int(cost.get('chars', 0) or 0)
    if not chars:
        chars = len(result.text or '')
    status = result.status
    return {
        'id': check.id,
        'capability': check.capability,
        'kind': check.kind,
        'title': check.title,
        'request': public_request(check),
        'expectation': check.expectation,
        'local_only': check.local_only,
        'status': status,
        'http_status': http_status,
        'error': redact(result.error)[:500],
        'elapsed_ms': int(round(elapsed_ms)),
        'chars': chars,
        'items': items,
        'pages': int(cost.get('pages', 0) or 0),
        'cost': billing_for(check.capability, status, cost),
        'requests_sent': int(requests_sent),
        'retries': int(retries),
        'matched_expectation': matches_expectation(check, status, requests_sent),
        'note': check.note,
    }


def build_skipped_record(check: AuditCheck, reason: str) -> dict[str, Any]:
    """预算用尽或依赖缺失时记录 skipped，绝不补发请求。"""
    return {
        'id': check.id, 'capability': check.capability, 'kind': check.kind,
        'title': check.title, 'request': public_request(check),
        'expectation': check.expectation, 'local_only': check.local_only,
        'status': 'skipped', 'http_status': None, 'error': redact(reason)[:500],
        'elapsed_ms': 0, 'chars': 0, 'items': 0, 'pages': 0,
        'cost': {'billed_units': 0, 'unit': 'none', 'yuan': 0.0},
        'requests_sent': 0, 'retries': 0, 'matched_expectation': False,
        'note': check.note,
    }


def _percentile(values: Sequence[int], fraction: float) -> int:
    ordered = sorted(int(value) for value in values)
    if not ordered:
        return 0
    index = int((len(ordered) - 1) * fraction + 0.5)
    return ordered[max(0, min(len(ordered) - 1, index))]


def _latency(values: Sequence[int]) -> dict[str, Any]:
    values = [int(value) for value in values]
    if not values:
        return {'samples': 0, 'mean_ms': 0.0, 'p50_ms': 0, 'max_ms': 0, 'min_ms': 0}
    return {'samples': len(values),
            'mean_ms': round(sum(values) / len(values), 1),
            'p50_ms': _percentile(values, 0.5),
            'max_ms': max(values), 'min_ms': min(values)}


def _yuan(record: dict[str, Any]) -> float:
    return float((record.get('cost') or {}).get('yuan', 0.0) or 0.0)


def summarize(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """汇总成功率、延迟、字符数、调用次数与费用（纯函数，不做 IO）。"""
    rows = list(records)
    attempted = [r for r in rows
                 if r.get('status') in ('ok', 'failed', 'unavailable')]
    ok = [r for r in rows if r.get('status') == 'ok']
    failed_rows = [r for r in rows if r.get('status') == 'failed']
    unavailable = [r for r in rows if r.get('status') == 'unavailable']
    skipped = [r for r in rows if r.get('status') == 'skipped']
    expected_ok = [r for r in attempted if r.get('expectation') == 'ok']
    expected_ok_passed = [r for r in expected_ok if r.get('status') == 'ok']
    matched = [r for r in rows if r.get('matched_expectation')]
    by_capability: dict[str, dict[str, Any]] = {}
    for capability in ('search', 'fetch', 'ocr'):
        subset = [r for r in rows if r.get('capability') == capability]
        subset_attempted = [r for r in subset
                            if r.get('status') in ('ok', 'failed', 'unavailable')]
        by_capability[capability] = {
            'checks': len(subset),
            'ok': len([r for r in subset if r.get('status') == 'ok']),
            'failed': len([r for r in subset if r.get('status') == 'failed']),
            'requests_sent': sum(int(r.get('requests_sent', 0) or 0) for r in subset),
            'chars': sum(int(r.get('chars', 0) or 0) for r in subset),
            'latency_ms': _latency([int(r.get('elapsed_ms', 0) or 0)
                                    for r in subset_attempted]),
            'cost_yuan': round(sum(_yuan(r) for r in subset), 6),
        }
    total_requests = sum(int(r.get('requests_sent', 0) or 0) for r in rows)
    return {
        'checks': len(rows),
        'attempted': len(attempted),
        'ok': len(ok),
        'failed': len(failed_rows),
        'unavailable': len(unavailable),
        'skipped': len(skipped),
        # 本次检查中 status=ok 的比例；不是线上成功率。
        'success_rate': round(len(ok) / len(attempted), 4) if attempted else 0.0,
        # 只统计「预期 ok」的项，更接近可用性判断。
        'expected_ok': len(expected_ok),
        'expected_ok_passed': len(expected_ok_passed),
        'expected_ok_rate': (round(len(expected_ok_passed) / len(expected_ok), 4)
                             if expected_ok else 0.0),
        'contract_matched': len(matched),
        'contract_match_rate': round(len(matched) / len(rows), 4) if rows else 0.0,
        'requests_sent': total_requests,
        'network_calls': total_requests,
        'retries': sum(int(r.get('retries', 0) or 0) for r in rows),
        'chars': sum(int(r.get('chars', 0) or 0) for r in rows),
        'latency_ms': _latency([int(r.get('elapsed_ms', 0) or 0)
                                for r in attempted]),
        'cost': {
            'search_yuan': by_capability['search']['cost_yuan'],
            'fetch_yuan': by_capability['fetch']['cost_yuan'],
            'ocr_yuan': by_capability['ocr']['cost_yuan'],
            'total_yuan': round(sum(_yuan(r) for r in rows), 6),
            'billed_requests': sum(int((r.get('cost') or {}).get('billed_units', 0) or 0)
                                   for r in rows
                                   if r.get('capability') in ('search', 'fetch')),
            'billed_pages': sum(int((r.get('cost') or {}).get('billed_units', 0) or 0)
                                for r in rows if r.get('capability') == 'ocr'),
            'formula': BILLING_NOTE,
        },
        'by_capability': by_capability,
    }


def _cell(value: Any, limit: int = 90) -> str:
    text = ' '.join(redact(value).split())
    if len(text) > limit:
        text = text[:limit - 1] + '…'
    return text.replace('|', '\\|')


def render_report(records: Sequence[dict[str, Any]],
                  summary: dict[str, Any]) -> str:
    """渲染 report.md；只写本次实测，不写推断。"""
    rows = list(records)
    dry_run = bool(summary.get('dry_run'))
    mode = ('dry-run（固定假数据，未联网）' if dry_run
            else '真实调用（api.deepseek.com）')
    if dry_run:
        calls_line = (f"- 网络调用：0 次真实网络（dry-run）；管线请求 "
                      f"{summary.get('requests_sent', 0)} 次由固定假 poster 应答；"
                      f"重试：{summary.get('retries', 0)} 次")
    else:
        calls_line = (f"- 网络调用：{summary.get('network_calls', 0)} 次"
                      f"（预算上限 {summary.get('max_network_calls', MAX_NETWORK_CALLS)}）；"
                      f"重试：{summary.get('retries', 0)} 次")
    lines = [
        '# V4.06 DeepSeek 能力审计报告',
        '',
        f"- 运行时间：{summary.get('generated_at', '')}",
        f"- 模式：{mode}",
        f"- 检查项：{summary.get('executed_checks', len(rows))} / "
        f"{summary.get('planned_checks', len(AUDIT_CHECKS))}",
        calls_line,
        f"- 成功：{summary.get('ok', 0)}，失败：{summary.get('failed', 0)}，"
        f"跳过：{summary.get('skipped', 0)}；"
        f"success_rate（status=ok / 已尝试）= {float(summary.get('success_rate', 0.0)):.1%}",
        f"- 预期 ok 的检查通过：{summary.get('expected_ok_passed', 0)} / "
        f"{summary.get('expected_ok', 0)}"
        f"（{float(summary.get('expected_ok_rate', 0.0)):.1%}）；"
        f"预期一致性：{summary.get('contract_matched', 0)} / {len(rows)}"
        f"（{float(summary.get('contract_match_rate', 0.0)):.1%}）",
        f"- 估算费用：{float((summary.get('cost') or {}).get('total_yuan', 0.0)):.4f} 元"
        f"（{BILLING_NOTE}）",
        '',
    ]
    if dry_run:
        lines += ['> 本报告为 dry-run：所有响应来自固定假数据，只能验证管线，'
                  '不能作为能力结论。', '']

    lines += ['## 1. 逐项结果', '',
              '| # | 检查项 | 能力 | 请求摘要 | status | HTTP | 耗时 ms | 字符 | '
              '候选 | 页 | 请求 | 重试 | 计费(元) | 预期/符合 |',
              '| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |']
    for index, row in enumerate(rows, 1):
        http = '' if row.get('http_status') is None else str(row.get('http_status'))
        verdict = ('符合' if row.get('matched_expectation') else '偏离')
        lines.append(
            f"| {index} | `{row.get('id', '')}` | {row.get('capability', '')} | "
            f"{_cell(request_summary_of(row))} | {row.get('status', '')} | {http} | "
            f"{row.get('elapsed_ms', 0)} | {row.get('chars', 0)} | "
            f"{row.get('items', 0)} | {row.get('pages', 0)} | "
            f"{row.get('requests_sent', 0)} | {row.get('retries', 0)} | "
            f"{float((row.get('cost') or {}).get('yuan', 0.0)):.4f} | "
            f"{row.get('expectation', '')} / {verdict} |")
    lines.append('')

    lines += ['## 2. 按能力汇总', '',
              '| 能力 | 检查 | 成功 | 失败 | 请求 | 字符 | 平均耗时 ms | 中位耗时 ms | '
              '最大耗时 ms | 计费(元) |',
              '| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |']
    for capability in ('search', 'fetch', 'ocr'):
        item = (summary.get('by_capability') or {}).get(capability) or {}
        latency = item.get('latency_ms') or {}
        lines.append(
            f"| {capability} | {item.get('checks', 0)} | {item.get('ok', 0)} | "
            f"{item.get('failed', 0)} | {item.get('requests_sent', 0)} | "
            f"{item.get('chars', 0)} | {latency.get('mean_ms', 0)} | "
            f"{latency.get('p50_ms', 0)} | {latency.get('max_ms', 0)} | "
            f"{float(item.get('cost_yuan', 0.0)):.4f} |")
    lines.append('')

    boundary = [r for r in rows if r.get('status') != 'ok' or r.get('local_only')]
    lines += ['## 3. 失败与边界（原样记录，未重试）', '']
    if not boundary:
        lines += ['- 本次没有失败项。', '']
    else:
        for row in boundary:
            http = '' if row.get('http_status') is None else f"HTTP {row.get('http_status')}，"
            error = _cell(row.get('error', ''), 220) or '（无 error 文本）'
            local = '（本地拒绝，requests_sent=0）' if row.get('local_only') else ''
            lines.append(f"- `{row.get('id', '')}`（{row.get('capability', '')}，"
                         f"预期 {row.get('expectation', '')}）："
                         f"status={row.get('status', '')}，{http}"
                         f"耗时 {row.get('elapsed_ms', 0)} ms，"
                         f"请求 {row.get('requests_sent', 0)} 次{local}：{error}")
        lines.append('')

    cost = summary.get('cost') or {}
    lines += ['## 4. 计费估算', '',
              f"- 口径：{BILLING_NOTE}",
              f"- 成功计费请求：{cost.get('billed_requests', 0)} 次；"
              f"成功计费页数：{cost.get('billed_pages', 0)} 页",
              f"- Search：{float(cost.get('search_yuan', 0.0)):.4f} 元；"
              f"Fetch：{float(cost.get('fetch_yuan', 0.0)):.4f} 元；"
              f"OCR：{float(cost.get('ocr_yuan', 0.0)):.4f} 元",
              f"- 本次估算合计：{float(cost.get('total_yuan', 0.0)):.4f} 元",
              '', '## 5. 结论边界', '',
              '- 这是一次抽样审计：只证明该时刻、该网络、该凭证下链路的行为，'
              '**不代表线上稳定性，也不能把本表比例当作成功率**。',
              '- 失败与超时按发生原样记录，脚本不重试、不补调用次数。',
              '- 本机 fake-IP 只影响浏览器模式，不影响 API：脚本用 requests 直连 '
              '`api.deepseek.com`，不经过浏览器 DNS。',
              '- Search 的字符数只统计候选 `content`（`need_content=True` 才有正文）；'
              'Fetch / OCR 为正文长度。',
              '']
    return '\n'.join(lines)


def request_summary_of(row: dict[str, Any]) -> str:
    """从记录里的结构化 request 还原一行请求摘要（报告用）。"""
    request = row.get('request') or {}
    if row.get('kind') in ('search', 'auth'):
        query = str(request.get('query', request.get('query_preview', '')))
        if not query.strip():
            query = '<空白>'
        parts = [f'query={query}', f"count={request.get('count', 5)}"]
        if request.get('need_content'):
            parts.append('need_content=True')
        if request.get('query_chars'):
            parts.append(f"query_chars={request.get('query_chars')}")
        if row.get('kind') == 'auth':
            parts.append('api_key=invalid-key')
        return 'search(' + ', '.join(parts) + ')'
    if row.get('kind') == 'fetch':
        return 'fetch(url=' + str(request.get('url', '')) + ')'
    if row.get('kind') == 'ocr':
        return (f"ocr(purpose={request.get('purpose', 'text_recognition')}, "
                f"image={request.get('image', '')})")
    return str(request)


# --------------------------------------------------------------------------- 运行
class _Recorder:
    """统计 poster 层请求次数与最近一次 HTTP 状态；不读取、不记录 Authorization。"""

    def __init__(self, poster: Poster, ocr_poster: OcrPoster) -> None:
        self._poster = poster
        self._ocr_poster = ocr_poster
        self.requests_sent = 0
        self.last_status: int | None = None

    def begin(self) -> None:
        self.last_status = None

    def poster(self, url: str, headers: dict[str, str], body: dict[str, Any],
               timeout: float) -> tuple[int, str]:
        self.requests_sent += 1
        self.last_status = None
        status, text = self._poster(url, headers, body, timeout)
        self.last_status = status
        return status, text

    def ocr_poster(self, url: str, headers: dict[str, str], fields: dict[str, str],
                   files: dict[str, tuple[str, bytes, str]],
                   timeout: float) -> tuple[int, str]:
        self.requests_sent += 1
        self.last_status = None
        status, text = self._ocr_poster(url, headers, fields, files, timeout)
        self.last_status = status
        return status, text


def _load_cjk_font(size: int) -> tuple[Any, str]:
    from PIL import ImageFont

    for candidate in CJK_FONT_CANDIDATES:
        path = Path(candidate)
        if path.is_file():
            try:
                return ImageFont.truetype(str(path), size), path.name
            except OSError:
                continue
    return ImageFont.load_default(), 'default-bitmap-font'


def build_ocr_sample(path: Path) -> dict[str, Any]:
    """用 Pillow 画一张中英文混排 PNG；返回图片元信息（用于报告与证据）。"""
    from PIL import Image, ImageDraw

    path.parent.mkdir(parents=True, exist_ok=True)
    width, height = OCR_SAMPLE_SIZE
    image = Image.new('RGB', (width, height), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    font, font_name = _load_cjk_font(34)
    y = 46
    for line in OCR_SAMPLE_LINES:
        draw.text((44, y), line, fill=(20, 20, 20), font=font)
        y += 94
    image.save(path, format='PNG')
    return {'path': str(path), 'bytes': path.stat().st_size,
            'width': width, 'height': height, 'font': font_name,
            'declared_text': '\n'.join(OCR_SAMPLE_LINES)}


def _fake_search_payload(count: Any, need_content: bool) -> dict[str, Any]:
    total = max(1, min(int(count or 5), 3))
    results = []
    for index in range(total):
        results.append({
            'title': f'[dry-run] 明日方舟 候选 {index + 1}',
            'url': f'https://example.com/dry-run/{index + 1}',
            'snippet': '固定假数据，不联网',
            'summary': '固定摘要' if need_content else '',
            'content': ('固定正文，仅用于验证管线。' * 20) if need_content else '',
            'site_name': 'dry-run.example',
            'site_icon': None,
            'date': '2026-12-04',
            'authority': 2,
            'rerank_score': round(0.9 - index * 0.1, 2),
        })
    return {'results': results}


def _fake_fetch_payload(url: str) -> dict[str, Any] | None:
    if 'does-not-exist' in url:
        return None
    if url.lower().endswith(('.png', '.jpg', '.jpeg', '.gif', '.webp')):
        return {'title': 'image', 'content': ''}
    return {'title': f'[dry-run] {url}',
            'content': '固定正文：明日方舟 预约 Teaser 预告。' * 12}


def fake_poster(url: str, headers: dict[str, str], body: dict[str, Any],
                timeout: float) -> tuple[int, str]:
    """dry-run 用固定假响应；形状与真实接口一致，走真实 provider 解析路径。"""
    authorization = headers.get('Authorization', '')
    if 'invalid-key' in authorization:
        return 401, json.dumps({'error': {'code': 'invalid_api_key',
                                          'message': 'dry-run：key 无效'}},
                               ensure_ascii=False)
    if url.endswith(ds.SEARCH_PATH):
        return 200, json.dumps(_fake_search_payload(body.get('count', 5),
                                                    bool(body.get('need_content'))),
                               ensure_ascii=False)
    if url.endswith(ds.FETCH_PATH):
        payload = _fake_fetch_payload(str(body.get('url', '')))
        if payload is None:
            return 404, json.dumps({'error': {'code': 'not_found',
                                              'message': 'dry-run：页面不存在'}},
                                   ensure_ascii=False)
        return 200, json.dumps(payload, ensure_ascii=False)
    return 404, json.dumps({'error': {'code': 'unknown_endpoint',
                                      'message': url}}, ensure_ascii=False)


def fake_ocr_poster(url: str, headers: dict[str, str], fields: dict[str, str],
                    files: dict[str, tuple[str, bytes, str]],
                    timeout: float) -> tuple[int, str]:
    authorization = headers.get('Authorization', '')
    if 'invalid-key' in authorization:
        return 401, json.dumps({'error': {'code': 'invalid_api_key',
                                          'message': 'dry-run：key 无效'}},
                               ensure_ascii=False)
    payload = {
        'object': 'ocr.result',
        'purpose': fields.get('purpose', 'text_recognition'),
        'page_count': 1,
        'pages': [{'index': 0, 'text': '\n'.join(OCR_SAMPLE_LINES),
                   'finish_reason': 'stop'}],
        'usage': {'pages': 1},
    }
    return 200, json.dumps(payload, ensure_ascii=False)


def execute_check(check: AuditCheck, *, provider: DeepSeekProvider,
                  auth_provider: DeepSeekProvider, recorder: _Recorder,
                  image_path: Path) -> dict[str, Any]:
    """执行一条检查并收敛为记录；不做任何重试。"""
    before = recorder.requests_sent
    recorder.begin()
    started = time.monotonic()
    if check.kind == 'search':
        result = provider.search(str(check.request.get('query', '')),
                                 limit=int(check.request.get('count', 5)),
                                 need_content=bool(check.request.get('need_content')))
    elif check.kind == 'auth':
        result = auth_provider.search(str(check.request.get('query', '')),
                                      limit=int(check.request.get('count', 1)))
    elif check.kind == 'fetch':
        result = provider.fetch(str(check.request.get('url', '')))
    elif check.kind == 'ocr':
        result = provider.ocr(image_path,
                              purpose=str(check.request.get('purpose',
                                                            'text_recognition')))
    else:  # pragma: no cover - 检查表里不会有未知 kind
        result = failed('deepseek', check.capability, f'未知检查类型: {check.kind}')
    elapsed_ms = (time.monotonic() - started) * 1000.0
    return build_record(check, result, elapsed_ms=elapsed_ms,
                        requests_sent=recorder.requests_sent - before,
                        http_status=recorder.last_status)


def default_out_dir() -> Path:
    return (Path(EVALUATION_ROOT)
            / f'{OUT_PREFIX}{datetime.now(TZ).strftime("%Y%m%d")}')


def run_audit(*, out: Path, dry_run: bool = False, limit: int | None = None,
              progress: bool = True) -> tuple[list[dict[str, Any]],
                                              dict[str, Any]]:
    """跑一遍审计并写 results.json / summary.json / report.md。

    ``dry_run`` 时所有响应来自 :func:`fake_poster` / :func:`fake_ocr_poster`，
    请求次数仍按 poster 层统计，但 ``network_calls`` 记为 0。
    """
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    checks = list(AUDIT_CHECKS)
    if limit is not None:
        checks = checks[:max(0, int(limit))]

    if dry_run:
        recorder = _Recorder(fake_poster, fake_ocr_poster)
        provider = DeepSeekProvider(api_key='dry-run-not-a-real-key',
                                    poster=recorder.poster,
                                    ocr_poster=recorder.ocr_poster)
        auth_provider = DeepSeekProvider(api_key='invalid-key',
                                         poster=recorder.poster,
                                         ocr_poster=recorder.ocr_poster)
    else:
        probe = DeepSeekProvider()
        available, reason = probe.available()
        if not available:
            raise RuntimeError(f'凭证不可用：{reason}')
        recorder = _Recorder(ds._default_poster, ds._default_ocr_poster)
        provider = DeepSeekProvider(api_key=probe.api_key,
                                    poster=recorder.poster,
                                    ocr_poster=recorder.ocr_poster)
        auth_provider = DeepSeekProvider(api_key='invalid-key',
                                         poster=recorder.poster,
                                         ocr_poster=recorder.ocr_poster)

    image_path = out / 'ocr_sample.png'
    image_info: dict[str, Any] = {}
    ocr_error = ''
    if any(check.kind == 'ocr' for check in checks):
        try:
            image_info = build_ocr_sample(image_path)
        except Exception as exc:  # Pillow 缺失或写盘失败都不该中断其它检查
            ocr_error = f'合成 OCR 图片失败：{type(exc).__name__}: {exc}'

    records: list[dict[str, Any]] = []
    total = len(checks)
    for index, check in enumerate(checks, 1):
        if not check.local_only and recorder.requests_sent >= MAX_NETWORK_CALLS:
            record = build_skipped_record(
                check, f'网络调用预算 {MAX_NETWORK_CALLS} 次已用尽，不补发请求')
        elif check.kind == 'ocr' and ocr_error:
            record = build_skipped_record(check, ocr_error)
        else:
            record = execute_check(check, provider=provider,
                                   auth_provider=auth_provider,
                                   recorder=recorder, image_path=image_path)
        records.append(record)
        if progress:
            http = '' if record['http_status'] is None else f" HTTP {record['http_status']}"
            print(f"[{index}/{total}] {record['id']}: {record['status']}{http} | "
                  f"{record['elapsed_ms']} ms | {record['chars']} 字符 | "
                  f"请求 {record['requests_sent']}", flush=True)

    summary = summarize(records)
    generated_at = datetime.now(TZ).isoformat(timespec='seconds')
    if dry_run:
        summary['network_calls'] = 0
    summary.update({
        'schema': SCHEMA,
        'generated_at': generated_at,
        'dry_run': bool(dry_run),
        'provider': 'deepseek',
        'base_url': ds.DEFAULT_BASE_URL,
        'planned_checks': len(AUDIT_CHECKS),
        'executed_checks': len(records),
        'limited': len(records) < len(AUDIT_CHECKS),
        'max_network_calls': MAX_NETWORK_CALLS,
        'billing_note': BILLING_NOTE,
        'ocr_sample': image_info,
        'artifacts': {
            'results': 'results.json',
            'summary': 'summary.json',
            'report': 'report.md',
            'ocr_sample': 'ocr_sample.png' if image_info else '',
        },
    })

    results_payload = {
        'schema': SCHEMA,
        'generated_at': generated_at,
        'dry_run': bool(dry_run),
        'provider': 'deepseek',
        'base_url': ds.DEFAULT_BASE_URL,
        'planned_checks': len(AUDIT_CHECKS),
        'executed_checks': len(records),
        'max_network_calls': MAX_NETWORK_CALLS,
        'checks': records,
    }
    atomic_write_json(out / 'results.json', results_payload)
    atomic_write_json(out / 'summary.json', summary)
    (out / 'report.md').write_text(render_report(records, summary), encoding='utf-8')
    if progress:
        print(f"输出：{out} | 网络调用 {summary['network_calls']} 次 | "
              f"估算 {summary['cost']['total_yuan']:.4f} 元", flush=True)
    return records, summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='V4.06 DeepSeek 能力审计（真实调用；--dry-run 用固定假数据离线跑）')
    parser.add_argument('--out', default=str(default_out_dir()),
                        help='证据输出目录（默认 docs_local/evaluations/v4.06-...-日期）')
    parser.add_argument('--dry-run', action='store_true',
                        help='不联网：用固定假数据跑通整条管线')
    parser.add_argument('--limit', type=int, default=None,
                        help='只执行前 N 个检查项（按检查表顺序）')
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit <= 0:
        parser.error('--limit 必须是正整数')

    try:
        records, summary = run_audit(out=Path(args.out), dry_run=args.dry_run,
                                     limit=args.limit)
    except RuntimeError as exc:
        print(f'审计未运行：{exc}', file=sys.stderr)
        return 3

    payload = {'out': str(args.out), 'dry_run': bool(args.dry_run),
               'checks': summary['executed_checks'],
               'network_calls': summary['network_calls'],
               'retries': summary['retries'],
               'estimated_yuan': summary['cost']['total_yuan'],
               'deviations': summary['executed_checks'] - summary['contract_matched']}
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if summary['contract_matched'] == summary['executed_checks'] else 2


__all__ = ['AUDIT_CHECKS', 'AuditCheck', 'BILLING_NOTE', 'CJK_FONT_CANDIDATES',
           'MAX_NETWORK_CALLS', 'OCR_SAMPLE_LINES', 'SCHEMA', 'SEARCH_PRICE_YUAN',
           'FETCH_PRICE_YUAN', 'OCR_PRICE_YUAN_PER_PAGE', 'billing_for',
           'build_ocr_sample', 'build_record', 'build_skipped_record',
           'default_out_dir', 'estimated_network_calls', 'execute_check',
           'fake_ocr_poster', 'fake_poster', 'local_query_problem',
           'matches_expectation', 'public_request', 'redact', 'render_report',
           'request_summary', 'request_summary_of', 'run_audit', 'summarize']


if __name__ == '__main__':
    raise SystemExit(main())
