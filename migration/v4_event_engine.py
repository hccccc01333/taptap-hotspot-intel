"""把 V4 研究包接入事件引擎：跨事件分组 / 冲突候选，落盘到 context 目录。

事件引擎此前只在手动 CLI/测试里跑；本脚本让迁移轮自动跑：
pack evidence → analyze_observations → write_outputs。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from research.event_engine import analyze_observations, write_outputs  # noqa: E402

EXCLUDED_PARTS = ('shadow', 'bench', 'fixture', 'demo')


def collect_observations(root: str | Path, *, include_shadow: bool = False
                         ) -> list[dict[str, Any]]:
    base = Path(root)
    if not base.exists():
        return []
    observations: list[dict[str, Any]] = []
    for evidence in sorted(base.rglob('evidence.json')):
        lowered = str(evidence).lower()
        if not include_shadow and any(part in lowered for part in EXCLUDED_PARTS):
            continue
        try:
            payload = json.loads(evidence.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        event = payload.get('event') if isinstance(payload.get('event'), dict) else {}
        article = payload.get('article') if isinstance(payload.get('article'), dict) else {}
        body = str(article.get('body') or '')
        url = str(event.get('url') or article.get('url') or '')
        title = str(event.get('title') or article.get('title') or '')
        if len(body) < 50 or not url or not title:
            continue
        observations.append({
            'url': url,
            'title': title,
            'body': body,
            'published_at': event.get('published_at') or '',
            'platform': event.get('platform') or '',
        })
    return observations


def run(root: str | Path, out: str | Path, *, include_shadow: bool = False
        ) -> dict[str, Any]:
    records = collect_observations(root, include_shadow=include_shadow)
    if not records:
        return {'observations': 0, 'groups': 0, 'same_event_pairs': 0,
                'conflicts': 0, 'out': str(out)}
    result = analyze_observations(records)
    write_outputs(result, out)
    coverage = result.as_dict()['coverage']
    return {'observations': coverage['observation_count'],
            'groups': coverage['group_count'],
            'same_event_pairs': coverage['same_event_pairs'],
            'related_pairs': coverage['related_pairs'],
            'unrelated_pairs': coverage['unrelated_pairs'],
            'conflicts': coverage['conflict_count'],
            'uncertain': coverage['uncertain_count'],
            'out': str(out)}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='V4 研究包 → 事件引擎')
    parser.add_argument('--root', default='data/v4')
    parser.add_argument('--out', default='data/v4/context/event_engine')
    parser.add_argument('--include-shadow', action='store_true')
    args = parser.parse_args(argv)
    summary = run(args.root, args.out, include_shadow=args.include_shadow)
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
