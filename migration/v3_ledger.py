"""V3 游戏 topic 继承台账：30 个候选，每一个都有状态。

这个模块回答一个此前只能靠口头回答的问题：「V3 的游戏 topic 到底继承了多少、
剩下的为什么没继承」。它把候选池里**每一条**都落成一个可解释的状态，而不是
再写一句「21 个文本 + 9 个视频」。

硬边界与 :mod:`migration.v3_bridge` 一致：

- V3 数据库**只读**（``mode=ro``）；本模块没有写连接，也不写 ``data/v3``；
- 状态来自调用方传入的 V4 接管 state 文件，台账只读它们，不改写；
- 坏数据（缺标题/缺 URL/非 http(s) URL/坏 state/库内查不到的 topic）
  **记录并继续**，不抛异常、不伪造状态、不静默丢样本。

状态定义（互斥，按判定顺序）：

``inherited``
    该 topic 在某个 takeover state 里有条目且 ``status == ok``：V4 已经真正
    研究并交付过（``failed`` / ``timeout`` 不算继承成功）。
``excluded_unsupported``
    URL 是**视频页**（B 站 ``/video/``、贴吧视频帖、YouTube watch 等）：
    V4 当前的文本取证管线拿不到正文，明确不接管，也不伪造事实。
``excluded_duplicate``
    归一化 URL 与「已继承的 topic」或「池内更早的一条」相同：同一来源只算一次。
``pending``
    其余：还没跑过（或上次不是 ok），是下一轮真正要处理的清单。

判定只看页面的**类型与 URL**，不靠标题猜：视频判定只用域名 + 路径，重复判定只用
:func:`migration.v3_bridge.normalize_url` 归一后的 URL。任何一条结论都能回到
V3 的 ``topic_id`` / ``evidence_id`` 和具体的 state 文件复核。

用法::

    from migration.v3_ledger import build_ledger
    ledger = build_ledger('data/v3/agent.sqlite3',
                          ['docs_local/evaluations/v4.34-takeover-game/state.json'],
                          game_only=True)
    print(ledger.counts(), ledger.pending())
"""
from __future__ import annotations

import json
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from migration.v3_bridge import (  # noqa: E402
    BridgeError,
    StateError,
    load_entries,
    normalize_url,
    open_readonly,
)

LEDGER_SCHEMA = 'v4.36-v3-ledger-v0.1'

#: 四个互斥状态；顺序就是判定顺序，也是报告里的展示顺序。
STATUS_INHERITED = 'inherited'
STATUS_EXCLUDED_UNSUPPORTED = 'excluded_unsupported'
STATUS_EXCLUDED_DUPLICATE = 'excluded_duplicate'
STATUS_PENDING = 'pending'
STATUSES = (STATUS_INHERITED, STATUS_EXCLUDED_UNSUPPORTED,
            STATUS_EXCLUDED_DUPLICATE, STATUS_PENDING)
STATUS_LABELS = {
    STATUS_INHERITED: '已继承',
    STATUS_EXCLUDED_UNSUPPORTED: '排除·不支持',
    STATUS_EXCLUDED_DUPLICATE: '排除·URL 重复',
    STATUS_PENDING: '待处理',
}

#: V3 里的「游戏渠道」。台账的候选池来自这些渠道；game_only 只影响不传候选池时的枚举。
GAME_PLATFORMS = ('gamemedia', 'taptap', 'bilibili', 'tieba')

#: 视频页判定：域名 → 路径前缀。只认页面类型，不看标题、不看正文。
_VIDEO_HOSTS: dict[str, tuple[str, ...]] = {
    'bilibili.com': ('/video/', '/bangumi/play/'),
    'b23.tv': ('/',),
    'youtube.com': ('/watch', '/shorts/', '/embed/'),
    'youtu.be': ('/',),
    'douyin.com': ('/video/',),
    'iesdouyin.com': ('/share/video/',),
    'kuaishou.com': ('/short-video/',),
    'v.qq.com': ('/x/', '/page/'),
    'iqiyi.com': ('/v_',),
    'youku.com': ('/v_',),
}

#: 平台 → 证据类型里出现这些词也算视频证据（贴吧「视频帖」只有 kind 能区分）。
_VIDEO_KINDS = ('video', 'short_video', 'ugc_video')

_TZ = timezone(timedelta(hours=8))

#: 一个 topic 的代表证据：有 published_at 优先、最早出现优先、最后按 id 稳定排序。
#: 与 :mod:`migration.v3_bridge` 的候选选择口径一致，便于和接管状态逐条对账。
_TOPIC_SQL = """
SELECT topic_id, topic_title, last_seen, first_seen, topic_event_id,
       evidence_id, platform, kind, evidence_title, url, published_at, body_len
FROM (
    SELECT t.topic_id AS topic_id,
           COALESCE(t.title, '') AS topic_title,
           COALESCE(t.last_seen_at, '') AS last_seen,
           COALESCE(t.first_seen_at, '') AS first_seen,
           COALESCE(t.event_id, '') AS topic_event_id,
           e.evidence_id AS evidence_id,
           COALESCE(e.platform, '') AS platform,
           COALESCE(e.kind, '') AS kind,
           COALESCE(e.title, '') AS evidence_title,
           COALESCE(e.url, '') AS url,
           COALESCE(e.published_at, '') AS published_at,
           LENGTH(COALESCE(e.body, '')) AS body_len,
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


class LedgerError(RuntimeError):
    """台账无法建立（库不存在/不可读）：给出可操作的错误，而不是交一张空表。"""


def now_iso() -> str:
    return datetime.now(_TZ).isoformat(timespec='seconds')


def _clean(value: Any) -> str:
    return str(value or '').strip()


def event_id_for(topic_id: str) -> str:
    """与 :mod:`migration.v3_bridge` 相同的 event_id 派生规则（``v3_<topic_id>``）。"""
    return f'v3_{_clean(topic_id)}'


def video_reason(url: str, *, platform: str = '', kind: str = '') -> str:
    """判定 URL 是不是视频页；是则返回人读原因，不是返回空串。

    只看域名与路径（以及贴吧/平台的 ``kind`` 是否为视频），不猜标题：
    同一个 host 的图文页不会被误判成视频，反之亦然。
    """
    text = _clean(url)
    kind_text = _clean(kind).lower()
    platform_text = _clean(platform).lower()
    if text:
        try:
            parts = urlsplit(text)
        except ValueError:
            parts = None
        if parts is not None:
            host = (parts.hostname or '').lower()
            raw_path = parts.path or '/'
            path = raw_path.lower()
            for domain, prefixes in _VIDEO_HOSTS.items():
                if host == domain or host.endswith('.' + domain):
                    if not prefixes or any(path.startswith(item) for item in prefixes):
                        return f'视频页：{domain}{raw_path[:48]}'
                    break
            if 'tieba.baidu.com' in host and any(word in kind_text for word in _VIDEO_KINDS):
                return '贴吧视频帖（evidence.kind 标为视频）'
    if any(word in kind_text for word in _VIDEO_KINDS) and platform_text in GAME_PLATFORMS:
        return f'视频证据（{platform_text} kind={kind_text}）'
    return ''


def pool_ids(pool: Iterable[Any]) -> list[str]:
    """把候选池归成 topic_id 列表：保序、去重、容忍 ``[id, title, url]`` 与字典两种写法。"""
    result: list[str] = []
    seen: set[str] = set()
    for item in pool or ():
        topic_id = ''
        if isinstance(item, Mapping):
            topic_id = _clean(item.get('topic_id') or item.get('v3_topic_id')
                              or item.get('event_id') or '')
            if topic_id.startswith('v3_'):
                topic_id = topic_id[3:]
        elif isinstance(item, (list, tuple)) and item:
            topic_id = _clean(item[0])
        elif isinstance(item, str):
            topic_id = _clean(item)
        if topic_id.startswith('v3_'):
            topic_id = topic_id[3:]
        if not topic_id or topic_id in seen:
            continue
        seen.add(topic_id)
        result.append(topic_id)
    return result


def read_pool_file(path: str | Path) -> list[str]:
    """读候选池文件；支持 ``[[topic_id, title, url], ...]`` 与 ``{"topic_ids": [...]}``。"""
    target = Path(path)
    if not target.is_file():
        raise LedgerError(f'候选池文件不存在：{target}')
    try:
        payload = json.loads(target.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise LedgerError(f'候选池文件不可读或不是合法 JSON：{target}') from exc
    if isinstance(payload, Mapping):
        payload = payload.get('topic_ids') or payload.get('candidates') or []
    if not isinstance(payload, (list, tuple)):
        raise LedgerError(f'候选池必须是数组：{target}')
    return pool_ids(payload)


@dataclass(frozen=True)
class LedgerRow:
    """一条候选的状态；``evidence`` 是可复核的判定依据（不是文案）。"""

    topic_id: str
    title: str
    url: str
    status: str
    evidence: dict[str, Any]
    event_id: str = ''
    platform: str = ''
    kind: str = ''

    def as_dict(self) -> dict[str, Any]:
        return {
            'topic_id': self.topic_id,
            'title': self.title,
            'url': self.url,
            'status': self.status,
            'event_id': self.event_id,
            'platform': self.platform,
            'kind': self.kind,
            'evidence': dict(self.evidence),
        }


@dataclass
class Ledger:
    """一次台账构建的结果：逐条状态 + 口径 + 读过的 state + 坏数据记录。"""

    rows: list[LedgerRow] = field(default_factory=list)
    database: str = ''
    game_only: bool = True
    pool_path: str = ''
    pool_size: int = 0
    states: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    generated_at: str = ''

    def counts(self) -> dict[str, int]:
        """各状态计数；四个状态都在，缺的是 0，不会缺字段。"""
        counts = {status: 0 for status in STATUSES}
        for row in self.rows:
            counts[row.status] = counts.get(row.status, 0) + 1
        counts['total'] = len(self.rows)
        return counts

    def by_status(self, status: str) -> list[LedgerRow]:
        return [row for row in self.rows if row.status == status]

    def pending(self) -> list[LedgerRow]:
        """下一轮真正要处理的清单（不含已排除的）。"""
        return self.by_status(STATUS_PENDING)

    def as_dict(self) -> dict[str, Any]:
        return {
            'schema': LEDGER_SCHEMA,
            'generated_at': self.generated_at or now_iso(),
            'database': self.database,
            'game_only': self.game_only,
            'pool': {'path': self.pool_path, 'size': self.pool_size},
            'states': [dict(info) for info in self.states],
            'counts': self.counts(),
            'errors': [dict(item) for item in self.errors],
            'rows': [row.as_dict() for row in self.rows],
        }

    def as_json(self, *, indent: int = 2) -> str:
        return json.dumps(self.as_dict(), ensure_ascii=False, indent=indent)


# ---------------------------------------------------------------------------
# 读 V3（只读）
# ---------------------------------------------------------------------------


def read_topics(db_path: str | Path, *, topic_ids: Sequence[str] | None = None,
                game_only: bool = True) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """只读读出代表证据行；返回 ``(rows, errors)``，坏行记录而不抛异常。

    - 传 ``topic_ids`` 时按给定顺序过滤（池外 topic 不会出现）；
    - 不传时 ``game_only=True`` 只留游戏渠道（gamemedia/taptap/bilibili/tieba）。
    """
    allowed = [str(item) for item in (topic_ids or ()) if str(item)]
    allowed_set = set(allowed)
    rows: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    try:
        conn = open_readonly(db_path)
    except BridgeError as exc:
        raise LedgerError(str(exc)) from exc
    try:
        try:
            records = [dict(item) for item in conn.execute(_TOPIC_SQL)]
        except sqlite3.Error as exc:
            raise LedgerError(f'读取 V3 topic/evidence 失败（{db_path}）：{exc}') from exc
    finally:
        conn.close()

    by_id = {row['topic_id']: row for row in records}
    if allowed_set:
        for topic_id in allowed:
            row = by_id.get(topic_id)
            if row is not None:
                rows.append(row)
                continue
            errors.append({'kind': 'topic_missing', 'ref': topic_id,
                           'detail': '候选池里有、V3 库当前快照里查不到（或没有 active 证据）'})
            rows.append({'topic_id': topic_id, 'missing': True})
        return rows, errors

    for row in sorted(records, key=lambda item: item['topic_id']):
        if game_only and _clean(row.get('platform')) not in GAME_PLATFORMS:
            continue
        rows.append(row)
    return rows, errors


# ---------------------------------------------------------------------------
# 读 takeover state（只读）
# ---------------------------------------------------------------------------


def collect_states(states: Any) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]],
                                         list[dict[str, Any]]]:
    """把 ``states`` 归一成 ``(entries, infos, errors)``，坏文件记录后继续。

    ``states`` 接受：state 文件路径（str/Path）、已经读好的 state 载荷
    （带 ``entries`` 的字典）、entries 字典本身，或它们的可迭代集合。
    """
    entries: dict[str, dict[str, Any]] = {}
    infos: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    if states is None:
        return entries, infos, errors
    items: list[Any]
    if isinstance(states, (str, Path)) or isinstance(states, Mapping):
        items = [states]
    else:
        items = list(states)

    for item in items:
        label = ''
        payload: Mapping[str, Any] | None = None
        if isinstance(item, (str, Path)):
            label = str(Path(item))
            try:
                payload = {'entries': load_entries(item)}
            except StateError as exc:
                errors.append({'kind': 'bad_state', 'ref': label, 'detail': str(exc)})
                infos.append({'path': label, 'entries': 0, 'ok': 0, 'error': str(exc)})
                continue
        elif isinstance(item, Mapping):
            if 'entries' in item:
                label = _clean(item.get('path') or item.get('state') or '<inline-state>')
                raw_entries = item.get('entries')
                payload = {'entries': raw_entries if isinstance(raw_entries, Mapping) else {}}
                if not isinstance(raw_entries, Mapping):
                    errors.append({'kind': 'bad_state', 'ref': label,
                                   'detail': 'entries 不是对象'})
            else:
                label = '<inline-entries>'
                payload = {'entries': item}
        else:
            errors.append({'kind': 'bad_state', 'ref': repr(item), 'detail': '不支持的 state 类型'})
            continue

        loaded = dict(payload.get('entries') or {})
        ok = 0
        for event_id, entry in loaded.items():
            if not isinstance(entry, Mapping):
                errors.append({'kind': 'bad_entry', 'ref': f'{label}:{event_id}',
                               'detail': '条目不是对象，已跳过'})
                continue
            key = _clean(event_id) or _clean(entry.get('event_id'))
            if not key:
                errors.append({'kind': 'bad_entry', 'ref': label,
                               'detail': '条目缺 event_id，已跳过'})
                continue
            status = _clean(entry.get('status'))
            if status == 'ok':
                ok += 1
            previous = entries.get(key)
            if previous is not None:
                previous_status = _clean(previous.get('status'))
                if previous_status != status:
                    errors.append({
                        'kind': 'state_conflict', 'ref': key,
                        'detail': f'同一 event_id 在两个 state 里状态不同：'
                                  f'{previous.get("_state")} {previous_status} / '
                                  f'{label} {status}；按 ok 优先保留',
                    })
                    if previous_status == 'ok':
                        continue
            entry = dict(entry)
            entry['_state'] = label
            entries[key] = entry
        infos.append({'path': label, 'entries': len(loaded), 'ok': ok, 'error': ''})
    return entries, infos, errors


def _inherited_index(entries: Mapping[str, Mapping[str, Any]]) -> tuple[dict[str, str],
                                                                        dict[str, str]]:
    """``ok`` 条目 → ``(topic_id → event_id, 归一化 URL → topic_id)``。"""
    by_topic: dict[str, str] = {}
    by_url: dict[str, str] = {}
    for event_id, entry in entries.items():
        if _clean(entry.get('status')) != 'ok':
            continue
        topic_id = _clean(entry.get('v3_topic_id'))
        if not topic_id and event_id.startswith('v3_'):
            topic_id = event_id[3:]
        if not topic_id:
            continue
        if topic_id in by_topic:
            continue
        by_topic[topic_id] = event_id
        raw_url = _clean(entry.get('url'))
        if raw_url:
            try:
                by_url.setdefault(normalize_url(raw_url), topic_id)
            except ValueError:
                pass
    return by_topic, by_url


# ---------------------------------------------------------------------------
# 建台账
# ---------------------------------------------------------------------------


def _row_for_topic(topic: Mapping[str, Any], *, status: str, evidence: dict[str, Any]) -> LedgerRow:
    title = ' '.join(_clean(topic.get('topic_title') or topic.get('evidence_title')).split())
    return LedgerRow(
        topic_id=_clean(topic.get('topic_id')),
        title=title,
        url=_clean(topic.get('url')),
        status=status,
        evidence=evidence,
        event_id=event_id_for(_clean(topic.get('topic_id'))),
        platform=_clean(topic.get('platform')),
        kind=_clean(topic.get('kind')),
    )


def build_ledger(db_path: str | Path, states: Any, *, game_only: bool = True,
                 pool: Iterable[Any] | None = None) -> Ledger:
    """对候选池里的每个 V3 游戏 topic 输出一条带状态、可解释的台账记录。

    :param db_path: V3 库路径（只读打开）。
    :param states: takeover state 的路径/载荷/entries；坏文件记录后继续。
    :param game_only: 不传 ``pool`` 时只枚举游戏渠道 topic。
    :param pool: 候选池（topic_id 列表，或 ``[[id, title, url], ...]``）；
                 不传则按 ``game_only`` 从库里枚举。
    """
    entries, state_infos, errors = collect_states(states)
    inherited_topics, inherited_urls = _inherited_index(entries)

    ids = pool_ids(pool) if pool is not None else None
    ledger = Ledger(database=str(Path(db_path)), game_only=bool(game_only),
                    states=state_infos, errors=errors, generated_at=now_iso())
    if ids is not None:
        ledger.pool_size = len(ids)

    rows, read_errors = read_topics(db_path, topic_ids=ids, game_only=game_only)
    ledger.errors.extend(read_errors)

    claims: dict[str, str] = {}  # 归一化 URL → 占用它的 topic_id
    for topic in rows:
        topic_id = _clean(topic.get('topic_id'))
        if not topic_id:
            continue
        if topic.get('missing'):
            ledger.rows.append(LedgerRow(
                topic_id=topic_id, title='', url='', status=STATUS_PENDING,
                evidence={'reason': 'topic_missing',
                          'detail': '候选池里有、V3 库当前快照里查不到（或没有 active 证据）'}))
            continue

        url = _clean(topic.get('url'))
        platform = _clean(topic.get('platform'))
        kind = _clean(topic.get('kind'))
        state_entry = entries.get(event_id_for(topic_id), {})
        state_status = _clean(state_entry.get('status'))
        url_key = ''
        url_error = ''
        if url:
            try:
                url_key = normalize_url(url)
            except ValueError as exc:
                url_error = str(exc)

        evidence: dict[str, Any] = {
            'evidence_id': _clean(topic.get('evidence_id')),
            'platform': platform,
            'kind': kind,
            'url': url,
            'url_key': url_key,
            'body_len': int(topic.get('body_len') or 0),
            'topic_last_seen': _clean(topic.get('last_seen')),
            'state_path': _clean(state_entry.get('_state')),
            'state_status': state_status,
            'state_at': _clean(state_entry.get('at')),
        }
        if state_entry:
            evidence['state_url'] = _clean(state_entry.get('url'))
            state_result = state_entry.get('result')
            if isinstance(state_result, Mapping):
                evidence['state_facts'] = _clean(state_result.get('facts'))
                evidence['state_delivery'] = _clean(state_result.get('delivery'))
            if url and evidence['state_url']:
                try:
                    evidence['url_matches_state'] = (
                        normalize_url(evidence['state_url']) == url_key)
                except ValueError:
                    evidence['url_matches_state'] = None

        if topic_id in inherited_topics:
            evidence['reason'] = 'state_ok'
            evidence['detail'] = (
                f'接管 state 里 status=ok（{evidence["state_at"] or "时间未记录"}，'
                f'facts {evidence.get("state_facts") or "-"}）'
            )
            ledger.rows.append(_row_for_topic(topic, status=STATUS_INHERITED,
                                              evidence=evidence))
            if url_key:
                claims.setdefault(url_key, topic_id)
            continue

        video = video_reason(url, platform=platform, kind=kind)
        if video:
            evidence['reason'] = 'video_url'
            evidence['detail'] = (f'{video}；无文章正文，V4 文本管线明确不接管，不伪造事实')
            ledger.rows.append(_row_for_topic(topic, status=STATUS_EXCLUDED_UNSUPPORTED,
                                              evidence=evidence))
            continue

        if not url:
            evidence['reason'] = 'missing_url'
            evidence['detail'] = '代表证据没有 URL，无法接管也无法判定页面类型'
            ledger.rows.append(_row_for_topic(topic, status=STATUS_PENDING, evidence=evidence))
            continue
        if url_error:
            evidence['reason'] = 'invalid_url'
            evidence['detail'] = f'URL 不合法（{url_error}），需要人工确认'
            ledger.rows.append(_row_for_topic(topic, status=STATUS_PENDING, evidence=evidence))
            continue

        if url_key in inherited_urls:
            owner = inherited_urls[url_key]
            evidence['reason'] = 'duplicate_url'
            evidence['detail'] = f'与已继承的 {owner} 同 URL（归一化后）：{url_key}'
            ledger.rows.append(_row_for_topic(topic, status=STATUS_EXCLUDED_DUPLICATE,
                                              evidence=evidence))
            continue
        if url_key in claims:
            evidence['reason'] = 'duplicate_in_pool'
            evidence['detail'] = f'与池内更早的 {claims[url_key]} 同 URL：{url_key}'
            ledger.rows.append(_row_for_topic(topic, status=STATUS_EXCLUDED_DUPLICATE,
                                              evidence=evidence))
            continue

        claims[url_key] = topic_id
        if state_status and state_status != 'ok':
            evidence['reason'] = f'state_{state_status}'
            evidence['detail'] = f'接管 state 里 status={state_status}，需要重试'
        else:
            evidence['reason'] = 'no_takeover_state'
            evidence['detail'] = '还没有接管记录'
        ledger.rows.append(_row_for_topic(topic, status=STATUS_PENDING, evidence=evidence))

    return ledger
