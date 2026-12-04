"""跨平台事件追踪：把多个平台的观察压成一条可复核的时间线。

本模块只做三件事：

1. 定义一条观察的契约（平台、URL、标题、采集时间、发布时间、信号类型、
   正文/摘要指纹、备注），非法输入直接报错，不制造「差不多能用」的条目；
2. 按有效时间（``published_at``，缺失时退回 ``observed_at``）排序、按 URL 去重，
   统计平台分布、时间跨度与异常；
3. 用「相邻时间差 + 簇内条数」的启发式给出阶段候选
   （首发 / 扩散 / 峰值 / 衰减），并逐组写出判定依据。

它**不判断**：谁首发、内容真假、平台差异的原因、传播是否转化。阶段只是候选分组，
条数是「本次检索召回条数」而不是讨论量；任何结论都必须与模块里的局限一起阅读。

与 :mod:`research.lifecycle` 的分工：那一层回答「旧引文是否仍可见」，本层回答
「同一事件的观察按时间怎样分布」。两者都不改既有研究产出。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from context.file_io import atomic_write_text

#: 时间线 JSON 的 schema 标识；结构变化必须换版本号。
SCHEMA = 'research-cross-platform-timeline-v0.1'

#: 平台枚举（冻结）。``media`` 吸收四个 UGC 平台之外的所有公开网页来源。
PLATFORMS = ('taptap', 'bilibili', 'xiaohongshu', 'douyin', 'media')
PLATFORM_LABELS = {'taptap': 'TapTap', 'bilibili': 'B站', 'xiaohongshu': '小红书',
                   'douyin': '抖音', 'media': '媒体'}
#: 平台别名 → 规范值；只做同义归一，不猜测未知平台。
PLATFORM_ALIASES = {
    'taptap': 'taptap', 'taptap.cn': 'taptap', 'taptap.com': 'taptap',
    'b站': 'bilibili', 'bilibili': 'bilibili', '哔哩哔哩': 'bilibili', 'bili': 'bilibili',
    '小红书': 'xiaohongshu', 'xiaohongshu': 'xiaohongshu', 'xhs': 'xiaohongshu',
    '抖音': 'douyin', 'douyin': 'douyin',
    '媒体': 'media', 'media': 'media', 'news': 'media',
}
#: 结果 host 归属（后缀匹配，大小写不敏感）；未命中的 host 归 ``media``。
PLATFORM_HOSTS = (
    ('taptap.cn', 'taptap'), ('taptap.com', 'taptap'),
    ('bilibili.com', 'bilibili'), ('b23.tv', 'bilibili'),
    ('xiaohongshu.com', 'xiaohongshu'), ('xhslink.com', 'xiaohongshu'),
    ('douyin.com', 'douyin'), ('iesdouyin.com', 'douyin'),
)

#: 信号类型枚举（冻结）。它描述「这条内容是什么」，不描述可信度。
SIGNAL_TYPES = ('announcement', 'discussion', 'guide', 'creator_content', 'news')
SIGNAL_LABELS = {'announcement': '公告', 'discussion': '讨论', 'guide': '攻略/教程',
                 'creator_content': '创作者内容', 'news': '新闻'}

#: 阶段枚举（冻结）。每组只表示「在时间轴上所处的位置」，不表示因果。
STAGES = ('first', 'spread', 'peak', 'decay')
STAGE_LABELS = {'first': '首发', 'spread': '扩散', 'peak': '峰值', 'decay': '衰减'}

#: 相邻观察间隔超过该值即切断时间簇（小时）。
DEFAULT_BURST_GAP_HOURS = 48.0
#: 只有不少于该条数的时间簇才可能被判为峰值，避免把孤立条目硬说成峰值。
PEAK_MIN_COUNT = 2
#: 标题长度上限（字符）；超长由调用方截断并写备注，模块不静默截断证据。
MAX_TITLE_CHARS = 400
#: 无时区时间按东八区解释（只在 ``published_at`` 上允许，且会记录假设）。
DEFAULT_UTC_OFFSET = timedelta(hours=8)

_DIGEST_RE = re.compile(r'^sha256:[0-9a-f]{64}$')
_DATE_ONLY_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
_ALIAS_INDEX = {alias.lower(): platform for alias, platform in PLATFORM_ALIASES.items()}

OFFICIAL_HOSTS = ('hypergryph.com', 'hypergryph.net')
ANNOUNCEMENT_KEYWORDS = ('公告', '通知', '通讯', '正式发布', '上线公告', '停机维护')
GUIDE_KEYWORDS = ('攻略', '教程', '指南', '怎么', '如何', '一览', '合集', '汇总',
                  '测评', '评测', '解析', '介绍', '新手', '抽卡建议', '强度')
DISCUSSION_KEYWORDS = ('讨论', '热议', '争议', '观点', '评价', '评论', '玩家', '贴吧',
                       '论坛', '社区', '吐槽', '质疑', '投票', '怎么看', '值不值')
CREATOR_KEYWORDS = ('视频', '实况', '直播回放', '混剪', '剪辑', '手书', '绘画', '同人',
                    '二创', '翻唱', 'cos', '整活', '梗')

BOUNDARY = ('跨平台时间线是检索召回与人工整理的候选集合：条数是召回条数而不是讨论量，'
            '阶段是「相邻时间差 + 簇内条数」的启发式分组，不判断首发归属、真假、因果与转化。')

STAGE_RULE = (
    '阶段启发式（只作候选，且只使用有发布时间的条目）：(1) 按有效时间升序；最早时刻的一组记为「首发」；'
    f'(2) 其余观察按相邻间隔切簇，间隔超过 {DEFAULT_BURST_GAP_HOURS:g} 小时即切断；'
    f'(3) 条数最多的簇（并列取最早）且不少于 {PEAK_MIN_COUNT} 条时记为「峰值」；'
    '(4) 峰值簇之前的簇记为「扩散」，之后的簇记为「衰减」；'
    f'(5) 所有簇都少于 {PEAK_MIN_COUNT} 条时只给「扩散」，不硬判峰值与衰减。'
    '规则只使用本模块能观察到的数量与间隔，不包含曝光、互动或因果。'
)

LIMITATIONS = (
    '搜索召回不等于全量：条数只代表本次检索命中的公开页面；未被索引、被降权或需登录的内容不会出现。',
    '平台可见性不同：小红书/抖音等平台的公开检索结果常带访问参数或需登录，抓不到正文的条目只保留标题与摘要，'
    '在 note 标注「未见正文」。',
    '发布时间可能缺失：缺失时用采集时间代替，只能说明「何时被我方观察到」，不能说明原帖何时发布；'
    '这类条目不参与阶段计算（单独列在 untimed），否则同一天的采集会挤出伪峰值。',
    f'阶段是启发式候选：只依据相邻间隔（{DEFAULT_BURST_GAP_HOURS:g} 小时切簇）与簇内条数'
    f'（≥{PEAK_MIN_COUNT} 条才可能判峰值），不判断因果，也不代表热度。',
    '不推断转化：没有曝光、点击、下载或预约数据，时间线不能用于判断传播效果。',
    '同一 URL 去重会合并跨平台转载的同页；重复次数保留在 anomalies 中，不静默丢弃。',
)

QUERY_TRACKING_PARAMS = frozenset({
    'spm', 'spm_id_from', 'from', 'from_source', 'from_spmid', 'share_source',
    'share_medium', 'share_plat', 'share_tag', 'share_session_id', 'share_times',
    'vd_source', 'buvid', 'seid', 'unique_k', 'csource', 'timestamp', 'rand',
})


class CrossPlatformError(ValueError):
    """观察契约或时间线构建不合法。"""


# --------------------------------------------------------------------- 基础校验
def _clean_text(value: Any, field: str, *, limit: int | None = None) -> str:
    if not isinstance(value, str):
        raise CrossPlatformError(f'{field} 必须是字符串')
    text = ' '.join(value.split())
    if limit is not None and len(text) > limit:
        raise CrossPlatformError(f'{field} 超过 {limit} 个字符')
    return text


def normalize_platform(value: Any) -> str:
    """平台别名 → 规范值；未知平台直接报错，不默认归入 ``media``。"""
    if not isinstance(value, str):
        raise CrossPlatformError('platform 必须是字符串')
    text = value.strip()
    if not text:
        raise CrossPlatformError('platform 不能为空')
    if text in PLATFORMS:
        return text
    platform = _ALIAS_INDEX.get(text.lower())
    if platform is None:
        raise CrossPlatformError(f'未知平台: {value!r}，可选 {PLATFORMS}')
    return platform


def normalize_signal_type(value: Any) -> str:
    """信号类型必须属于冻结枚举；大小写不敏感，不做语义猜测。"""
    if not isinstance(value, str):
        raise CrossPlatformError('signal_type 必须是字符串')
    text = value.strip().lower()
    if text not in SIGNAL_TYPES:
        raise CrossPlatformError(f'未知 signal_type: {value!r}，可选 {SIGNAL_TYPES}')
    return text


def _clean_query(query: str) -> str:
    """去掉跟踪参数、按 key/value 排序，保留身份参数（如 tid / curid）。

    同一个页面可能被分享成 `?from=...&tid=1`、`?tid=1`、`#top` 等写法；
    身份参数不同则仍是不同页面，必须保留。
    """
    pairs = [(key, value) for key, value in parse_qsl(query, keep_blank_values=True)
             if key.lower() not in QUERY_TRACKING_PARAMS
             and not key.lower().startswith('utm_')]
    pairs.sort(key=lambda item: (item[0].lower(), item[1]))
    return urlencode(pairs, doseq=False)


def validate_url(url: Any) -> str:
    """校验并规范化 URL：https、无凭证；丢掉片段与跟踪参数，保留身份参数。

    片段不参与服务端内容；跟踪参数（utm/spm/share/...）会在同一页面上产生
    不同写法，时间线里必须归并。身份参数（NGA 的 ``tid``、bili wiki 的
    ``curid`` 等）保留并排序，否则不同帖子会被错误合并。
    """
    if not isinstance(url, str):
        raise CrossPlatformError('url 必须是字符串')
    text = url.strip()
    if not text:
        raise CrossPlatformError('url 不能为空')
    if any(char.isspace() for char in text):
        raise CrossPlatformError(f'url 不能包含空白字符: {text!r}')
    try:
        parts = urlsplit(text)
        host = (parts.hostname or '').lower()
        port = parts.port  # 触发端口合法性校验
    except ValueError as exc:
        raise CrossPlatformError(f'url 无法解析: {text!r}') from exc
    if parts.scheme.lower() != 'https':
        raise CrossPlatformError(f'url 必须是 https 地址: {text!r}')
    if not host:
        raise CrossPlatformError(f'url 缺少 host: {text!r}')
    if parts.username is not None or parts.password is not None:
        raise CrossPlatformError(f'url 不能携带用户名或密码: {text!r}')
    netloc = host if port in (None, 443) else f'{host}:{port}'
    path = parts.path or '/'
    return urlunsplit(('https', netloc, path, _clean_query(parts.query), ''))


def validate_digest(value: Any) -> str:
    if not isinstance(value, str):
        raise CrossPlatformError('digest 必须是字符串')
    text = value.strip()
    if not _DIGEST_RE.match(text):
        raise CrossPlatformError('digest 必须是 sha256:<64 位小写十六进制>')
    return text


def _parse_timestamp(value: Any, field: str) -> tuple[datetime, str, bool]:
    """解析 ISO-8601；返回 (时间, 精度, 是否假设了时区)。"""
    if not isinstance(value, str):
        raise CrossPlatformError(f'{field} 必须是字符串')
    text = value.strip()
    if not text:
        raise CrossPlatformError(f'{field} 不能为空')
    candidate = text[:-1] + '+00:00' if text.endswith(('Z', 'z')) else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise CrossPlatformError(
            f'{field} 不是 ISO-8601 时间（如 2026-12-01T08:00:00+08:00）: {text!r}') from exc
    precision = 'date' if _DATE_ONLY_RE.match(candidate) else 'datetime'
    assumed = parsed.tzinfo is None
    if assumed:
        parsed = parsed.replace(tzinfo=timezone(DEFAULT_UTC_OFFSET))
    return parsed, precision, assumed


def validate_published_at(value: Any) -> str:
    """校验发布时间（可为 ISO 日期或 ISO 日期时间）；返回去空白后的原值。"""
    if not isinstance(value, str):
        raise CrossPlatformError('published_at 必须是字符串')
    text = value.strip()
    if not text:
        raise CrossPlatformError('published_at 不能为空（可传 null 表示未知）')
    _parse_timestamp(text, 'published_at')
    return text


def content_digest(text: Any) -> str:
    """正文/摘要指纹：换行统一为 ``\\n``、去掉首尾空白后取 SHA-256。

    不做 NFKC、不改标点，保证指纹可对回同一段文字；空文本直接报错，
    避免为「没有内容」的条目生成一个看起来正常的指纹。
    """
    value = str(text or '')
    normalized = value.replace('\r\n', '\n').replace('\r', '\n').strip()
    if not normalized:
        raise CrossPlatformError('digest 输入为空')
    return 'sha256:' + hashlib.sha256(normalized.encode('utf-8')).hexdigest()


def url_key(url: str) -> str:
    """去重键：https 固定、host 小写去 ``www.``、去默认端口与尾部斜杠。

    查询参数已在 ``validate_url`` 里去掉跟踪项并排序；身份参数保留，
    否则不同帖子（不同 ``tid``）会被错误合并。
    """
    text = validate_url(url)
    parts = urlsplit(text)
    host = (parts.hostname or '').lower().rstrip('.')
    if host.startswith('www.'):
        host = host[4:]
    try:
        port = parts.port
    except ValueError as exc:
        raise CrossPlatformError(f'url 端口不合法: {text!r}') from exc
    netloc = host if port in (None, 443) else f'{host}:{port}'
    path = parts.path or '/'
    if len(path) > 1 and path.endswith('/'):
        path = path[:-1]
    key = f'https://{netloc}{path}'
    return key + (f'?{parts.query}' if parts.query else '')


def platform_of_url(url: Any) -> str:
    """按 host 后缀判断平台；四个 UGC 平台之外一律归 ``media``。"""
    text = str(url or '').strip()
    if not text:
        return 'media'
    try:
        host = (urlsplit(text).hostname or '').lower().rstrip('.')
    except ValueError:
        return 'media'
    for domain, platform in PLATFORM_HOSTS:
        if host == domain or host.endswith('.' + domain):
            return platform
    return 'media'


def infer_signal_type(url: Any, title: Any, *, platform: str | None = None) -> str:
    """按 host / 路径 / 标题关键词给一个信号类型候选。

    判定顺序固定：官方站 → 攻略词 → 平台原生 UGC（B站视频/抖音/小红书）→
    公告词 → 讨论词（TapTap 默认讨论）→ 创作词 → 媒体新闻 → 讨论。
    顺序刻意让「平台形态」优先于「标题里的公告字样」，避免把 B站/抖音的
    「通讯解读」视频误判成官方公告。它只是分类候选，不判断内容质量或可信度。
    """
    url_text = str(url or '').strip()
    title_text = str(title or '')
    try:
        parts = urlsplit(url_text) if url_text else None
        host = (parts.hostname or '').lower() if parts is not None else ''
        path = (parts.path or '').lower() if parts is not None else ''
    except ValueError:
        host = ''
        path = ''
    pid = normalize_platform(platform) if platform else platform_of_url(url_text)
    if any(host == item or host.endswith('.' + item) for item in OFFICIAL_HOSTS):
        return 'announcement'
    if any(keyword in title_text for keyword in GUIDE_KEYWORDS):
        return 'guide'
    if pid == 'douyin' or pid == 'xiaohongshu':
        return 'creator_content'
    if pid == 'bilibili' and path.startswith(('/video', '/bangumi/play')):
        return 'creator_content'
    if any(keyword in title_text for keyword in ANNOUNCEMENT_KEYWORDS):
        return 'announcement'
    if pid == 'taptap' or any(keyword in title_text for keyword in DISCUSSION_KEYWORDS):
        return 'discussion'
    if any(keyword in title_text for keyword in CREATOR_KEYWORDS):
        return 'creator_content'
    if pid == 'media':
        return 'news'
    return 'discussion'


# --------------------------------------------------------------------- 观察契约
@dataclass(frozen=True)
class TimelineObservation:
    """一条观察。所有字段在构造时校验，非法值直接抛 :class:`CrossPlatformError`。

    ``digest`` 必填：正文（抓取成功）或摘要（只有搜索结果）的 SHA-256，
    用 :func:`content_digest` 生成，用于指认「这条观察当时看到的是哪段文字」。
    ``published_at`` 可空；空值表示检索结果没有给出可解析的发布时间，
    此时排序退回 ``observed_at``，并在输出里写明依据。
    """

    platform: str
    url: str
    title: str
    observed_at: str
    published_at: str | None = None
    signal_type: str = 'discussion'
    digest: str = ''
    note: str = ''

    def __post_init__(self) -> None:
        platform = normalize_platform(self.platform)
        signal = normalize_signal_type(self.signal_type)
        url = validate_url(self.url)
        title = _clean_text(self.title, 'title', limit=MAX_TITLE_CHARS)
        note = _clean_text(self.note, 'note')
        observed, _, assumed = _parse_timestamp(self.observed_at, 'observed_at')
        if assumed:
            raise CrossPlatformError(
                'observed_at 必须带时区偏移（采集时间应能唯一确定绝对时刻）')
        published_value: str | None = None
        if self.published_at is not None:
            if not isinstance(self.published_at, str):
                raise CrossPlatformError('published_at 必须是字符串或 null')
            if self.published_at.strip():
                published_value = validate_published_at(self.published_at)
        object.__setattr__(self, 'platform', platform)
        object.__setattr__(self, 'signal_type', signal)
        object.__setattr__(self, 'url', url)
        object.__setattr__(self, 'title', title)
        object.__setattr__(self, 'note', note)
        object.__setattr__(self, 'observed_at', observed.isoformat(timespec='seconds'))
        object.__setattr__(self, 'published_at', published_value)
        object.__setattr__(self, 'digest', validate_digest(self.digest))

    # ------------------------------------------------------------- 派生字段
    @property
    def platform_label(self) -> str:
        return PLATFORM_LABELS[self.platform]

    @property
    def signal_label(self) -> str:
        return SIGNAL_LABELS[self.signal_type]

    @property
    def observed_datetime(self) -> datetime:
        return datetime.fromisoformat(self.observed_at)

    @property
    def effective_datetime(self) -> datetime:
        """排序用时间：有发布时间用发布时间，否则用采集时间。"""
        if self.published_at:
            return _parse_timestamp(self.published_at, 'published_at')[0]
        return self.observed_datetime

    @property
    def effective_at(self) -> str:
        return self.effective_datetime.isoformat(timespec='seconds')

    @property
    def effective_basis(self) -> str:
        return 'published_at' if self.published_at else 'observed_at'

    @property
    def published_at_precision(self) -> str:
        if not self.published_at:
            return 'none'
        return _parse_timestamp(self.published_at, 'published_at')[1]

    @property
    def published_at_timezone_assumed(self) -> bool:
        if not self.published_at:
            return False
        return _parse_timestamp(self.published_at, 'published_at')[2]

    def as_dict(self) -> dict[str, Any]:
        return {
            'platform': self.platform,
            'platform_label': self.platform_label,
            'url': self.url,
            'title': self.title,
            'observed_at': self.observed_at,
            'published_at': self.published_at or '',
            'published_at_precision': self.published_at_precision,
            'published_at_timezone_assumed': self.published_at_timezone_assumed,
            'effective_at': self.effective_at,
            'effective_basis': self.effective_basis,
            'signal_type': self.signal_type,
            'signal_label': self.signal_label,
            'digest': self.digest,
            'note': self.note,
        }


# --------------------------------------------------------------------- 阶段分组
@dataclass(frozen=True)
class StageGroup:
    """一个阶段候选组；``reason`` 必须写清判定依据。"""

    stage: str
    start_at: str
    end_at: str
    count: int
    platforms: tuple[str, ...]
    observation_urls: tuple[str, ...]
    reason: str

    def __post_init__(self) -> None:
        if self.stage not in STAGES:
            raise CrossPlatformError(f'未知阶段: {self.stage}')
        if not self.reason.strip():
            raise CrossPlatformError('阶段必须写明判定依据')

    @property
    def label(self) -> str:
        return STAGE_LABELS[self.stage]

    def as_dict(self) -> dict[str, Any]:
        return {
            'stage': self.stage,
            'label': self.label,
            'start_at': self.start_at,
            'end_at': self.end_at,
            'count': self.count,
            'platforms': list(self.platforms),
            'platform_labels': [PLATFORM_LABELS[item] for item in self.platforms],
            'observation_urls': list(self.observation_urls),
            'reason': self.reason,
        }


def _make_group(stage: str, items: Sequence[TimelineObservation], reason: str) -> StageGroup:
    ordered = sorted(items, key=_sort_key)
    platforms = tuple(sorted({item.platform for item in ordered},
                             key=lambda value: PLATFORMS.index(value)))
    return StageGroup(stage=stage,
                      start_at=ordered[0].effective_at,
                      end_at=ordered[-1].effective_at,
                      count=len(ordered),
                      platforms=platforms,
                      observation_urls=tuple(item.url for item in ordered),
                      reason=reason)


def _sort_key(item: TimelineObservation) -> tuple[datetime, int, str]:
    return (item.effective_datetime, PLATFORMS.index(item.platform), item.url)


def _bursts(items: Sequence[TimelineObservation],
            gap_hours: float) -> list[list[TimelineObservation]]:
    bursts: list[list[TimelineObservation]] = []
    limit = gap_hours * 3600
    for item in items:
        if bursts and (item.effective_datetime
                       - bursts[-1][-1].effective_datetime).total_seconds() <= limit:
            bursts[-1].append(item)
        else:
            bursts.append([item])
    return bursts


def assign_stages(observations: Iterable[TimelineObservation],
                  *, gap_hours: float = DEFAULT_BURST_GAP_HOURS) -> tuple[StageGroup, ...]:
    """按规则给出阶段候选组；输入顺序无关，输出按时间先后排列。"""
    if gap_hours <= 0:
        raise CrossPlatformError('gap_hours 必须为正数')
    items = list(observations)
    for item in items:
        if not isinstance(item, TimelineObservation):
            raise TypeError('observations 必须是 TimelineObservation 序列')
    ordered = sorted(items, key=_sort_key)
    if not ordered:
        return ()
    earliest = ordered[0].effective_datetime
    first_items = [item for item in ordered if item.effective_datetime == earliest]
    rest = [item for item in ordered if item.effective_datetime != earliest]
    groups: list[StageGroup] = [_make_group(
        'first', first_items,
        f'有效时间最早的一组（{len(first_items)} 条）；同一时刻并列全部计入。'
        '只表示时间上最早被观察到，不代表已确认首发来源。')]
    if not rest:
        return tuple(groups)
    bursts = _bursts(rest, gap_hours)
    counts = [len(burst) for burst in bursts]
    peak_index = counts.index(max(counts)) if max(counts) >= PEAK_MIN_COUNT else None
    if peak_index is None:
        groups.append(_make_group(
            'spread', rest,
            f'{len(bursts)} 个时间簇共 {len(rest)} 条，但每簇都少于 {PEAK_MIN_COUNT} 条；'
            '识别不到峰值，也没有可比较的衰减窗口，按扩散候选处理。'))
        return tuple(groups)
    if peak_index > 0:
        before = [item for burst in bursts[:peak_index] for item in burst]
        groups.append(_make_group(
            'spread', before,
            f'位于峰值簇之前的 {peak_index} 个时间簇，共 {len(before)} 条；'
            f'相邻间隔不超过 {gap_hours:g} 小时成簇。'))
    peak_items = bursts[peak_index]
    single_note = ('本时间线只剩这一个剩余时间簇，无法与其他窗口比较。'
                   if len(bursts) == 1 else '')
    groups.append(_make_group(
        'peak', peak_items,
        f'{len(bursts)} 个时间簇中条数最多的簇（{len(peak_items)} 条，并列取最早）'
        f'且不少于 {PEAK_MIN_COUNT} 条；只表示检索召回最集中，不代表讨论量或热度最高。'
        + single_note))
    if peak_index < len(bursts) - 1:
        after = [item for burst in bursts[peak_index + 1:] for item in burst]
        groups.append(_make_group(
            'decay', after,
            f'峰值簇之后仍有 {len(bursts) - peak_index - 1} 个时间簇（{len(after)} 条）；'
            '只表示没有出现更大的召回簇，不代表热度确实下降。'))
    return tuple(groups)


# --------------------------------------------------------------------- 时间线
@dataclass(frozen=True)
class Timeline:
    """一次构建的结果；``coverage`` / ``anomalies`` 都是可直接落盘的字典。"""

    event: str
    generated_at: str
    observations: tuple[TimelineObservation, ...]
    stages: tuple[StageGroup, ...]
    coverage: dict[str, Any]
    anomalies: dict[str, Any]
    untimed: tuple[TimelineObservation, ...] = ()
    stage_rule: str = STAGE_RULE
    boundary: str = BOUNDARY

    def as_dict(self) -> dict[str, Any]:
        return {
            'schema': SCHEMA,
            'event': self.event,
            'generated_at': self.generated_at,
            'coverage': self.coverage,
            'anomalies': self.anomalies,
            'stage_rule': self.stage_rule,
            'observations': [item.as_dict() for item in self.observations],
            'stages': [group.as_dict() for group in self.stages],
            'untimed': [item.as_dict() for item in self.untimed],
            'boundary': self.boundary,
        }


def _dedupe(
        observations: Sequence[TimelineObservation],
) -> tuple[list[TimelineObservation], list[dict[str, Any]]]:
    kept: list[TimelineObservation] = []
    seen: dict[str, TimelineObservation] = {}
    duplicates: dict[str, dict[str, Any]] = {}
    for item in observations:
        key = url_key(item.url)
        if key in seen:
            record = duplicates.setdefault(key, {'url': seen[key].url,
                                                 'platforms': [seen[key].platform],
                                                 'count': 1})
            record['count'] += 1
            if item.platform not in record['platforms']:
                record['platforms'].append(item.platform)
            continue
        seen[key] = item
        kept.append(item)
    for record in duplicates.values():
        record['platforms'].sort(key=lambda value: PLATFORMS.index(value))
    return kept, [duplicates[key] for key in sorted(duplicates)]


def _counts(items: Sequence[TimelineObservation]) -> tuple[dict[str, int], dict[str, int]]:
    platform_counts = {platform: 0 for platform in PLATFORMS}
    signal_counts = {signal: 0 for signal in SIGNAL_TYPES}
    for item in items:
        platform_counts[item.platform] += 1
        signal_counts[item.signal_type] += 1
    return platform_counts, signal_counts


def _coverage(inputs: Sequence[TimelineObservation],
              ordered: Sequence[TimelineObservation],
              duplicates: Sequence[dict[str, Any]]) -> dict[str, Any]:
    platform_counts, signal_counts = _counts(ordered)
    with_published = sum(1 for item in ordered if item.published_at)
    first_at = ordered[0].effective_at if ordered else ''
    last_at = ordered[-1].effective_at if ordered else ''
    span_hours = 0.0
    if ordered:
        span_hours = round((ordered[-1].effective_datetime
                            - ordered[0].effective_datetime).total_seconds() / 3600, 2)
    return {
        'input_count': len(inputs),
        'observation_count': len(ordered),
        'duplicate_url_count': len(inputs) - len(ordered),
        'duplicates': list(duplicates),
        'platform_counts': platform_counts,
        'platform_labels': dict(PLATFORM_LABELS),
        'signal_type_counts': signal_counts,
        'signal_labels': dict(SIGNAL_LABELS),
        'with_published_at': with_published,
        'without_published_at': len(ordered) - with_published,
        'first_effective_at': first_at,
        'last_effective_at': last_at,
        'span_hours': span_hours,
    }


def _anomalies(inputs: Sequence[TimelineObservation],
               ordered: Sequence[TimelineObservation]) -> dict[str, Any]:
    inversions = 0
    times = [item.effective_datetime for item in inputs]
    for left, right in zip(times, times[1:]):
        if left > right:
            inversions += 1
    published_after_observed = [item.url for item in ordered
                                if item.published_at
                                and item.effective_datetime > item.observed_datetime]
    return {
        'input_out_of_order_pairs': inversions,
        'input_was_sorted': inversions == 0,
        'published_after_observed': published_after_observed,
        'missing_title': [item.url for item in ordered if not item.title],
    }


def check_observations(observations: Iterable[TimelineObservation]) -> dict[str, Any]:
    """只看输入质量：去重、平台计数、乱序、缺失时间、时间跨度。"""
    items = list(observations)
    for item in items:
        if not isinstance(item, TimelineObservation):
            raise TypeError('observations 必须是 TimelineObservation 序列')
    kept, duplicates = _dedupe(items)
    ordered = sorted(kept, key=_sort_key)
    platform_counts, signal_counts = _counts(ordered)
    with_published = sum(1 for item in ordered if item.published_at)
    anomalies = _anomalies(items, ordered)
    span_hours = 0.0
    if ordered:
        span_hours = round((ordered[-1].effective_datetime
                            - ordered[0].effective_datetime).total_seconds() / 3600, 2)
    return {
        'input_count': len(items),
        'observation_count': len(ordered),
        'duplicate_url_count': len(items) - len(ordered),
        'duplicates': duplicates,
        'platform_counts': platform_counts,
        'signal_type_counts': signal_counts,
        'with_published_at': with_published,
        'without_published_at': len(ordered) - with_published,
        'published_after_observed': anomalies['published_after_observed'],
        'input_out_of_order_pairs': anomalies['input_out_of_order_pairs'],
        'input_was_sorted': anomalies['input_was_sorted'],
        'span_hours': span_hours,
    }


def build_timeline(observations: Iterable[TimelineObservation], *, event: str = '',
                   generated_at: str = '') -> Timeline:
    """去重 → 排序 → 分阶段 → 统计，返回可落盘的 :class:`Timeline`。

    ``generated_at`` 由调用方提供；留空时输出与时间无关，可用于对比两次构建是否一致。
    """
    if not isinstance(event, str):
        raise CrossPlatformError('event 必须是字符串')
    if not isinstance(generated_at, str):
        raise CrossPlatformError('generated_at 必须是字符串')
    items = list(observations)
    for item in items:
        if not isinstance(item, TimelineObservation):
            raise TypeError('observations 必须是 TimelineObservation 序列')
    kept, duplicates = _dedupe(items)
    ordered = tuple(sorted(kept, key=_sort_key))
    # 阶段只在「有发布时间」的条目上计算：缺时间的条目按采集时间落轴，
    # 若混入阶段会把同一天的采集动作误判成爆发（见 V4.11 §5.7）。
    timed = tuple(item for item in ordered if item.published_at)
    untimed = tuple(item for item in ordered if not item.published_at)
    return Timeline(event=event.strip(),
                    generated_at=generated_at.strip(),
                    observations=ordered,
                    stages=assign_stages(timed),
                    untimed=untimed,
                    coverage=_coverage(items, ordered, duplicates),
                    anomalies=_anomalies(items, ordered))


# --------------------------------------------------------------------- 渲染
def _count_line(counts: dict[str, int], labels: dict[str, str],
                *, empty_label: str = '未召回') -> str:
    parts = [f'{labels[key]} {counts[key]}' for key in labels if counts.get(key)]
    zero = [labels[key] for key in labels if not counts.get(key)]
    text = ' / '.join(parts) if parts else '无'
    if zero:
        text += f'（{empty_label}：{"、".join(zero)}）'
    return text


def render_markdown(timeline: Timeline) -> str:
    """把时间线渲染成 ``report.md``；只陈述数据与规则，不给结论。"""
    if not isinstance(timeline, Timeline):
        raise TypeError('timeline 必须是 Timeline')
    coverage = timeline.coverage
    anomalies = timeline.anomalies
    title = timeline.event or '（未命名事件）'
    lines: list[str] = [f'# 跨平台事件时间线（候选）：{title}', '']
    if timeline.generated_at:
        lines.append(f'- 生成时间：{timeline.generated_at}')
    lines.extend([
        f"- 观察条数：{coverage['observation_count']}（输入 {coverage['input_count']} 条，"
        f"按 URL 去重 {coverage['duplicate_url_count']} 条）",
        f"- 平台分布：{_count_line(coverage['platform_counts'], PLATFORM_LABELS)}",
        f"- 信号类型：{_count_line(coverage['signal_type_counts'], SIGNAL_LABELS, empty_label='未出现')}",
        f"- 时间跨度：{coverage['first_effective_at'] or '—'} → "
        f"{coverage['last_effective_at'] or '—'}（约 {coverage['span_hours']} 小时）",
        f"- 发布时间：有 {coverage['with_published_at']} 条；缺失 "
        f"{coverage['without_published_at']} 条（缺失时按采集时间排序，会拉长跨度）",
    ])
    if anomalies['input_out_of_order_pairs']:
        lines.append(f"- 输入乱序：{anomalies['input_out_of_order_pairs']} 处相邻倒序（已重排，"
                     f"不改变观察内容）")
    if anomalies['published_after_observed']:
        lines.append(f"- 时间异常：{len(anomalies['published_after_observed'])} 条发布时间晚于采集时间")
    lines.extend(['', f'> {timeline.boundary}', '', '## 阶段（启发式候选）', ''])
    lines.extend(['| 阶段 | 时间窗 | 条数 | 平台 | 判定依据 |', '| --- | --- | --- | --- | --- |'])
    for group in timeline.stages:
        window = (group.start_at if group.start_at == group.end_at
                  else f'{group.start_at} → {group.end_at}')
        platforms = '、'.join(PLATFORM_LABELS[item] for item in group.platforms) or '—'
        lines.append(f'| {group.label} | {window} | {group.count} | {platforms} | {group.reason} |')
    if not timeline.stages:
        lines.append('| — | — | 0 | — | 没有观察，无法分组 |')
    if timeline.untimed:
        lines.extend(['', '## 未参与阶段的条目（无发布时间）', '',
                      f'共 {len(timeline.untimed)} 条。缺失发布时间时按采集时间落轴，'
                      '同一天的采集会挤在一起；把这些条目排除在阶段之外，避免造出伪峰值。', ''])
        for item in timeline.untimed[:20]:
            lines.append(f'- {item.platform_label} · {item.signal_label} · '
                         f'{item.title or "（无标题）"}（采集 {item.observed_at}）')
            lines.append(f'  - {item.url}')
        if len(timeline.untimed) > 20:
            lines.append(f'- …另有 {len(timeline.untimed) - 20} 条，见 timeline.json 的 untimed 字段')
    lines.extend(['', '## 时间线明细', ''])
    if not timeline.observations:
        lines.extend(['本次检索没有召回可进入时间线的条目。', ''])
    for group in timeline.stages:
        urls = set(group.observation_urls)
        lines.extend([f'### {group.label}（{group.count} 条）', ''])
        for item in timeline.observations:
            if item.url not in urls:
                continue
            lines.append(f"- `{item.effective_at}` · {item.platform_label} · {item.signal_label} · "
                         f"{item.title or '（无标题）'}")
            lines.append(f'  - {item.url}')
            detail = f'  - 采集 {item.observed_at}；发布 {item.published_at or "未知"}'
            if item.published_at and item.published_at_timezone_assumed:
                if item.published_at_precision == 'date':
                    detail += '（日期精度，按 +08:00 解释当日零点）'
                else:
                    detail += '（时间无时区，按 +08:00 解释）'
            if item.note:
                detail += f'；{item.note}'
            lines.append(detail)
        lines.append('')
    lines.extend(['## 局限', ''])
    lines.extend(f'{index}. {text}' for index, text in enumerate(LIMITATIONS, start=1))
    lines.extend(['', '---', '',
                  '本文件由 `research/cross_platform.py` 渲染；阶段是启发式候选，'
                  '不构成事实结论、因果判断或传播效果评估。', ''])
    return '\n'.join(lines)


def write_outputs(timeline: Timeline, out_dir: str | Path, *,
                  json_name: str = 'timeline.json',
                  markdown_name: str = 'report.md') -> tuple[Path, Path]:
    """写 ``timeline.json`` 与 ``report.md``，返回两个路径。"""
    if not isinstance(timeline, Timeline):
        raise TypeError('timeline 必须是 Timeline')
    directory = Path(out_dir)
    json_path = directory / json_name
    markdown_path = directory / markdown_name
    atomic_write_text(json_path, json.dumps(timeline.as_dict(), ensure_ascii=False,
                                            indent=2) + '\n')
    atomic_write_text(markdown_path, render_markdown(timeline))
    return json_path, markdown_path


def tracking_query_clean(value: str) -> str:
    """工程辅助：去掉跟踪参数与片段，返回可交给 :func:`validate_url` 的候选。

    只删除纯跟踪参数；若仍带查询参数（例如页面身份依赖的参数），原样返回，
    由调用方按契约拒绝并记录原因——不在这里猜测哪一层参数可以安全丢弃。
    """
    text = str(value or '').strip()
    if not text:
        return ''
    try:
        parts = urlsplit(text)
    except ValueError:
        return text
    kept = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
            if key.lower() not in QUERY_TRACKING_PARAMS
            and not key.lower().startswith('utm_')]
    query = '&'.join(f'{key}={value}' for key, value in kept)
    return urlunsplit((parts.scheme, parts.netloc, parts.path or '/', query, ''))


__all__ = [
    'BOUNDARY',
    'DEFAULT_BURST_GAP_HOURS',
    'LIMITATIONS',
    'MAX_TITLE_CHARS',
    'PEAK_MIN_COUNT',
    'PLATFORMS',
    'PLATFORM_HOSTS',
    'PLATFORM_ALIASES',
    'PLATFORM_LABELS',
    'SCHEMA',
    'SIGNAL_TYPES',
    'SIGNAL_LABELS',
    'STAGES',
    'STAGE_LABELS',
    'STAGE_RULE',
    'QUERY_TRACKING_PARAMS',
    'CrossPlatformError',
    'StageGroup',
    'Timeline',
    'TimelineObservation',
    'assign_stages',
    'build_timeline',
    'check_observations',
    'content_digest',
    'infer_signal_type',
    'normalize_platform',
    'normalize_signal_type',
    'platform_of_url',
    'render_markdown',
    'tracking_query_clean',
    'url_key',
    'validate_digest',
    'validate_published_at',
    'validate_url',
    'write_outputs',
]
