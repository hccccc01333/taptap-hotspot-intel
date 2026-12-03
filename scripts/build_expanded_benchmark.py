"""从 V3 evidence 库扩充真实样本：取 URL，实时抓取完整正文，写成研究基准事件。

为什么需要：仓库内去重后只有 15 个真实事件，holdout 最多 5 个，证据太弱。
V3 的 `agent.sqlite3` 有 9.4 万条带 URL 的真实社区/媒体内容，但正文被截断到 200 字；
本脚本取 URL 重新抓取完整正文，构造可回放的事件样本。

礼貌与边界：
- 只抓公开页面，带 UA、固定间隔、限制数量；
- 抓取失败原样记录，不重试到成功、不替换；
- 正文从 HTML 提取（去脚本样式），保留 ≥300 字的页面；
- 这是**样本扩充**，不是生产采集；失败与截断都留在报告里。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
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
SCHEMA = 'v3-benchmark-case-v0.1'
UA = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/126 Safari/537.36'


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec='seconds')


def extract_lines(html: str, *, min_line: int = 20) -> str:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, 'html.parser')
    for tag in soup(['script', 'style', 'noscript', 'svg']):
        tag.decompose()
    lines = [line.strip() for line in soup.get_text('\n').splitlines()
             if len(line.strip()) >= min_line]
    return '\n'.join(lines)


def load_candidates(db: str | Path, *, platform: str, limit: int,
                    min_body: int = 200) -> list[dict[str, Any]]:
    con = sqlite3.connect(str(db))
    try:
        rows = con.execute(
            """SELECT evidence_id, title, body, url, published_at FROM evidence
               WHERE platform=? AND kind='content' AND url LIKE 'https://%'
                 AND title<>'' AND length(body)>=?
               GROUP BY url ORDER BY length(body) DESC LIMIT ?""",
            (platform, min_body, limit)).fetchall()
    finally:
        con.close()
    return [{'evidence_id': r[0], 'title': r[1], 'seed_body': r[2],
             'url': r[3], 'published_at': r[4] or ''} for r in rows]


def fetch_article(url: str, *, timeout: float = 25.0) -> tuple[str, str]:
    import requests

    response = requests.get(url, timeout=timeout, headers={'User-Agent': UA})
    response.raise_for_status()
    text = extract_lines(response.text)
    title = ''
    try:
        from bs4 import BeautifulSoup

        title = (BeautifulSoup(response.text, 'html.parser').title or None)
        title = title.get_text(strip=True) if title else ''
    except Exception:
        title = ''
    return text, title


def write_case(out_dir: Path, *, evidence_id: str, title: str, url: str,
               body: str, published_at: str) -> Path:
    page_version = 'sha256:' + hashlib.sha256(body.encode('utf-8')).hexdigest()
    payload = {
        'event': {'event_id': evidence_id, 'url': url, 'title': title,
                  'source': 'V3 evidence 库 + 实时抓取', 'published_at': published_at},
        'article': {'title': title, 'body': body, 'url': url,
                    'fetched_at': now_iso(), 'page_version': page_version},
        'acquisition': {'schema': SCHEMA, 'page_version': page_version,
                        'captures': [{'capture_id': f'capture_{evidence_id}',
                                      'page_version': page_version,
                                      'region': 'article', 'extraction': 'http',
                                      'source_url': url, 'verified': False}]},
    }
    folder = out_dir / evidence_id
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / 'evidence.json'
    atomic_write_json(path, payload)
    return path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='从 V3 库扩充真实基准样本')
    parser.add_argument('--db', default='data/v3/agent.sqlite3')
    parser.add_argument('--out', default='docs_local/evaluations/v3-real-cases')
    parser.add_argument('--platform', default='taptap')
    parser.add_argument('--limit', type=int, default=30)
    parser.add_argument('--min-chars', type=int, default=300)
    parser.add_argument('--interval', type=float, default=1.0)
    parser.add_argument('--report', default='')
    args = parser.parse_args(argv)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    candidates = load_candidates(args.db, platform=args.platform,
                                 limit=args.limit * 3)
    # 跳过已经写出的用例，便于分批扩充而不重复抓取。
    candidates = [item for item in candidates
                  if not (out_dir / item['evidence_id'] / 'evidence.json').is_file()]
    candidates = candidates[:args.limit]
    if not candidates:
        print('没有新的候选（已全部写出）', file=sys.stderr)
        return 2
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(candidates):
        if index and args.interval > 0:
            time.sleep(args.interval)
        record = {'evidence_id': item['evidence_id'], 'url': item['url'],
                  'seed_title': item['title']}
        try:
            body, page_title = fetch_article(item['url'])
        except Exception as exc:
            record.update({'ok': False, 'error': f'{type(exc).__name__}: {exc}'})
            rows.append(record)
            continue
        if len(body) < args.min_chars:
            record.update({'ok': False, 'error': f'正文不足 {args.min_chars} 字',
                           'chars': len(body)})
            rows.append(record)
            continue
        title = item['title'] or page_title or item['url']
        path = write_case(out_dir, evidence_id=item['evidence_id'], title=title,
                          url=item['url'], body=body[:6000],
                          published_at=item['published_at'])
        record.update({'ok': True, 'chars': len(body), 'path': str(path)})
        rows.append(record)

    ok = sum(1 for row in rows if row.get('ok'))
    report = {'schema': 'v3-benchmark-build-v0.1', 'at': now_iso(),
              'out': str(out_dir), 'platform': args.platform,
              'candidates': len(candidates), 'written': ok,
              'failed': len(candidates) - ok, 'rows': rows}
    report_path = Path(args.report) if args.report else (out_dir / 'build-report.json')
    atomic_write_json(report_path, report)
    print(f'候选 {len(candidates)}，写出 {ok}，失败 {len(candidates) - ok}；'
          f'报告：{report_path}')
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
