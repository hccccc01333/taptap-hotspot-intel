"""V3 → V4 资产桥：只读 V3 库里的 topic/evidence，转成 V4 研究线索。

硬边界（见 ``docs/V4.31-V3资产接管入口.md``）：

- 只用只读连接打开 V3 数据库
  （``sqlite3.connect('file:...?mode=ro', uri=True)``）；本模块不提供写连接，
  也不执行任何 DDL/DML；
- 不写 ``data/v3``：候选只返回给调用方，状态只写调用方给定的 V4 路径；
- 坏数据（缺标题 / 缺 URL / 非 http(s) / 含逗号 URL / 不安全的 event_id / 重复 URL）
  **跳过并记录**，不静默丢弃，也不为凑数伪造候选。

迁移单元

一条 V3 资产 = 一个 ``topic`` 加上它在 ``topic_member`` 里的当前证据（``active=1``）。
同一 topic 有多条证据时，取「有 published_at 优先、最早出现优先」的那条作为代表 URL；
跨 topic 用归一化 URL 去重。未挂 topic 的 ``evidence`` 不迁移：V3 的研究单元是 topic，
单条未聚类的证据没有 V3 的解读/决策上下文，全量纳入会把候选集扩到 9 万条而没有业务意义。

``Candidate.event_id`` 由 ``v3_`` + ``topic_id`` 派生（安全文件名，跨平台一致），
便于在 V4 交付目录、状态文件和 V3 的 ``topic_id`` 之间做双向核对。
"""
from __future__ import annotations

import json
import logging
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import urlsplit, urlunsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.delivery_review import is_safe_event_id  # noqa: E402
from context.file_io import atomic_write_json  # noqa: E402

LOGGER = logging.getLogger(__name__)

#: 状态文件 schema；不兼容时直接报错，不猜字段。
STATE_SCHEMA = 'v4.31-v3-takeover-state-v0.1'
#: V4 侧 event_id 前缀：与 V4 原生事件、V3 event_id 都不冲突。
EVENT_ID_PREFIX = 'v3_'
#: 只有 ``ok`` 算“已迁移”，``failed`` / ``timeout`` 允许 ``--resume`` 重试。
DONE_STATUSES = ('ok',)

#: 坏数据分类：写进扫描报告与状态旁路，不丢样本。
SKIP_MISSING_TITLE = 'missing_title'
SKIP_MISSING_URL = 'missing_url'
SKIP_INVALID_URL = 'invalid_url'
SKIP_UNSUPPORTED_URL = 'unsupported_url'
SKIP_DUPLICATE_URL = 'duplicate_url'
SKIP_UNSAFE_EVENT_ID = 'unsafe_event_id'

_TZ = timezone(timedelta(hours=8))
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

#: 一个 topic 只取一条代表证据：有发布时间的优先，其次最早出现，最后按 id 稳定排序。
_CANDIDATE_SQL = """
SELECT topic_id, topic_title, topic_first_seen, topic_last_seen, topic_event_id,
       evidence_id, platform, evidence_kind, evidence_title, url, published_at
FROM (
    SELECT t.topic_id AS topic_id,
           COALESCE(t.title, '') AS topic_title,
           COALESCE(t.first_seen_at, '') AS topic_first_seen,
           COALESCE(t.last_seen_at, '') AS topic_last_seen,
           COALESCE(t.event_id, '') AS topic_event_id,
           e.evidence_id AS evidence_id,
           COALESCE(e.platform, '') AS platform,
           COALESCE(e.kind, '') AS evidence_kind,
           COALESCE(e.title, '') AS evidence_title,
           COALESCE(e.url, '') AS url,
           COALESCE(e.published_at, '') AS published_at,
           ROW_NUMBER() OVER (
               PARTITION BY t.topic_id
               ORDER BY (COALESCE(TRIM(e.published_at), '') = '') ASC,
                        COALESCE(e.first_seen_at, '') ASC,
                        e.evidence_id ASC
           ) AS rn
    FROM topic AS t
    JOIN topic_member AS m ON m.topic_id = t.topic_id
    JOIN evidence AS e ON e.evidence_id = m.evidence_id
    WHERE COALESCE(m.active, 1) = 1
)
WHERE rn = 1
"""


class BridgeError(RuntimeError):
    """V3 资产桥的失败；调用方据此给出可操作的错误，而不是继续猜测。"""


class StateError(BridgeError):
    """状态文件不可用：损坏状态不能当成“没有跑过”，否则会重复花钱。"""


def now_iso() -> str:
    return datetime.now(_TZ).isoformat(timespec='seconds')


def parse_iso(value: Any) -> datetime | None:
    """尽力解析 ISO 时间；解析失败返回 ``None``（坏时间不阻断扫描）。"""
    text = str(value or '').strip()
    if not text:
        return None
    if text.endswith(('Z', 'z')):
        text = text[:-1] + '+00:00'
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def coerce_since(since: Any) -> datetime | None:
    """把 ``--since`` 归一成 UTC 时间；纯日期按当天 0 点（UTC）处理。"""
    if since is None or since == '':
        return None
    if isinstance(since, datetime):
        parsed = since
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    parsed = parse_iso(since)
    if parsed is None:
        raise ValueError(f'since 不是合法的 ISO 时间：{since!r}')
    return parsed


def normalize_url(url: str) -> str:
    """URL 归一：scheme/host 小写、去掉默认端口、去尾斜杠、去 fragment。

    query 保留（不同 query 可能是不同页面），只做跨 topic 去重需要的保守归整；
    不跟踪跳转、不改写路径，避免把不同来源误合并。
    """
    text = str(url or '').strip()
    if not text:
        raise ValueError('URL 为空')
    parts = urlsplit(text)
    scheme = (parts.scheme or '').lower()
    if scheme not in ('http', 'https'):
        raise ValueError(f'非 http(s) URL：{text[:80]}')
    if not parts.hostname:
        raise ValueError(f'URL 缺少主机名：{text[:80]}')
    netloc = parts.netloc.lower()
    if scheme == 'https' and netloc.endswith(':443'):
        netloc = netloc[:-4]
    if scheme == 'http' and netloc.endswith(':80'):
        netloc = netloc[:-3]
    path = parts.path.rstrip('/') or '/'
    return urlunsplit((scheme, netloc, path, parts.query, ''))


def open_readonly(db_path: str | Path) -> sqlite3.Connection:
    """以 ``mode=ro`` 打开 V3 库；写操作会被 SQLite 直接拒绝。"""
    path = Path(db_path)
    if not path.is_file():
        raise BridgeError(f'V3 数据库不存在：{path}')
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)
    except sqlite3.Error as exc:  # pragma: no cover - 依赖文件系统/驱动异常
        raise BridgeError(f'无法只读打开 V3 数据库 {path}：{exc}') from exc
    conn.row_factory = sqlite3.Row
    return conn


@dataclass(frozen=True)
class Candidate:
    """一条可交给 V4 研究的 V3 历史线索。"""

    event_id: str
    title: str
    url: str
    published_at: str = ''
    source: str = ''
    topic_id: str = ''
    evidence_id: str = ''
    evidence_kind: str = ''
    v3_event_id: str = ''
    first_seen_at: str = ''
    last_seen_at: str = ''

    def as_dict(self) -> dict[str, Any]:
        return {
            'event_id': self.event_id, 'title': self.title, 'url': self.url,
            'published_at': self.published_at, 'source': self.source,
            'topic_id': self.topic_id, 'evidence_id': self.evidence_id,
            'evidence_kind': self.evidence_kind, 'v3_event_id': self.v3_event_id,
            'first_seen_at': self.first_seen_at, 'last_seen_at': self.last_seen_at,
        }


@dataclass(frozen=True)
class SkippedRow:
    """被跳过的坏数据：保留定位信息，便于回到 V3 复核。"""

    table: str
    row_id: str
    reason: str
    detail: str = ''

    def as_dict(self) -> dict[str, Any]:
        return {'table': self.table, 'row_id': self.row_id,
                'reason': self.reason, 'detail': self.detail}


@dataclass
class CandidateScan:
    """一次候选扫描的结果：候选 + 坏数据 + 统计口径。"""

    candidates: list[Candidate] = field(default_factory=list)
    skipped: list[SkippedRow] = field(default_factory=list)
    scanned: int = 0
    outside_since: int = 0
    skipped_total: int = 0
    database: str = ''

    def skip_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self.skipped:
            counts[item.reason] = counts.get(item.reason, 0) + 1
        return counts

    def as_dict(self) -> dict[str, Any]:
        return {
            'database': self.database,
            'candidate_count': len(self.candidates),
            'scanned': self.scanned,
            'outside_since': self.outside_since,
            'skipped_total': self.skipped_total,
            'skipped_truncated': self.skipped_total > len(self.skipped),
            'skip_counts': self.skip_counts(),
            'skipped': [item.as_dict() for item in self.skipped],
            'candidates': [item.as_dict() for item in self.candidates],
        }


def _clean(value: Any) -> str:
    return str(value or '').strip()


def _event_id_for(topic_id: str) -> str:
    return f'{EVENT_ID_PREFIX}{topic_id}'.strip()


def _order_key(item: tuple[datetime | None, sqlite3.Row]) -> tuple[int, datetime]:
    """按 last_seen 降序：能解析的在前（新的优先），解析不了的排最后。"""
    moment, _row = item
    return (1, moment) if moment is not None else (0, _EPOCH)


def scan_candidates(db_path: str | Path, *, limit: int = 20, since: Any = None,
                    max_skipped: int = 200,
                    topic_ids: Sequence[str] | None = None) -> CandidateScan:
    """只读扫描 V3 候选项。

    :param limit: 最多返回多少条**可用**候选（去重、过滤之后）。
    :param since: 只取 ``topic.last_seen_at >= since`` 的线索；``None`` 表示全量。
    :param max_skipped: 坏数据最多记录多少条明细（计数仍是全量）。
    """
    if limit is None or int(limit) < 0:
        raise ValueError(f'limit 必须是非负整数：{limit!r}')
    limit = int(limit)
    allowed_topics = {str(item) for item in (topic_ids or ()) if str(item)}
    since_at = coerce_since(since)
    scan = CandidateScan(database=str(Path(db_path)))
    if limit == 0:
        return scan

    conn = open_readonly(db_path)
    try:
        try:
            rows = list(conn.execute(_CANDIDATE_SQL))
        except sqlite3.Error as exc:
            raise BridgeError(f'读取 V3 topic/evidence 失败（{db_path}）：{exc}') from exc
    finally:
        conn.close()

    records: list[tuple[datetime | None, sqlite3.Row]] = [
        (parse_iso(row['topic_last_seen']), row) for row in rows]
    # 先按 topic_id 稳定排序，再按时间降序排序，保证同一时间戳的顺序可复现。
    records.sort(key=lambda item: item[1]['topic_id'])
    records.sort(key=_order_key, reverse=True)

    seen_urls: dict[str, str] = {}

    def skip(table: str, row_id: str, reason: str, detail: str = '') -> None:
        scan.skipped_total += 1
        if len(scan.skipped) < max_skipped:
            scan.skipped.append(SkippedRow(table, row_id, reason, detail))

    for last_seen, row in records:
        if since_at is not None and last_seen is not None and last_seen < since_at:
            scan.outside_since += 1
            continue
        scan.scanned += 1
        topic_id = _clean(row['topic_id'])
        if allowed_topics and topic_id not in allowed_topics:
            continue
        evidence_id = _clean(row['evidence_id'])
        # 标题只做空白归一（换行/制表符不进入命令行参数），不改字。
        title = ' '.join((_clean(row['topic_title'])
                          or _clean(row['evidence_title'])).split())
        if not title:
            skip('topic', topic_id, SKIP_MISSING_TITLE,
                 f'evidence {evidence_id} 标题也为空')
            continue
        raw_url = _clean(row['url'])
        if not raw_url:
            skip('evidence', evidence_id, SKIP_MISSING_URL,
                 f'topic {topic_id} 的代表证据没有 URL')
            continue
        if ',' in raw_url:
            # v4_e2e_run.py 的 --urls 是逗号分隔；带逗号的 URL 会被截断，直接跳过。
            skip('evidence', evidence_id, SKIP_UNSUPPORTED_URL,
                 f'URL 含逗号，V4 入口 --urls 会按逗号切分：{raw_url[:120]}')
            continue
        try:
            url_key = normalize_url(raw_url)
        except ValueError as exc:
            skip('evidence', evidence_id, SKIP_INVALID_URL, str(exc))
            continue
        event_id = _event_id_for(topic_id)
        if not is_safe_event_id(event_id):
            skip('topic', topic_id, SKIP_UNSAFE_EVENT_ID, event_id)
            continue
        if url_key in seen_urls:
            skip('topic', topic_id, SKIP_DUPLICATE_URL,
                 f'与 {seen_urls[url_key]} 同 URL：{url_key}')
            continue
        seen_urls[url_key] = event_id
        scan.candidates.append(Candidate(
            event_id=event_id,
            title=title,
            url=raw_url,
            published_at=_clean(row['published_at']),
            source=_clean(row['platform']),
            topic_id=topic_id,
            evidence_id=evidence_id,
            evidence_kind=_clean(row['evidence_kind']),
            v3_event_id=_clean(row['topic_event_id']),
            first_seen_at=_clean(row['topic_first_seen']),
            last_seen_at=_clean(row['topic_last_seen']),
        ))
        if len(scan.candidates) >= limit:
            break
    return scan


def list_candidates(db_path: str | Path, *, limit: int = 20,
                    since: Any = None,
                    topic_ids: Sequence[str] | None = None) -> list[Candidate]:
    """只读列出候选；坏数据记录到日志（详细清单用 :func:`scan_candidates`）。"""
    scan = scan_candidates(db_path, limit=limit, since=since, topic_ids=topic_ids)
    if scan.skipped_total:
        LOGGER.warning('V3 候选扫描跳过 %d 条坏数据：%s',
                       scan.skipped_total, scan.skip_counts())
    return list(scan.candidates)


# ---------------------------------------------------------------------------
# 接管状态文件
# ---------------------------------------------------------------------------


def new_state() -> dict[str, Any]:
    return {'schema': STATE_SCHEMA, 'updated_at': '', 'database': '',
            'out_dir': '', 'entries': {}}


def load_state(state_path: str | Path) -> dict[str, Any]:
    """读取状态文件；不存在返回空骨架，损坏/未知 schema 抛 :class:`StateError`。"""
    path = Path(state_path)
    if not path.is_file():
        return new_state()
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise StateError(f'状态文件不可读或不是合法 JSON：{path}') from exc
    if not isinstance(payload, dict):
        raise StateError(f'状态文件必须是 JSON 对象：{path}')
    schema = payload.get('schema')
    if schema != STATE_SCHEMA:
        raise StateError(f'未知状态文件 schema：{schema!r}（期望 {STATE_SCHEMA}）')
    entries = payload.get('entries')
    if not isinstance(entries, dict):
        raise StateError(f'状态文件 entries 必须是对象：{path}')
    payload['entries'] = {str(key): value for key, value in entries.items()
                          if isinstance(value, dict)}
    return payload


def load_entries(state_path: str | Path) -> dict[str, dict[str, Any]]:
    return dict(load_state(state_path).get('entries') or {})


def load_done(state_path: str | Path) -> set[str]:
    """已迁移（``status == 'ok'``）的 event_id 集合。"""
    entries = load_entries(state_path)
    return {event_id for event_id, entry in entries.items()
            if str(entry.get('status') or '') in DONE_STATUSES}


def record_entry(entries: Mapping[str, Any], candidate: Candidate, *, status: str,
                 at: str | None = None, cost_cny: float | None = None,
                 result: Mapping[str, Any] | None = None,
                 error: str = '') -> dict[str, Any]:
    """把一次迁移结果写进 ``entries``（调用方负责随后 :func:`save_state`）。"""
    if status not in ('ok', 'failed', 'timeout'):
        raise ValueError(f'未知迁移状态：{status!r}')
    previous = entries.get(candidate.event_id)
    attempts = int((previous or {}).get('attempts') or 0) + 1
    entry = {
        'event_id': candidate.event_id,
        'title': candidate.title,
        'url': candidate.url,
        'source': candidate.source,
        'published_at': candidate.published_at,
        'v3_topic_id': candidate.topic_id,
        'v3_evidence_id': candidate.evidence_id,
        'status': status,
        'at': at or now_iso(),
        'attempts': attempts,
        'cost_cny': (round(float(cost_cny), 6)
                     if isinstance(cost_cny, (int, float)) else None),
        'result': dict(result or {}),
        'error': str(error or ''),
    }
    entries[candidate.event_id] = entry  # type: ignore[index]
    return entry


def save_state(state_path: str | Path, entries: Mapping[str, Any], *,
               database: str = '', out_dir: str = '',
               extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """原子写状态文件；已迁移 event_id、时间、结果都在里面。"""
    payload = new_state()
    payload.update(updated_at=now_iso(), database=str(database),
                   out_dir=str(out_dir),
                   entries={str(key): dict(value)
                            for key, value in entries.items()
                            if isinstance(value, Mapping)})
    if extra:
        for key, value in extra.items():
            if key in ('schema', 'entries'):
                continue
            payload[key] = value
    atomic_write_json(Path(state_path), payload)
    return payload


def iter_candidates(db_path: str | Path, *, limit: int = 20,
                    since: Any = None) -> Iterable[Candidate]:
    """与 :func:`list_candidates` 等价的生成器形式。"""
    yield from list_candidates(db_path, limit=limit, since=since)
