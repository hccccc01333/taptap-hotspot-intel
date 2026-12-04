"""Assemble a V4 delivery pack (three deliverables + interactive preview).

No model calls, no network: it consumes an existing event pack's evidence and
final intelligence/material, adds a deterministic growth-creative draft and
renders a self-contained preview page. This is the delivery-layer MVP, not a
publisher.
"""
from __future__ import annotations

import argparse
import copy
import html
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.delivery import DELIVERY_TYPES, build_delivery, render_html  # noqa: E402
from context.delivery_review import is_safe_event_id  # noqa: E402
from context.engine import browser_page_version  # noqa: E402
from context.file_io import atomic_write_json, atomic_write_text, output_lock  # noqa: E402
from context.reference_library import load_library  # noqa: E402


def _read_final(folder: Path) -> dict:
    paths = [folder / name for name in ('final.json', 'accepted.json')
             if (folder / name).is_file()]
    if not paths:
        return {}
    latest = max(paths, key=lambda path: path.stat().st_mtime_ns)
    return json.loads(latest.read_text(encoding='utf-8'))


def _run_metrics(pack_dir: Path, event_id: str) -> dict[str, Any]:
    """交付级度量：运行耗时与 provider 调用估算成本。

    只读研究目录里的 ``research-state.json`` 与 ``provider-calls.json``；
    缺失时字段为 null、``measured=false``，不伪造 0。
    """
    base = pack_dir.parent
    if base.name != event_id:
        base = base / event_id
    metrics: dict[str, Any] = {
        'schema': 'v4-delivery-metrics-v0.1',
        'run_seconds': None, 'started_at': None, 'finished_at': None,
        'provider_calls': {}, 'estimated_cost_cny': None,
        'cost_basis': ('DeepSeek Search/Fetch 5 元/千次成功请求、OCR 1.5 元/千页；'
                       '确定性研究流程不产生模型 token 费用；失败不计费'),
        'measured': False,
    }
    try:
        state = json.loads((base / 'research-state.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        state = {}
    started, finished = state.get('started_at'), state.get('finished_at')
    if isinstance(started, str) and isinstance(finished, str):
        try:
            start_dt = datetime.fromisoformat(started)
            end_dt = datetime.fromisoformat(finished)
            metrics.update(started_at=started, finished_at=finished,
                           run_seconds=round((end_dt - start_dt).total_seconds(), 2))
        except ValueError:
            pass
    calls: list[dict[str, Any]] = []
    try:
        payload = json.loads((base / 'provider-calls.json').read_text(encoding='utf-8'))
        if isinstance(payload, dict) and isinstance(payload.get('calls'), list):
            calls = [item for item in payload['calls'] if isinstance(item, dict)]
    except (OSError, ValueError):
        calls = []
    if calls:
        counts: dict[str, int] = {}
        pages = 0
        for call in calls:
            capability = str(call.get('capability') or 'unknown')
            counts[capability] = counts.get(capability, 0) + 1
            cost = call.get('cost') if isinstance(call.get('cost'), dict) else {}
            if capability == 'ocr':
                pages += int(cost.get('pages') or 0)
        estimated = (counts.get('search', 0) * 5 + counts.get('fetch', 0) * 5
                     + pages * 1.5) / 1000
        metrics.update(provider_calls=counts,
                       estimated_cost_cny=round(estimated, 4))
    metrics['measured'] = (metrics['run_seconds'] is not None
                           and metrics['estimated_cost_cny'] is not None)
    return metrics



def _invalidation_receipt_path(out_dir: Path, event_id: str) -> Path:
    return out_dir / '.invalidations' / f'{event_id}.json'


def _load_invalidation_receipts(out_dir: Path) -> list[dict[str, Any]]:
    receipts: list[dict[str, Any]] = []
    for path in sorted((out_dir / '.invalidations').glob('*.json')):
        try:
            receipt = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if (isinstance(receipt, dict) and is_safe_event_id(path.stem)
                and receipt.get('event_id') == path.stem):
            if not isinstance(receipt.get('review_history', []), list):
                receipt['review_history'] = []
            receipts.append(receipt)
    return receipts


def _invalidate_existing(out_dir: Path, event_id: str, reason: str) -> dict[str, Any]:
    """Persist a receipt before deleting stale files; retries reuse the receipt."""
    path = out_dir / event_id / 'delivery.json'
    receipt_path = _invalidation_receipt_path(out_dir, event_id)
    receipt: dict[str, Any] | None = None
    if receipt_path.is_file():
        try:
            candidate = json.loads(receipt_path.read_text(encoding='utf-8'))
            if isinstance(candidate, dict) and candidate.get('event_id') == event_id:
                receipt = candidate
        except (OSError, ValueError):
            pass
    if path.is_file():
        try:
            package = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            package = {}
        if not isinstance(package, dict):
            package = {}
        review = package.get('review') or {}
        if not isinstance(review, dict):
            review = {}
        history = package.get('review_history') or []
        if not isinstance(history, list):
            history = []
        receipt = {
            'event_id': event_id, 'invalidated_at': datetime.now(timezone.utc).isoformat(),
            'reason': reason, 'previous_status': package.get('status'),
            'previous_review_status': review.get('status'),
            'previous_content_hash': review.get('content_hash'),
            'review_history': history,
        }
    if receipt is None:
        receipt = {'event_id': event_id,
                   'invalidated_at': datetime.now(timezone.utc).isoformat(), 'reason': reason}
    # The receipt is the crash-safe source of truth and must land before unlink.
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(receipt_path, receipt)
    for name in ('delivery.json', 'preview.html'):
        (out_dir / event_id / name).unlink(missing_ok=True)
    return receipt


def _enrich_research_fields(package: dict, final: dict) -> bool:
    """把研究层产出（分区/标题候选/增长假设）并入交付包。

    只对 ``research-event-pack`` 生成的 final 生效；旧事件包保持原样。
    返回是否发生了注入，调用方据此决定是否重算审核哈希。
    """
    if final.get('schema') != 'research-event-pack-v0.1':
        return False
    parsed = final.get('parsed') if isinstance(final.get('parsed'), dict) else {}
    if not parsed:
        return False
    intel = parsed.get('intelligence') if isinstance(parsed.get('intelligence'), dict) else {}
    material = parsed.get('material') if isinstance(parsed.get('material'), dict) else {}
    changed = False
    sections = intel.get('sections')
    if isinstance(sections, dict) and sections:
        package.setdefault('intelligence', {})['sections'] = sections
        changed = True
    sidebars = intel.get('sidebar_candidates')
    if isinstance(sidebars, list) and sidebars:
        package.setdefault('intelligence', {})['sidebar_candidates'] = sidebars
        changed = True
    candidates = material.get('title_candidates')
    if isinstance(candidates, list) and candidates:
        package.setdefault('material', {})['title_candidates'] = candidates
        changed = True
    scenarios = material.get('usage_scenarios')
    if isinstance(scenarios, list) and scenarios:
        package.setdefault('material', {})['usage_scenarios'] = scenarios
        changed = True
    for key in ('hook', 'body_outline', 'interaction_question', 'placeholders',
                'pre_publish_checks'):
        value = material.get(key)
        if value:
            package.setdefault('material', {})[key] = value
            changed = True
    hypothesis = parsed.get('growth_hypothesis')
    if isinstance(hypothesis, dict) and hypothesis:
        package['growth_hypothesis'] = hypothesis
        changed = True
    return changed


def build_pack(pack_dir: str | Path, out_dir: str | Path,
               reference_library: dict | None = None,
               creative_generator=None, *, lock_output: bool = True) -> dict:
    out_dir = Path(out_dir)
    if not lock_output:
        return _build_pack(pack_dir, out_dir, reference_library, creative_generator)
    with output_lock(out_dir):
        return _build_pack(pack_dir, out_dir, reference_library, creative_generator)


def _build_pack(pack_dir: str | Path, out_dir: str | Path,
                reference_library: dict | None = None,
                creative_generator=None) -> dict:
    pack_dir = Path(pack_dir)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = json.loads((pack_dir / 'summary.json').read_text(encoding='utf-8'))
    prior_index = out_dir / 'index.json'
    prior_payload = (json.loads(prior_index.read_text(encoding='utf-8'))
                     if prior_index.is_file() else {})
    if not isinstance(prior_payload, dict):
        prior_payload = {}
    existing = prior_payload.get('deliveries') or []
    if not isinstance(existing, list):
        existing = []
    invalidations = _load_invalidation_receipts(out_dir)
    known_receipts = {receipt.get('event_id') for receipt in invalidations}
    prior_invalidations = prior_payload.get('invalidations') or []
    if not isinstance(prior_invalidations, list):
        prior_invalidations = []
    for receipt in prior_invalidations:
        if isinstance(receipt, dict) and receipt.get('event_id') not in known_receipts:
            invalidations.append(receipt)
            known_receipts.add(receipt.get('event_id'))
    rows = [row for row in existing if isinstance(row, dict)]

    def remember(receipt: dict[str, Any]) -> None:
        invalidations[:] = [old for old in invalidations
                            if old.get('event_id') != receipt.get('event_id')]
        invalidations.append(receipt)

    def skipped(event_id: str, reason: str) -> dict[str, Any]:
        reason = str(reason)
        remember(_invalidate_existing(out_dir, event_id, reason))
        return {'event_id': event_id, 'status': 'skipped', 'error': reason}

    for item in summary.get('events') or []:
        if not isinstance(item, dict):
            rows.append({'event_id': 'invalid_event', 'status': 'skipped',
                         'error': 'summary event is not an object'})
            continue
        event_id = item.get('event_id')
        if not is_safe_event_id(event_id):
            rows.append({'event_id': event_id, 'status': 'skipped',
                         'error': 'invalid event_id'})
            continue
        rows = [old for old in rows if old.get('event_id') != event_id]
        if item.get('delivered') is not True or item.get('error'):
            reason = item.get('error') or 'source event not delivered'
            rows.append(skipped(event_id, reason))
            continue
        folder = pack_dir / event_id
        evidence_path = folder / 'evidence.json'
        if not evidence_path.is_file():
            rows.append(skipped(event_id, 'evidence.json missing'))
            continue
        try:
            evidence = json.loads(evidence_path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as error:
            rows.append(skipped(
                event_id, f'evidence.json invalid: {type(error).__name__}: {error}'))
            continue
        if not isinstance(evidence, dict):
            rows.append(skipped(event_id, 'evidence.json 不是对象'))
            continue
        event = evidence.get('event') if isinstance(evidence.get('event'), dict) else {}
        article = evidence.get('article') if isinstance(evidence.get('article'), dict) else {}
        acquisition = evidence.get('acquisition')
        try:
            if event.get('event_id') != event_id or len(str(article.get('body') or '')) < 200:
                raise ValueError('evidence 与 event_id/正文不绑定')
            if 'acquisition' in evidence:
                if not isinstance(acquisition, dict):
                    raise ValueError('browser acquisition 不是对象')
                browser_page_version(acquisition, str(article.get('body') or ''))
        except ValueError as error:
            rows.append(skipped(event_id, str(error)))
            continue
        try:
            final = _read_final(folder)
        except (OSError, ValueError) as error:
            rows.append(skipped(
                event_id, f'final/accepted invalid: {type(error).__name__}: {error}'))
            continue
        event = event or {'event_id': event_id, 'title': item.get('title')}
        try:
            package = build_delivery(event, evidence, final,
                                      reference_library=reference_library,
                                      creative_generator=creative_generator)
            enriched = _enrich_research_fields(package, final)
            package['metrics'] = _run_metrics(pack_dir, event_id)
            previous_path = out_dir / event_id / 'delivery.json'
            if previous_path.is_file() or enriched:
                from context.delivery_review import review_package
                previous = (json.loads(previous_path.read_text(encoding='utf-8'))
                            if previous_path.is_file() else None)
                if previous is not None:
                    review_package(package, previous)
                else:
                    # 注入研究层字段后重算内容哈希，避免旧批准被静默沿用。
                    review_package(package)
            target = out_dir / event_id
            target.mkdir(parents=True, exist_ok=True)
            atomic_write_json(target / 'delivery.json', package)
            atomic_write_text(target / 'preview.html', render_html(package))
        except Exception as error:
            rows.append(skipped(event_id, f'delivery build failed: {type(error).__name__}: {error}'))
            continue
        row = {'event_id': event_id, 'title': event.get('title'),
               'kind': package.get('delivery_kind') or 'three_type',
               'status': package['status'], 'checks_passed': package['checks']['passed'],
               'preview': f'{event_id}/preview.html'}
        rows.append(row)
    # Preserved deliveries may predate the stable review-hash contract. Migrate
    # only when their stored hash matches the legacy contract; unknown hashes
    # invalidate approval instead of being silently accepted.
    from context.delivery_review import review_package
    for row in list(rows):
        event_id = row.get('event_id')
        if not row.get('preview') or not is_safe_event_id(event_id):
            continue
        delivery_path = out_dir / event_id / 'delivery.json'
        if not delivery_path.is_file():
            rows.remove(row)
            rows.append(skipped(event_id, 'indexed delivery.json missing'))
            continue
        try:
            package = json.loads(delivery_path.read_text(encoding='utf-8'))
            if not isinstance(package, dict):
                raise ValueError('delivery.json 不是对象')
            previous = copy.deepcopy(package)
            review_package(package, previous)
            atomic_write_json(delivery_path, package)
            atomic_write_text(out_dir / event_id / 'preview.html', render_html(package))
        except Exception as error:
            rows.remove(row)
            rows.append(skipped(
                event_id, f'indexed delivery invalid: {type(error).__name__}: {error}'))
            continue
        row['kind'] = package.get('delivery_kind') or 'three_type'
        row['status'] = package['status']
        row['review_status'] = package.get('review', {}).get('status')
        row['review_risks'] = package.get('review', {}).get('risks') or []
    manifest_rows = []
    for row in list(rows):
        event_id = row.get('event_id')
        if not row.get('preview') or not is_safe_event_id(event_id):
            continue
        package_path = out_dir / event_id / 'delivery.json'
        try:
            package = json.loads(package_path.read_text(encoding='utf-8'))
            if not isinstance(package, dict):
                raise ValueError('delivery.json 不是对象')
        except (OSError, ValueError) as error:
            rows.remove(row)
            rows.append(skipped(
                event_id, f'manifest delivery invalid: {type(error).__name__}: {error}'))
            continue
        review = package.get('review') or {}
        manifest_rows.append({
            'event_id': event_id, 'title': row.get('title'),
            'kind': package.get('delivery_kind') or 'three_type',
            'status': package.get('status') or row.get('status'),
            'checks_passed': row.get('checks_passed'),
            'delivery': f"{event_id}/delivery.json", 'preview': row.get('preview'),
            'review_status': review.get('status'), 'review_risks': review.get('risks') or [],
            'published_at': (package.get('event') or {}).get('published_at'),
        })
    active_ids = {row['event_id'] for row in manifest_rows}
    visible_invalidations = [receipt for receipt in invalidations
                             if receipt.get('event_id') not in active_ids]
    index = ['<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">',
             '<meta name="viewport" content="width=device-width,initial-scale=1">',
             '<title>V4 交付包</title><style>body{margin:0;background:#0f1115;color:#e8eaed;',
             'font:15px/1.6 system-ui,"Segoe UI",sans-serif;padding:28px}h1{font-size:22px}',
             'a{color:#9d8cff;text-decoration:none}.item{background:#171a21;border:1px solid #262a33;',
             'border-radius:12px;padding:14px;margin:10px 0}span{color:#9aa0a6;font-size:13px}</style>',
             '</head><body><h1>V4 交付包（草稿，未发布）</h1>']
    for row in rows:
        if row.get('preview'):
            index.append(
                f'<div class="item"><a href="{html.escape(str(row["preview"]))}">'
                f'{html.escape(str(row.get("title") or row.get("event_id") or "未命名事件"))}</a>'
                f'<br><span>{("短帖信号卡（不是事实包）" if row.get("kind") == "signal_card" else "三类型：" + " / ".join(DELIVERY_TYPES))} · 质量检查：'
                f'{"通过" if row.get("checks_passed") else "待补"}</span></div>')
        else:
            index.append(f'<div class="item">{html.escape(str(row.get("event_id") or "invalid_event"))}: '
                         f'{html.escape(str(row.get("error") or row.get("status")))}</div>')
    index.append('</body></html>')
    atomic_write_text(out_dir / 'index.html', '\n'.join(index))
    index_manifest = {
        'schema': 'v4-delivery-index-v0.1',
        'generated_at': __import__('time').strftime('%Y-%m-%dT%H:%M:%S%z'),
        'deliveries': manifest_rows,
        'note': '共享前端契约：/api/v4/deliveries 读取本 index；自动检查不等于人工审核。',
    }
    if visible_invalidations:
        index_manifest['invalidations'] = visible_invalidations
    atomic_write_json(out_dir / 'index.json', index_manifest)
    result = {'pack': str(pack_dir), 'out': str(out_dir), 'events': rows,
              'invalidations': invalidations}
    atomic_write_json(out_dir / 'summary.json', result)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='V4 交付包：三类型成果 + HTML 预览')
    parser.add_argument('--pack', required=True, help='已有事件包目录')
    parser.add_argument('--out', required=True, help='交付包输出目录')
    parser.add_argument('--references', default=None, help='可选：TapTap 参考库 JSON')
    parser.add_argument('--creative-model', default=None,
                        help='可选：用模型生成增长创意（如 hy4-flash-free）')
    args = parser.parse_args(argv)
    library = load_library(args.references) if args.references else None
    generator = None
    if args.creative_model:
        from context.creative_model import generate_with_model
        from scripts.business_event_pack import OpenCodeGoClient
        client = OpenCodeGoClient()
        def generator(intel, material, facts, event, refs):
            if not refs:
                return {'ok': False, 'error': 'model creative requires --references'}
            return generate_with_model(event, intel, material, facts, refs, client,
                                       model=args.creative_model,
                                       session='v4-creative-mvp')
    result = build_pack(args.pack, args.out, reference_library=library,
                        creative_generator=generator)
    ok = sum(1 for item in result['events']
             if item.get('preview') and item.get('checks_passed'))
    failed = sum(1 for item in result['events']
                 if not item.get('preview') or not item.get('checks_passed'))
    print(json.dumps({'events': len(result['events']), 'previews': ok,
                      'failed': failed, 'out': result['out']}, ensure_ascii=False, indent=2))
    return 0 if ok and not failed else 1


if __name__ == '__main__':
    raise SystemExit(main())
