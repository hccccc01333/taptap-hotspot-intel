"""Export V4 deliveries to the shared frontend's public static data path.

Copies only index-listed deliveries (never the whole local directory) into
``spatial/public/v4-deliveries/`` so the Pages build can serve them without a
backend. This is a deliberately small, public-safe payload: facts, quotes,
source URLs and creative drafts; no local paths or secrets.
"""
from __future__ import annotations

import copy
import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.delivery_review import is_safe_event_id  # noqa: E402
from context.file_io import atomic_write_json, output_lock  # noqa: E402

SOURCE = ROOT / 'data' / 'v4' / 'deliveries'
TARGET = ROOT / 'spatial' / 'public' / 'v4-deliveries'

# 只导出面向读者的真实事件；影子/基准/端到端测试产物留在本地。
EXCLUDED_PREFIXES = ('shadow_', 'shadow5_', 'shadow_bench_', 'bench_', 'e2e_',
                     'test_', 'demo_')
EXCLUDED_MARKERS = ('shadow', 'benchmark', 'fixture')


def select_public_items(index: dict) -> list[dict]:
    """按事件命名与标题去重，返回可公开的交付条目（保持输入顺序）。"""
    selected: list[dict] = []
    seen_titles: set[str] = set()
    for item in index.get('deliveries') or []:
        if not isinstance(item, dict):
            continue
        event_id = str(item.get('event_id') or '')
        lowered = event_id.lower()
        if lowered.startswith(EXCLUDED_PREFIXES):
            continue
        if any(marker_word in lowered for marker_word in EXCLUDED_MARKERS):
            continue
        title = ' '.join(str(item.get('title') or '').split())
        if not title:
            continue
        key = re.sub(r'[\s《》「」『』…·:：|\-—]+', '', title).lower()
        if not key or key in seen_titles:
            continue
        seen_titles.add(key)
        selected.append(item)
    return selected


def main() -> int:
    with output_lock(SOURCE):
        return _export()


def _export() -> int:
    index = json.loads((SOURCE / 'index.json').read_text(encoding='utf-8'))
    if TARGET.exists():
        shutil.rmtree(TARGET)
    TARGET.mkdir(parents=True, exist_ok=True)
    delivered = []
    for item in select_public_items(index):
        event_id = item.get('event_id')
        if not is_safe_event_id(event_id):
            continue
        folder = SOURCE / event_id
        delivery = folder / 'delivery.json'
        if not delivery.is_file():
            continue
        payload = json.loads(delivery.read_text(encoding='utf-8'))
        package = copy.deepcopy(payload)
        # Fail closed: any signal-card marker keeps the package local-only.
        if (item.get('kind') == 'signal_card'
                or package.get('delivery_kind') == 'signal_card'
                or 'signal_card' in package):
            continue
        target = TARGET / event_id
        target.mkdir(parents=True, exist_ok=True)
        package.pop('usage', None)
        creative = package.get('growth_creative')
        if isinstance(creative, dict):
            creative.pop('usage', None)
        atomic_write_json(target / 'delivery.json', package)
        preview = folder / 'preview.html'
        if preview.is_file():
            shutil.copy2(preview, target / 'preview.html')
        delivered.append({**item, 'delivery': f'{event_id}/delivery.json'})
    public_index = {key: value for key, value in index.items()
                    if key != 'invalidations'}
    public_index.update(deliveries=delivered,
                        note='公开静态交付索引；草稿，未发布。')
    atomic_write_json(TARGET / 'index.json', public_index)
    print(json.dumps({'deliveries': len(delivered), 'target': str(TARGET)},
                     ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
