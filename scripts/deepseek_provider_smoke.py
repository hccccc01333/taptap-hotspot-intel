"""DeepSeek Search / Fetch / OCR 真实冒烟（联网，手动运行）。

用法::

    python -X utf8 scripts/deepseek_provider_smoke.py \
        --query "明日方舟 新活动" --count 3 \
        --out docs_local/evaluations/deepseek-provider-20261203 \
        [--ocr docs_local/evaluations/deepseek-provider-20261203/ocr_sample.png]

它做三件事（每一步都按实际发生记录，不挑选样本）：

1. 走真实 :class:`acquisition.providers.tool_router.ToolRouter`：搜索 → 取首个候选
   抓取 → （可选）OCR，验证路由、降级与证据契约；
2. 把原始 HTTP 响应录进 ``--out``，供离线回放测试使用（``docs_local`` 不入库）；
3. 打印本次的状态、耗时与计费口径：Search / Fetch 各 5 元 / 1000 次成功请求，
   OCR 1.5 元 / 1000 页，失败或无结果不计费。

凭证只从环境变量 / Windows 注册表读取，本脚本不打印、不写盘。
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from acquisition.providers import ProviderRegistry, ToolRouter  # noqa: E402
from acquisition.providers import deepseek as ds  # noqa: E402
from acquisition.providers.deepseek import DeepSeekProvider  # noqa: E402
from context.file_io import atomic_write_json  # noqa: E402

TZ = timezone(timedelta(hours=8))


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec='seconds')


def _capture(store: dict[str, dict[str, Any]], capability: str, url: str,
             request: dict[str, Any], status: int, text: str,
             started: float) -> None:
    try:
        response: Any = json.loads(text)
    except ValueError:
        response = text
    store[capability] = {
        'schema': 'provider-sample-v0.1', 'at': _now(), 'provider': 'deepseek',
        'capability': capability, 'endpoint': url, 'request': request,
        'http_status': status, 'elapsed_ms': int((time.monotonic() - started) * 1000),
        'response': response,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='DeepSeek Search/Fetch/OCR 真实冒烟')
    parser.add_argument('--query', default='明日方舟 新活动')
    parser.add_argument('--count', type=int, default=3)
    parser.add_argument('--ocr', default='', help='可选：待识别文件（PDF / 图片）')
    parser.add_argument('--ocr-purpose', default='text_recognition',
                        choices=ds.OCR_PURPOSES)
    parser.add_argument('--out', default='docs_local/evaluations/deepseek-provider-'
                                        + datetime.now(TZ).strftime('%Y%m%d'))
    parser.add_argument('--timeout', type=float, default=ds.DEFAULT_TIMEOUT)
    parser.add_argument('--fetch-timeout', type=float, default=ds.DEFAULT_FETCH_TIMEOUT)
    parser.add_argument('--ocr-timeout', type=float, default=ds.DEFAULT_OCR_TIMEOUT)
    args = parser.parse_args(argv)

    probe = DeepSeekProvider()
    available, reason = probe.available()
    if not available:
        print(f'不可用：{reason}', file=sys.stderr)
        return 3

    samples: dict[str, dict[str, Any]] = {}

    def poster(url, headers, body, timeout):
        started = time.monotonic()
        status, text = ds._default_poster(url, headers, body, timeout)
        capability = 'search' if url.endswith(ds.SEARCH_PATH) else 'fetch'
        _capture(samples, capability, url, body, status, text, started)
        return status, text

    def ocr_poster(url, headers, fields, files, timeout):
        started = time.monotonic()
        status, text = ds._default_ocr_poster(url, headers, fields, files, timeout)
        filename = files['file'][0]
        _capture(samples, 'ocr', url, {'purpose': fields.get('purpose'),
                                       'filename': filename}, status, text, started)
        return status, text

    provider = DeepSeekProvider(timeout=args.timeout,
                                fetch_timeout=args.fetch_timeout,
                                ocr_timeout=args.ocr_timeout,
                                poster=poster, ocr_poster=ocr_poster)
    registry = ProviderRegistry()
    registry.register(provider)
    router = ToolRouter(registry, limits={'search': 2, 'fetch': 2, 'ocr': 1})

    summary: dict[str, Any] = {'schema': 'deepseek-provider-smoke-v0.1',
                               'at': _now(), 'model_note': 'provider 不属于模型调用',
                               'query': args.query}

    search = router.search(args.query, limit=args.count)
    summary['search'] = {'status': search.status, 'provider': search.provider,
                         'candidates': len(search.candidates),
                         'cost': dict(search.cost),
                         'reason': search.reason or search.result.error if search.result else search.reason}
    print(f"search: {search.status} | 候选 {len(search.candidates)} | "
          f"{(search.cost or {}).get('requests', 0)} 次请求")
    if not search.ok or not search.candidates:
        print('搜索没有候选，停止后续抓取', file=sys.stderr)
    else:
        attempts: list[dict[str, Any]] = []
        fetch = None
        target = ''
        for candidate in search.candidates[:3]:
            target = candidate['url']
            fetch = router.fetch(target)
            attempts.append({'url': target, 'status': fetch.status,
                             'chars': len(fetch.evidence.text) if fetch.evidence else 0,
                             'reason': fetch.reason})
            print(f"fetch: {fetch.status} | {target} | "
                  f"{len(fetch.evidence.text) if fetch.evidence else 0} 字符")
            if fetch.ok:
                break
        summary['fetch_attempts'] = attempts
        summary['fetch'] = {'status': fetch.status, 'url': target,
                            'chars': len(fetch.evidence.text) if fetch.evidence else 0,
                            'provider': fetch.provider, 'cost': dict(fetch.cost),
                            'reason': fetch.reason}
        if fetch.evidence is not None:
            summary['fetch']['page_version'] = fetch.evidence.page_version
            summary['fetch']['verified'] = fetch.evidence.verified
        print(f"fetch evidence: verified={summary['fetch'].get('verified')}")
        if not fetch.ok:
            print(f'抓取失败：{fetch.reason}', file=sys.stderr)

    if args.ocr:
        ocr_call = router.ocr(args.ocr)
        ocr_result = ocr_call.result
        summary['ocr'] = {'status': ocr_call.status,
                          'pages': (ocr_result.cost.get('pages', 0) if ocr_result else 0),
                          'truncated_pages': (ocr_result.cost.get('truncated_pages', 0)
                                              if ocr_result else 0),
                          'chars': len(ocr_result.text) if ocr_result else 0,
                          'warning': ocr_result.error if ocr_result else '',
                          'reason': ocr_call.reason}
        print(f"ocr: {ocr_call.status} | {summary['ocr']['pages']} 页 | "
              f"{summary['ocr']['chars']} 字符")
        if not ocr_call.ok:
            print(f'OCR 失败：{ocr_call.reason}', file=sys.stderr)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for capability, record in samples.items():
        suffix = 'ok' if record['http_status'] == 200 else 'failed'
        path = out / f'{capability}_{suffix}.json'
        atomic_write_json(path, record)
        print(f'样本：{path}')
    summary['samples'] = sorted(samples)
    summary['billing_note'] = ('Search / Fetch 各 5 元 / 1000 次成功请求；'
                               'OCR 1.5 元 / 1000 页；失败与无结果不计费')
    atomic_write_json(out / 'summary.json', summary)
    print(json.dumps({'out': str(out), 'sample_count': len(samples)}, ensure_ascii=False))
    return 0 if search.ok else 2


if __name__ == '__main__':
    raise SystemExit(main())
