"""V4.05.1 采集：TapTap 官方 CLI / AI Skills / 运营手册（联网，手动运行）。

用法::

    python -X utf8 scripts/collect_taptap_official_knowledge.py \
        --out docs_local/evaluations/v4.05.1-taptap-cli-20261203

做四件事，**只写 --out，不修改仓库**：

1. 记录 ``taptap-cli`` 版本与 capabilities catalog 版本（可复现采集的版本锚点）；
2. 导出官方 AI skills 与它们引用的 references（``skills read``，只读、无需登录）；
3. 导出官方运营手册来源清单 ``references/sources/operation-handbooks/manifest.json``
   （含官方 URL、meta description、HTML 与描述 sha256）；
4. 用 DeepSeek Fetch 抓取手册正文，计算正文 sha256，供业务知识单元绑定版本。

没有 ``taptap-cli`` 或没有 DeepSeek 凭证时如实记录缺口并继续，不伪造内容。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json  # noqa: E402

TZ = timezone(timedelta(hours=8))
SCHEMA = 'v4.05.1-taptap-knowledge-collection-v0.1'
REF_RE = re.compile(r'references/[A-Za-z0-9_./-]+\.md')
MANIFEST_REF = 'references/sources/operation-handbooks/manifest.json'


def _now() -> str:
    return datetime.now(TZ).isoformat(timespec='seconds')


def _run(exe: str, *args: str, timeout: float = 120.0) -> tuple[int, str, str]:
    proc = subprocess.run([exe, *args], capture_output=True, text=True,
                          encoding='utf-8', errors='replace', timeout=timeout)
    return proc.returncode, proc.stdout or '', proc.stderr or ''


def _json(out: str) -> Any:
    try:
        return json.loads(out)
    except ValueError:
        return None


def collect(out: Path, *, skip_handbooks: bool = False,
            refetch_handbooks: bool = False) -> dict[str, Any]:
    out.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {'schema': SCHEMA, 'at': _now(), 'out': str(out),
                               'cli': None, 'skills': {}, 'handbooks': {},
                               'gaps': []}

    exe = shutil.which('taptap-cli')
    if not exe:
        summary['gaps'].append('taptap-cli 未安装，跳过 skills 与手册清单采集')
        return summary
    summary['cli'] = {'exe': exe}

    code, stdout, stderr = _run(exe, 'version')
    version = _json(stdout) if code == 0 else None
    atomic_write_json(out / 'cli-version.json', version or {
        'ok': False, 'exit_code': code, 'stdout': stdout[-2000:], 'stderr': stderr[-1000:]})
    if isinstance(version, dict):
        summary['cli'].update({
            'version': (version.get('data') or {}).get('version'),
            'contract': (version.get('data') or {}).get('contract'),
            'catalog': ((version.get('meta') or {}).get('catalog') or {}).get('source_version'),
            'catalog_digest': ((version.get('meta') or {}).get('catalog') or {}).get('digest'),
        })
        summary['cli']['captured_at'] = _now()

    code, stdout, stderr = _run(exe, 'skills', 'list')
    listing = _json(stdout) if code == 0 else None
    if not isinstance(listing, dict) or not listing.get('ok'):
        summary['gaps'].append(f'skills list 失败：exit={code} {stderr[:200]}')
        return summary
    atomic_write_json(out / 'skills-list.json', listing)
    skills = listing['data']['skills']
    summary['skills'] = {'count': len(skills), 'captured': 0, 'references': 0,
                         'missing': []}
    skills_dir = out / 'skills'
    skills_dir.mkdir(exist_ok=True)
    all_names = [skill['name'] for skill in skills]
    for skill in skills:
        name = skill['name']
        code, text, stderr = _run(exe, 'skills', 'read', name)
        if code != 0 or not text.strip():
            summary['skills']['missing'].append(f'{name}: exit={code}')
            continue
        (skills_dir / f'{name}.md').write_text(text, encoding='utf-8')
        summary['skills']['captured'] += 1
        for ref in sorted(set(REF_RE.findall(text))):
            target = skills_dir / name / Path(ref).name
            if target.is_file():
                summary['skills']['references'] += 1
                continue
            owners = [name, 'taptap-cli'] + [other for other in all_names
                                             if other not in (name, 'taptap-cli')]
            for owner in owners:
                rcode, rtext, _ = _run(exe, 'skills', 'read', owner, ref)
                if rcode == 0 and rtext.strip():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(rtext, encoding='utf-8')
                    summary['skills']['references'] += 1
                    break
            else:
                summary['skills']['missing'].append(f'{name}/{ref}')

    code, stdout, stderr = _run(exe, 'skills', 'read', 'taptap-cli', MANIFEST_REF)
    manifest = _json(stdout) if code == 0 else None
    if not isinstance(manifest, dict):
        summary['gaps'].append(f'运营手册清单读取失败：exit={code} {stderr[:200]}')
        return summary
    atomic_write_json(out / 'operation-handbooks-manifest.json', manifest)
    sources = manifest.get('sources') or []
    summary['handbooks'] = {'manifest_retrieved_at': manifest.get('retrieved_at'),
                            'manifest_sources': len(sources),
                            'fetched': 0, 'reused': 0, 'failed': []}

    if not sources:
        summary['gaps'].append('运营手册清单为空')
        return summary
    if skip_handbooks:
        summary['handbooks']['skipped'] = True
        summary['gaps'].append('按 --skip-handbooks 跳过正文抓取')
        return summary
    try:
        from acquisition.providers.deepseek import DeepSeekProvider  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001 - 采集脚本需要如实报告依赖缺失
        summary['gaps'].append(f'provider 导入失败：{type(exc).__name__}: {exc}')
        return summary
    provider = DeepSeekProvider(timeout=30, fetch_timeout=90)
    available, reason = provider.available()
    if not available:
        summary['handbooks']['skipped'] = True
        summary['gaps'].append(f'未抓取手册正文：{reason}')
        return summary
    outdir = out / 'official-handbooks'
    outdir.mkdir(exist_ok=True)
    import hashlib  # noqa: PLC0415 - 仅此处需要

    for src in sources:
        target = outdir / f'{src.get("id")}.json'
        if target.is_file() and not refetch_handbooks:
            summary['handbooks']['reused'] += 1
            continue
        started = time.monotonic()
        result = provider.fetch(src.get('url', ''))
        record = {
            'schema': 'provider-sample-v0.1', 'at': _now(), 'provider': 'deepseek',
            'capability': 'fetch', 'source_id': src.get('id'),
            'stage': src.get('stage'), 'source_title': src.get('title'),
            'request': {'url': src.get('url')}, 'status': result.status,
            'error': result.error,
            'elapsed_ms': int((time.monotonic() - started) * 1000),
            'title': result.title, 'text': result.text,
            'text_sha256': hashlib.sha256(result.text.encode('utf-8')).hexdigest(),
            'manifest_source_html_sha256': src.get('source_html_sha256'),
        }
        atomic_write_json(outdir / f'{src.get("id")}.json', record)
        if result.ok and result.text.strip():
            summary['handbooks']['fetched'] += 1
        else:
            summary['handbooks']['failed'].append(
                {'id': src.get('id'), 'error': result.error[:200]})
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='V4.05.1 官方业务知识采集（联网）')
    parser.add_argument('--out', default='docs_local/evaluations/v4.05.1-taptap-cli-'
                                         + datetime.now(TZ).strftime('%Y%m%d'))
    parser.add_argument('--skip-handbooks', action='store_true',
                        help='只采 skills 与清单，不抓手册正文')
    parser.add_argument('--refetch-handbooks', action='store_true',
                        help='忽略已有正文样本，重新抓取（会产生 provider 计费）')
    args = parser.parse_args(argv)
    summary = collect(Path(args.out), skip_handbooks=args.skip_handbooks,
                      refetch_handbooks=args.refetch_handbooks)
    atomic_write_json(Path(args.out) / 'collection-summary.json', summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    ok = bool(summary.get('cli')) and summary['skills'].get('count', 0) > 0
    return 0 if ok else 2


if __name__ == '__main__':
    raise SystemExit(main())
