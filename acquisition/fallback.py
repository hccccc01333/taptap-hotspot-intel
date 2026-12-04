"""Provider 级降级、失败恢复与预算守卫（离线、确定性、可测试）。

范围与边界
----------
本模块只编排 ``ToolRouter`` / Provider 层的 ``search`` / ``fetch`` / ``ocr`` 调用，
**不启动浏览器、不访问网络、不调用模型**。它回答的是：

- 一次「取证」请求该按什么顺序尝试候选动作；
- 失败后是重试、换供应商/换动作，还是标记缺口停手；
- 最多允许尝试几次、单次调用最多等多久、整条链的调用预算何时耗尽；
- 中途落盘后如何从断点继续，且不重复调用、不突破既有预算。

四类失败对应四种处理，不允许无限重试：

===============  ==========================================  ==================
失败类型          典型信号                                    处理
===============  ==========================================  ==================
可重试           超时、HTTP 5xx、连接重置                    在单阶段上限内重试
不可重试         401 / 403 / 404 / 429 / 402 / 400           不重试，降级到下一动作
外部阻断         登录墙 / 验证码 / blocked / fake-IP         不绕过，记录缺口后降级
供应商不可用     未配置凭证 / 没有可用供应商                直接降级
===============  ==========================================  ==================

**fake-IP、登录墙、站点封禁不在本层解决。** 它们是外部阻断：本层只能把
``blocked`` 如实写入 gap，绝不伪造「绕过成功」。真实浏览器取证由
:mod:`acquisition.live_driver` 负责，与本层并列而非包含关系。

状态与结果
----------
:class:`FallbackState` 是唯一可序列化的恢复点。Runner 在每次尝试、每次阶段切换后
通过 ``on_progress`` 回调交出当前状态；调用方落盘后，可在稍后用
``FallbackRunner.run(request, state=...)`` 从断点继续。坏状态一律 ``ValueError``，
不静默修补。

:class:`FallbackResult` 的 ``status`` 只有四种：``ok`` / ``degraded`` / ``failed`` /
``budget_exhausted``。**``degraded`` 不是成功**：它表示主路径失败后，靠后续动作拿到了
证据；``ok`` 只表示主路径拿到了证据。无论哪种状态，证据都仍是
``Evidence(verified=False)``，降级成功不等于事实成立。

摘要降级
--------
``summary`` 阶段是**本地截取**：只把已经拿到的正文/候选片段截断到 ``summary_chars``，
不调用 LLM、不生成新事实，并在证据 note 中写明「本地摘要降级」。
"""
from __future__ import annotations

import hashlib
import math
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from acquisition.model import Evidence, stable_id
from acquisition.providers.evidence_adapter import to_evidence, to_search_candidates

FALLBACK_SCHEMA = 'acquisition-fallback-v0.1'
#: 降级链的固定顺序。``summary`` 是本地动作，不消耗调用预算，但同样受总时限保护。
STAGES = ('search', 'fetch', 'ocr', 'summary')
DEFAULT_CHAIN = STAGES
RESULT_STATUSES = ('ok', 'degraded', 'failed', 'budget_exhausted')
ATTEMPT_STATUSES = ('ok', 'failed')
FAILURE_KINDS = ('timeout', 'server_error', 'network', 'rate_limited', 'auth',
                 'forbidden', 'not_found', 'invalid', 'quota', 'unavailable',
                 'blocked', 'budget', 'unknown')
#: 只有这三类允许在同一阶段内重试；429 按仓库既有口径不自动重试。
RETRYABLE_KINDS = frozenset({'timeout', 'server_error', 'network'})

_HTTP_RE = re.compile(r'\b(?:HTTP\s*)?([45]\d{2})\b', re.IGNORECASE)
_TIMEOUT_TOKENS = ('timeout', 'timed out', '超时', 'deadline exceeded')
_NETWORK_TOKENS = ('connection reset', 'connection refused', 'connection aborted',
                   'connectionerror', 'connecterror', 'network is unreachable',
                   'name or service not known', 'dns', 'ssl', 'proxy error', '连接失败',
                   '网络不可达', '连接被重置', '连接被拒绝')
_UNAVAILABLE_TOKENS = ('unavailable', 'not configured', '未配置', '不可用',
                       '没有注册任何', 'provider_missing')
_BLOCKED_TOKENS = ('login_wall', 'login required', 'login_required', 'captcha',
                   'access_denied', 'blocked', '登录墙', '验证码', '访问被拒')
_RATE_LIMIT_TOKENS = ('rate limit', 'too many requests', '限流', '超过 qps',
                      '并发识别上限')
_AUTH_TOKENS = ('unauthorized', 'invalid api key', 'api key', '鉴权', '未授权',
                '凭证无效')
_QUOTA_TOKENS = ('余额不足', 'quota', 'payment required', '额度不足', 'insufficient balance')
_NOT_FOUND_TOKENS = ('not found', '未能获取', '未找到', '不存在', 'no result',
                     '无候选', '返回正文为空')
_INVALID_TOKENS = ('invalid', '不合法', '响应解析失败', '不是 json', '超过大小限制')
_INTERNAL_STATUS_KINDS = {
    'budget_exhausted': 'budget',
    'unavailable': 'unavailable',
    'blocked': 'blocked',
}


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _finite_positive(value: Any, name: str) -> None:
    _require(_is_number(value) and math.isfinite(float(value)) and float(value) > 0,
             f'{name} 必须为正的有限数')


def _http_code(text: str) -> int | None:
    match = _HTTP_RE.search(text or '')
    if not match:
        return None
    code = int(match.group(1))
    return code if 400 <= code <= 599 else None


def classify_failure(reason: str = '', *, status: str = '',
                     http_status: int | None = None) -> str:
    """把 provider 失败映射成 :data:`FAILURE_KINDS` 中的一种。

    ``status`` 优先承载 ``ToolRouter`` 的结构化状态（``budget_exhausted`` /
    ``unavailable`` / ``blocked``）；否则从错误文本里提取 HTTP 码与关键字。
    未知错误按 ``unknown`` 处理，**不重试**——宁可降级，也不做无根据的重试风暴。
    """
    status = str(status or '')
    if status in _INTERNAL_STATUS_KINDS:
        return _INTERNAL_STATUS_KINDS[status]
    text = str(reason or '')
    lowered = text.lower()
    code = http_status if _is_int(http_status) and 400 <= http_status <= 599 else _http_code(text)
    if code is not None:
        if code in (408, 504):
            return 'timeout'
        if code == 429:
            return 'rate_limited'
        if code == 401:
            return 'auth'
        if code == 403:
            return 'forbidden'
        if code == 404:
            return 'not_found'
        if code == 402:
            return 'quota'
        if code in (400, 413, 422):
            return 'invalid'
        if 500 <= code <= 599:
            return 'server_error'
        return 'invalid'
    if any(token in lowered for token in _TIMEOUT_TOKENS):
        return 'timeout'
    if any(token in lowered for token in _NETWORK_TOKENS):
        return 'network'
    if any(token in lowered for token in _UNAVAILABLE_TOKENS):
        return 'unavailable'
    if any(token in lowered for token in _BLOCKED_TOKENS):
        return 'blocked'
    if any(token in lowered for token in _RATE_LIMIT_TOKENS):
        return 'rate_limited'
    if any(token in lowered for token in _AUTH_TOKENS):
        return 'auth'
    if any(token in lowered for token in _QUOTA_TOKENS):
        return 'quota'
    if any(token in lowered for token in _NOT_FOUND_TOKENS):
        return 'not_found'
    if any(token in lowered for token in _INVALID_TOKENS):
        return 'invalid'
    return 'unknown'


def is_retryable(failure_kind: str) -> bool:
    """该失败类型是否允许在同一阶段内重试（仍受单阶段上限约束）。"""
    return failure_kind in RETRYABLE_KINDS


# --------------------------------------------------------------------------- 请求/策略
@dataclass(frozen=True)
class FallbackPolicy:
    """一次降级运行的硬边界。

    :param max_attempts_per_stage: 单个阶段（含重试）最多调用几次。
    :param max_calls: 整条降级链的调用次数硬上限；``0`` 表示禁止任何 provider 调用。
    :param request_timeout_s: 单次调用的耗时上限；超过即按 timeout 处理，
        迟到的成功结果不采信（真实 HTTP 超时由 provider 客户端强制）。
    :param max_elapsed_s: 整条链的累计耗时上限；恢复时从 ``FallbackState.elapsed_s``
        继续累计，不重新计时。
    :param summary_chars: 本地摘要降级最多保留的字符数。
    :param search_limit: 传给 ``router.search`` 的候选数量。
    """

    max_attempts_per_stage: int = 2
    max_calls: int = 6
    request_timeout_s: float = 30.0
    max_elapsed_s: float = 120.0
    summary_chars: int = 300
    search_limit: int = 5

    def __post_init__(self) -> None:
        _require(_is_int(self.max_attempts_per_stage) and self.max_attempts_per_stage >= 1,
                 'max_attempts_per_stage 必须是正整数')
        _require(_is_int(self.max_calls) and self.max_calls >= 0,
                 'max_calls 必须是非负整数')
        _finite_positive(self.request_timeout_s, 'request_timeout_s')
        _finite_positive(self.max_elapsed_s, 'max_elapsed_s')
        _require(_is_int(self.summary_chars) and self.summary_chars >= 1,
                 'summary_chars 必须是正整数')
        _require(_is_int(self.search_limit) and self.search_limit >= 1,
                 'search_limit 必须是正整数')


@dataclass(frozen=True)
class FallbackRequest:
    """一次 provider 级取证请求。

    :param stages: 候选动作顺序，必须是 :data:`STAGES` 的子序列；
        默认 ``search → fetch → ocr → summary``。
    :param query: ``search`` 阶段的查询词。
    :param url: ``fetch`` 阶段的显式地址；为空时自动取搜索候选的第一个 https URL。
    :param image: ``ocr`` 阶段的图片（路径/字节/文件对象均可，原样交给 router）。
    :param fallback_text: 已经拿到的正文或人工摘录；只用于本地摘要降级。

    ``image`` 不进入可序列化状态：恢复时必须重新提供同一个请求对象。
    """

    request_id: str
    stages: tuple[str, ...] = DEFAULT_CHAIN
    query: str = ''
    url: str = ''
    image: Any = None
    fallback_text: str = ''

    def __post_init__(self) -> None:
        _require(isinstance(self.request_id, str) and bool(self.request_id.strip()),
                 'request_id 不能为空')
        _require(isinstance(self.stages, tuple) and bool(self.stages),
                 'stages 必须是非空元组')
        indexes = []
        for stage in self.stages:
            _require(stage in STAGES, f'未知阶段: {stage!r}')
            indexes.append(STAGES.index(stage))
        _require(len(indexes) == len(set(indexes)), 'stages 不能重复')
        _require(indexes == sorted(indexes), 'stages 必须按 search/fetch/ocr/summary 顺序排列')
        _require(isinstance(self.query, str), 'query 必须是字符串')
        _require(isinstance(self.url, str), 'url 必须是字符串')
        if self.url:
            _require(self.url.startswith(('https://', 'http://')),
                     'url 必须是 HTTP/HTTPS 地址')
        _require(isinstance(self.fallback_text, str), 'fallback_text 必须是字符串')
        _require(bool(self.query.strip()) or bool(self.url) or self.image is not None
                 or bool(self.fallback_text.strip()),
                 '请求至少需要 query / url / image / fallback_text 之一')


# --------------------------------------------------------------------------- 记录
def _candidate_rows(values: Any, *, source: str) -> tuple[dict[str, str], ...]:
    """严格规整状态/候选：只接受 https URL，坏值抛 ``ValueError``。"""
    if values is None:
        return ()
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValueError(f'{source} 必须是候选序列')  # noqa: TRY004
    rows: list[dict[str, str]] = []
    for index, item in enumerate(values):
        if not isinstance(item, Mapping):
            raise ValueError(f'{source}[{index}] 必须是字典')  # noqa: TRY004
        url = item.get('url')
        title = item.get('title')
        if not isinstance(url, str) or not url.startswith('https://'):
            raise ValueError(f'{source}[{index}].url 必须是 https 地址')
        if not isinstance(title, str):
            raise ValueError(f'{source}[{index}].title 必须是字符串')  # noqa: TRY004
        rows.append({'title': title, 'url': url,
                     'snippet': str(item.get('snippet') or ''),
                     'source': str(item.get('source') or '')})
    return tuple(rows)


def _normalise_candidates(values: Any) -> tuple[dict[str, str], ...]:
    """运行时归一：坏候选直接丢弃，不把一次坏候选升级成整次失败。"""
    if values is None:
        return ()
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        return ()
    rows: list[dict[str, str]] = []
    for item in values:
        if not isinstance(item, Mapping):
            continue
        url = item.get('url')
        if not isinstance(url, str) or not url.startswith('https://'):
            continue
        rows.append({'title': str(item.get('title') or ''), 'url': url,
                     'snippet': str(item.get('snippet') or ''),
                     'source': str(item.get('source') or '')})
    return tuple(rows)


@dataclass(frozen=True)
class AttemptRecord:
    """一次 provider 调用的审计记录（可序列化，恢复时不重编号）。"""

    stage: str
    attempt: int
    status: str
    failure_kind: str = ''
    retryable: bool = False
    reason: str = ''
    elapsed_ms: int = 0
    evidence_id: str = ''

    def __post_init__(self) -> None:
        _require(self.stage in STAGES, f'未知阶段: {self.stage!r}')
        _require(_is_int(self.attempt) and self.attempt >= 1, 'attempt 必须是正整数')
        _require(self.status in ATTEMPT_STATUSES, f'未知尝试状态: {self.status!r}')
        _require(isinstance(self.reason, str), 'reason 必须是字符串')
        _require(_is_int(self.elapsed_ms) and self.elapsed_ms >= 0,
                 'elapsed_ms 必须是非负整数')
        _require(isinstance(self.evidence_id, str), 'evidence_id 必须是字符串')
        if self.status == 'ok':
            _require(self.failure_kind == '', '成功记录不能带 failure_kind')
            _require(self.retryable is False, '成功记录不能标记可重试')
        else:
            _require(self.failure_kind in FAILURE_KINDS,
                     f'未知失败类型: {self.failure_kind!r}')
            _require(self.retryable == is_retryable(self.failure_kind),
                     'retryable 与 failure_kind 不一致')

    def as_dict(self) -> dict[str, Any]:
        return {'stage': self.stage, 'attempt': self.attempt, 'status': self.status,
                'failure_kind': self.failure_kind, 'retryable': self.retryable,
                'reason': self.reason, 'elapsed_ms': self.elapsed_ms,
                'evidence_id': self.evidence_id}

    @classmethod
    def from_dict(cls, payload: Any) -> AttemptRecord:
        if not isinstance(payload, Mapping):
            raise ValueError('attempt 必须是字典')  # noqa: TRY004
        keys = {'stage', 'attempt', 'status', 'failure_kind', 'retryable',
                'reason', 'elapsed_ms', 'evidence_id'}
        if set(payload) != keys:
            raise ValueError('attempt 字段不完整或包含未知字段')
        return cls(stage=payload['stage'], attempt=payload['attempt'],
                   status=payload['status'], failure_kind=payload['failure_kind'],
                   retryable=payload['retryable'], reason=payload['reason'],
                   elapsed_ms=payload['elapsed_ms'],
                   evidence_id=payload['evidence_id'])


# --------------------------------------------------------------------------- 状态
_STATE_KEYS = frozenset({'schema', 'request_id', 'attempts', 'last_error', 'stage',
                         'degraded', 'remaining_budget', 'elapsed_s', 'notes',
                         'gaps', 'evidence', 'candidates'})
_EVIDENCE_KEYS = frozenset({'capture_id', 'page_version', 'region', 'extraction',
                            'text', 'bbox', 'source_url', 'verified', 'verifier',
                            'skill_id', 'note', 'at'})


def _evidence_from_dict(payload: Any) -> Evidence:
    if not isinstance(payload, Mapping):
        raise ValueError('evidence 必须是字典')  # noqa: TRY004
    if set(payload) != _EVIDENCE_KEYS:
        raise ValueError('evidence 字段不完整或包含未知字段')
    kwargs = dict(payload)
    bbox = kwargs.get('bbox')
    if bbox is not None:
        if not isinstance(bbox, (list, tuple)):
            raise ValueError('evidence.bbox 必须是四元组或 null')
        kwargs['bbox'] = tuple(bbox)
    try:
        return Evidence(**kwargs)
    except TypeError as exc:  # pragma: no cover - 字段集合已先校验
        raise ValueError(f'evidence 字段非法: {exc}') from exc


@dataclass(frozen=True)
class FallbackState:
    """可序列化的恢复点。

    :param attempts: 已发生的每次尝试（含失败），顺序与降级链一致。
    :param last_error: 最近一次失败原因；成功不清空历史，便于排查。
    :param stage: 当前/下一个阶段。恢复时从这里继续。
    :param degraded: 是否已经离开主路径（失败后切换过阶段，或使用了本地摘要）。
    :param remaining_budget: 剩余调用次数（不是金额）。
    :param elapsed_s: 已累计耗时（秒）；恢复时继续累计。
    :param notes: 人类可读的过程说明，不做结构化解析。
    :param gaps: 未解决的缺口，形如 ``fetch:timeout``；``degraded`` 结果保留这些缺口。
    :param evidence: 已保留的证据；预算耗尽时不清空。
    :param candidates: 搜索候选；预算耗尽时保留，供人工/后续请求使用。
    """

    request_id: str
    attempts: tuple[AttemptRecord, ...] = ()
    last_error: str = ''
    stage: str = STAGES[0]
    degraded: bool = False
    remaining_budget: int = 0
    elapsed_s: float = 0.0
    notes: tuple[str, ...] = ()
    gaps: tuple[str, ...] = ()
    evidence: tuple[Evidence, ...] = ()
    candidates: tuple[dict[str, str], ...] = ()

    def __post_init__(self) -> None:
        _require(isinstance(self.request_id, str) and bool(self.request_id.strip()),
                 'request_id 不能为空')
        _require(isinstance(self.attempts, tuple)
                 and all(isinstance(item, AttemptRecord) for item in self.attempts),
                 'attempts 必须是 AttemptRecord 元组')
        _require(isinstance(self.last_error, str), 'last_error 必须是字符串')
        _require(self.stage in STAGES, f'未知阶段: {self.stage!r}')
        _require(isinstance(self.degraded, bool), 'degraded 必须是布尔值')
        _require(_is_int(self.remaining_budget) and self.remaining_budget >= 0,
                 'remaining_budget 必须是非负整数')
        _require(_is_number(self.elapsed_s) and math.isfinite(float(self.elapsed_s))
                 and float(self.elapsed_s) >= 0, 'elapsed_s 必须是非负有限数')
        for name in ('notes', 'gaps'):
            value = getattr(self, name)
            _require(isinstance(value, tuple) and all(isinstance(item, str) for item in value),
                     f'{name} 必须是字符串元组')
        _require(isinstance(self.evidence, tuple)
                 and all(isinstance(item, Evidence) for item in self.evidence),
                 'evidence 必须是 Evidence 元组')
        object.__setattr__(self, 'candidates',
                           _candidate_rows(self.candidates, source='candidates'))
        # 尝试记录必须按阶段顺序、每阶段从 1 连续编号；否则视为坏状态。
        last_index = -1
        counts: dict[str, int] = {}
        for record in self.attempts:
            index = STAGES.index(record.stage)
            _require(index >= last_index, 'attempts 顺序与降级链不一致')
            last_index = index
            expected = counts.get(record.stage, 0) + 1
            _require(record.attempt == expected, 'attempts 编号不连续')
            counts[record.stage] = expected
        _require(last_index <= STAGES.index(self.stage),
                 'attempts 中包含晚于当前 stage 的记录')

    def as_dict(self) -> dict[str, Any]:
        return {'schema': FALLBACK_SCHEMA,
                'request_id': self.request_id,
                'attempts': [item.as_dict() for item in self.attempts],
                'last_error': self.last_error,
                'stage': self.stage,
                'degraded': self.degraded,
                'remaining_budget': self.remaining_budget,
                'elapsed_s': float(self.elapsed_s),
                'notes': list(self.notes),
                'gaps': list(self.gaps),
                'evidence': [item.as_dict() for item in self.evidence],
                'candidates': [dict(item) for item in self.candidates]}

    @classmethod
    def from_dict(cls, payload: Any) -> FallbackState:
        """严格反序列化；缺字段、多字段、类型错、编号错都抛 ``ValueError``。"""
        if not isinstance(payload, Mapping):
            raise ValueError('state 必须是字典')  # noqa: TRY004
        if set(payload) != _STATE_KEYS:
            missing = sorted(_STATE_KEYS - set(payload))
            extra = sorted(set(payload) - _STATE_KEYS)
            raise ValueError(f'state 字段不完整或包含未知字段: missing={missing}, extra={extra}')
        if payload.get('schema') != FALLBACK_SCHEMA:
            raise ValueError(f'state schema 不匹配: {payload.get("schema")!r}')
        attempts = payload.get('attempts')
        evidence = payload.get('evidence')
        notes = payload.get('notes')
        gaps = payload.get('gaps')
        if not isinstance(attempts, list):
            raise ValueError('state.attempts 必须是数组')  # noqa: TRY004
        if not isinstance(evidence, list):
            raise ValueError('state.evidence 必须是数组')  # noqa: TRY004
        if not isinstance(notes, list) or not all(isinstance(item, str) for item in notes):
            raise ValueError('state.notes 必须是字符串数组')
        if not isinstance(gaps, list) or not all(isinstance(item, str) for item in gaps):
            raise ValueError('state.gaps 必须是字符串数组')
        try:
            return cls(
                request_id=payload['request_id'],
                attempts=tuple(AttemptRecord.from_dict(item) for item in attempts),
                last_error=payload['last_error'],
                stage=payload['stage'],
                degraded=payload['degraded'],
                remaining_budget=payload['remaining_budget'],
                elapsed_s=payload['elapsed_s'],
                notes=tuple(notes),
                gaps=tuple(gaps),
                evidence=tuple(_evidence_from_dict(item) for item in evidence),
                candidates=_candidate_rows(payload.get('candidates'), source='state.candidates'),
            )
        except (KeyError, TypeError) as exc:
            raise ValueError(f'state 字段非法: {exc}') from exc


# --------------------------------------------------------------------------- 结果
@dataclass(frozen=True)
class FallbackResult:
    """降级运行的结果契约。

    ``status`` 语义：

    - ``ok``：主路径拿到证据（允许同阶段内可重试失败后的恢复）；``degraded=False``；
    - ``degraded``：主路径失败，靠后续阶段/本地摘要拿到证据；**不是成功**；
    - ``failed``：降级链穷尽，没有拿到证据；
    - ``budget_exhausted``：调用预算或总时限耗尽；已拿到的证据/候选原样保留。
    """

    status: str
    attempts: tuple[AttemptRecord, ...]
    evidence: tuple[Evidence, ...]
    notes: tuple[str, ...]
    gaps: tuple[str, ...]
    candidates: tuple[dict[str, str], ...]
    state: FallbackState

    def __post_init__(self) -> None:
        _require(self.status in RESULT_STATUSES, f'未知结果状态: {self.status!r}')
        _require(isinstance(self.attempts, tuple)
                 and all(isinstance(item, AttemptRecord) for item in self.attempts),
                 'attempts 必须是 AttemptRecord 元组')
        _require(isinstance(self.evidence, tuple)
                 and all(isinstance(item, Evidence) for item in self.evidence),
                 'evidence 必须是 Evidence 元组')
        for name in ('notes', 'gaps'):
            value = getattr(self, name)
            _require(isinstance(value, tuple) and all(isinstance(item, str) for item in value),
                     f'{name} 必须是字符串元组')
        _require(isinstance(self.candidates, tuple)
                 and all(isinstance(item, Mapping) for item in self.candidates),
                 'candidates 必须是字典元组')
        _require(isinstance(self.state, FallbackState), 'state 必须是 FallbackState')
        _require(self.state.attempts == self.attempts, 'result 与 state 的 attempts 不一致')
        _require(self.state.evidence == self.evidence, 'result 与 state 的 evidence 不一致')
        _require(self.state.notes == self.notes, 'result 与 state 的 notes 不一致')
        _require(self.state.gaps == self.gaps, 'result 与 state 的 gaps 不一致')
        _require(self.state.candidates == tuple(dict(item) for item in self.candidates),
                 'result 与 state 的 candidates 不一致')
        _require(not (self.status == 'ok' and self.state.degraded),
                 'ok 结果不能来自降级路径')
        _require(not (self.status == 'degraded' and not self.state.degraded),
                 'degraded 结果必须标记 state.degraded')
        _require(not (self.status in ('ok', 'degraded') and not self.evidence),
                 '成功/降级结果必须包含证据')
        _require(not (self.status == 'failed' and self.evidence),
                 'failed 结果不应包含证据')

    @property
    def ok(self) -> bool:
        """只有主路径成功才是 ``True``；``degraded`` 明确不算。"""
        return self.status == 'ok'

    @property
    def degraded(self) -> bool:
        return self.status == 'degraded'

    @property
    def attempt_count(self) -> int:
        return len(self.attempts)

    @property
    def has_evidence(self) -> bool:
        return bool(self.evidence)

    def as_dict(self) -> dict[str, Any]:
        return {'schema': FALLBACK_SCHEMA,
                'status': self.status,
                'attempts': [item.as_dict() for item in self.attempts],
                'attempt_count': self.attempt_count,
                'evidence': [item.as_dict() for item in self.evidence],
                'notes': list(self.notes),
                'gaps': list(self.gaps),
                'candidates': [dict(item) for item in self.candidates],
                'state': self.state.as_dict()}


# --------------------------------------------------------------------------- 运行器
class RouterLike(Protocol):
    """本模块消费的最小路由接口；``ToolRouter`` 天然满足。"""

    def search(self, query: str, *, limit: int = 5) -> Any:
        ...

    def fetch(self, url: str) -> Any:
        ...

    def ocr(self, image: Any) -> Any:
        ...


@dataclass(frozen=True)
class _Outcome:
    ok: bool
    reason: str = ''
    failure_kind: str = ''
    candidates: tuple[dict[str, str], ...] = ()
    evidence: Evidence | None = None
    elapsed_s: float = 0.0


def _gap(gaps: list[str], value: str) -> None:
    if value not in gaps:
        gaps.append(value)


def _short(text: str, limit: int = 160) -> str:
    """把失败原因压进 notes；截断不改变原始 ``AttemptRecord.reason``。"""
    value = ' '.join(str(text or '').split())
    return value if len(value) <= limit else value[:limit] + '…'


class FallbackRunner:
    """按降级链调用 router，执行重试、预算与恢复约束。

    :param router: 任意实现 ``search`` / ``fetch`` / ``ocr`` 的对象；
        :class:`acquisition.providers.tool_router.ToolRouter` 是标准实现。
    :param policy: 预算与重试边界，缺省 :class:`FallbackPolicy`。
    :param clock: 单调时钟，缺省 ``time.monotonic``；测试可注入确定性时钟。
    """

    def __init__(self, router: RouterLike, *, policy: FallbackPolicy | None = None,
                 clock: Callable[[], float] | None = None) -> None:
        for name in ('search', 'fetch', 'ocr'):
            if not callable(getattr(router, name, None)):
                raise TypeError(f'router 必须实现 {name}()')
        if policy is None:
            policy = FallbackPolicy()
        if not isinstance(policy, FallbackPolicy):
            raise TypeError('policy 必须是 FallbackPolicy')
        if clock is None:
            clock = time.monotonic
        if not callable(clock):
            raise TypeError('clock 必须可调用')
        self.router = router
        self.policy = policy
        self._clock = clock

    # ------------------------------------------------------------------ 入口
    def run(self, request: FallbackRequest, *, state: FallbackState | None = None,
            on_progress: Callable[[FallbackState], None] | None = None) -> FallbackResult:
        """执行降级链；``state`` 非空时从断点继续。

        ``on_progress`` 在每次尝试和每次阶段切换后收到当前状态，可用于落盘。
        回调异常不捕获（持久化失败不应被降级逻辑吞掉）。
        """
        if not isinstance(request, FallbackRequest):
            raise TypeError('request 必须是 FallbackRequest')
        if on_progress is not None and not callable(on_progress):
            raise TypeError('on_progress 必须可调用')

        if state is not None:
            if not isinstance(state, FallbackState):
                raise TypeError('state 必须是 FallbackState')
            if state.request_id != request.request_id:
                raise ValueError('state.request_id 与请求不一致')
            if state.stage not in request.stages:
                raise ValueError(f'state.stage={state.stage!r} 不在请求的降级链中')
            if state.remaining_budget > self.policy.max_calls:
                raise ValueError('state.remaining_budget 超过策略 max_calls 硬上限')
            if any(record.stage not in request.stages for record in state.attempts):
                raise ValueError('state.attempts 中包含请求降级链之外的阶段')
            attempts = list(state.attempts)
            last_error = state.last_error
            current_stage = state.stage
            degraded = state.degraded
            remaining = state.remaining_budget
            elapsed = float(state.elapsed_s)
            notes = list(state.notes)
            gaps = list(state.gaps)
            evidence = list(state.evidence)
            candidates = [dict(item) for item in state.candidates]
            stage_index = request.stages.index(current_stage)
        else:
            attempts = []
            last_error = ''
            current_stage = request.stages[0]
            degraded = False
            remaining = self.policy.max_calls
            elapsed = 0.0
            notes = []
            gaps = []
            evidence = []
            candidates = []
            stage_index = 0

        def snapshot() -> FallbackState:
            return FallbackState(request_id=request.request_id,
                                 attempts=tuple(attempts), last_error=last_error,
                                 stage=current_stage, degraded=degraded,
                                 remaining_budget=max(0, remaining),
                                 elapsed_s=round(elapsed, 6), notes=tuple(notes),
                                 gaps=tuple(gaps), evidence=tuple(evidence),
                                 candidates=tuple(dict(item) for item in candidates))

        def emit() -> None:
            if on_progress is not None:
                on_progress(snapshot())

        status = ''
        while stage_index < len(request.stages):
            stage = request.stages[stage_index]
            current_stage = stage

            # 预算/总时限是硬守卫：耗尽后不再发起任何调用，也不再用本地摘要掩盖。
            if remaining <= 0 or elapsed >= self.policy.max_elapsed_s:
                _gap(gaps, 'budget_exhausted')
                notes.append(f'预算耗尽（剩余调用 {remaining}，已耗时 {elapsed:.3f}s），'
                             f'停止在 {stage} 阶段；已得证据与候选保留')
                status = 'budget_exhausted'
                break

            # 恢复时复用已成功的阶段结果，不重复调用。
            done = _latest_ok(attempts, stage)
            if (done is not None and stage in ('fetch', 'ocr')
                    and done.evidence_id
                    and any(item.capture_id == done.evidence_id for item in evidence)):
                notes.append(f'断点恢复：复用 {stage} 已存证据，不重复调用')
                return self._finish(
                    'degraded' if degraded else 'ok', request, attempts, evidence,
                    notes, gaps, candidates, stage, degraded, remaining, elapsed,
                    last_error, emit)
            if stage == 'search' and done is not None and candidates:
                notes.append('断点恢复：search 已成功，跳过重复搜索')
                stage_index += 1
                if stage_index < len(request.stages):
                    current_stage = request.stages[stage_index]
                emit()
                continue

            # 输入不足：跳过该阶段，不被视为失败，也不消耗预算。
            if stage == 'search' and not request.query.strip():
                notes.append('search 跳过：请求没有 query')
                stage_index += 1
                if stage_index < len(request.stages):
                    current_stage = request.stages[stage_index]
                emit()
                continue
            target_url = request.url
            if stage == 'fetch':
                if not target_url:
                    target_url = _first_candidate_url(candidates)
                if not target_url:
                    notes.append('fetch 跳过：请求未给 url，且没有可用的搜索候选')
                    stage_index += 1
                    if stage_index < len(request.stages):
                        current_stage = request.stages[stage_index]
                    emit()
                    continue
            if stage == 'ocr' and request.image is None:
                notes.append('ocr 跳过：请求没有 image（本层不伪造图片）')
                stage_index += 1
                if stage_index < len(request.stages):
                    current_stage = request.stages[stage_index]
                emit()
                continue

            if stage == 'summary':
                text = _summary_source(request, evidence, candidates)
                if not text:
                    _gap(gaps, 'summary:no_source')
                    notes.append('摘要降级失败：没有可截取的正文或候选片段')
                    degraded = True
                    stage_index += 1
                    continue
                summary_text = ' '.join(text.split())[:self.policy.summary_chars]
                evidence.append(_summary_evidence(request, summary_text, candidates))
                notes.append(f'本地摘要降级：从 {len(text)} 字符截取 '
                             f'{len(summary_text)} 字符；不是新抓取，仍为 verified=False')
                return self._finish(
                    'degraded', request, attempts, evidence, notes, gaps, candidates,
                    stage, True, remaining, elapsed, last_error, emit)

            per_stage = sum(1 for item in attempts if item.stage == stage)
            while True:
                if remaining <= 0 or elapsed >= self.policy.max_elapsed_s:
                    _gap(gaps, 'budget_exhausted')
                    notes.append('预算耗尽，停止重试；已得证据与候选保留')
                    status = 'budget_exhausted'
                    break
                if per_stage >= self.policy.max_attempts_per_stage:
                    _gap(gaps, f'{stage}:retry_exhausted')
                    notes.append(f'{stage} 达到单阶段尝试上限 '
                                 f'{self.policy.max_attempts_per_stage}')
                    degraded = True
                    stage_index += 1
                    if stage_index < len(request.stages):
                        current_stage = request.stages[stage_index]
                        notes.append(f'降级到 {current_stage} 阶段')
                    emit()
                    break

                outcome = self._invoke(stage, request, target_url)
                remaining -= 1
                elapsed += outcome.elapsed_s
                per_stage += 1
                record = AttemptRecord(
                    stage=stage, attempt=per_stage,
                    status='ok' if outcome.ok else 'failed',
                    failure_kind='' if outcome.ok else outcome.failure_kind,
                    retryable=False if outcome.ok else is_retryable(outcome.failure_kind),
                    reason=outcome.reason,
                    elapsed_ms=max(0, round(outcome.elapsed_s * 1000)),
                    evidence_id=(outcome.evidence.capture_id
                                 if outcome.ok and outcome.evidence else ''))
                attempts.append(record)
                if not outcome.ok:
                    last_error = outcome.reason
                emit()

                if outcome.ok:
                    if stage == 'search':
                        candidates = [dict(item) for item in outcome.candidates]
                        notes.append(f'search 成功：得到 {len(candidates)} 个 https 候选')
                        stage_index += 1
                        if stage_index < len(request.stages):
                            current_stage = request.stages[stage_index]
                        emit()
                        break
                    if outcome.evidence is not None:
                        if all(item.capture_id != outcome.evidence.capture_id
                               for item in evidence):
                            evidence.append(outcome.evidence)
                        notes.append(f'{stage} 成功，取得证据 {outcome.evidence.capture_id}')
                        return self._finish(
                            'degraded' if degraded else 'ok', request, attempts,
                            evidence, notes, gaps, candidates, stage, degraded,
                            remaining, elapsed, last_error, emit)

                kind = outcome.failure_kind or 'unknown'
                if kind == 'blocked':
                    notes.append(f'{stage} 被外部阻断（{outcome.reason}）：'
                                 '登录墙/验证码/fake-IP 不在本层解决，不绕过')
                if kind == 'budget':
                    notes.append(f'{stage} 的 ToolRouter 内部预算已耗尽；'
                                 '这与 Fallback 调用预算不是同一本账')
                retryable = is_retryable(kind)
                if retryable and remaining <= 0:
                    _gap(gaps, 'budget_exhausted')
                    notes.append(f'{stage} 失败（{kind}）：{_short(outcome.reason)}；'
                                 '且调用预算已耗尽')
                    status = 'budget_exhausted'
                    break
                if retryable and elapsed >= self.policy.max_elapsed_s:
                    _gap(gaps, 'budget_exhausted')
                    notes.append(f'{stage} 失败（{kind}）：{_short(outcome.reason)}；'
                                 '且总时限已耗尽')
                    status = 'budget_exhausted'
                    break
                if retryable and per_stage < self.policy.max_attempts_per_stage:
                    notes.append(f'{stage} 第 {per_stage} 次失败（{kind}）：'
                                 f'{_short(outcome.reason)}；按可重试策略重试')
                    continue
                if retryable:
                    notes.append(f'{stage} 可重试失败已达上限 '
                                 f'{self.policy.max_attempts_per_stage}；'
                                 f'最后失败：{_short(outcome.reason)}')
                else:
                    notes.append(f'{stage} 失败（{kind}），不可重试，直接降级；'
                                 f'原因：{_short(outcome.reason)}')
                _gap(gaps, f'{stage}:{kind}')
                degraded = True
                stage_index += 1
                if stage_index < len(request.stages):
                    current_stage = request.stages[stage_index]
                    notes.append(f'降级到 {current_stage} 阶段')
                    emit()
                break

            if status:
                break
            if stage_index < len(request.stages):
                continue
            break

        if not status:
            if evidence:
                status = 'degraded' if degraded else 'ok'
            else:
                status = 'failed'
                if not gaps:
                    _gap(gaps, 'no_evidence')
                notes.append('降级链已穷尽，没有取得可引用证据')
        return self._finish(status, request, attempts, evidence, notes, gaps, candidates,
                            current_stage, degraded, remaining, elapsed, last_error, emit)

    # ------------------------------------------------------------------ 内部
    def _invoke(self, stage: str, request: FallbackRequest,
                target_url: str | None) -> _Outcome:
        started = self._clock()
        try:
            if stage == 'search':
                call = self.router.search(request.query, limit=self.policy.search_limit)
            elif stage == 'fetch':
                call = self.router.fetch(target_url or '')
            else:
                call = self.router.ocr(request.image)
        except Exception as exc:  # noqa: BLE001 - 供应商异常统一转失败，由本层决定重试/降级
            elapsed = self._elapsed(started)
            reason = f'{type(exc).__name__}: {exc}'
            if elapsed > self.policy.request_timeout_s:
                return _Outcome(False, self._timeout_reason(elapsed), 'timeout',
                                elapsed_s=elapsed)
            return _Outcome(False, reason, classify_failure(reason), elapsed_s=elapsed)

        elapsed = self._elapsed(started)
        if elapsed > self.policy.request_timeout_s:
            # 迟到结果不采信：超时就是失败，避免把不可控等待当成正常路径。
            return _Outcome(False, self._timeout_reason(elapsed), 'timeout',
                            elapsed_s=elapsed)
        try:
            return self._normalise_call(stage, call, elapsed)
        except Exception as exc:  # noqa: BLE001 - 坏 ToolCall 不能绕过预算/降级
            return _Outcome(False, f'结果规范化失败：{type(exc).__name__}: {exc}',
                            'invalid', elapsed_s=elapsed)

    def _normalise_call(self, stage: str, call: Any, elapsed: float) -> _Outcome:
        status = str(getattr(call, 'status', '') or '')
        reason = str(getattr(call, 'reason', '') or '')
        try:
            raw_ok = bool(getattr(call, 'ok', False))
        except Exception:  # noqa: BLE001 - 属性异常按失败处理，不向上冒泡
            raw_ok = False
        ok = status == 'ok' or raw_ok
        evidence = getattr(call, 'evidence', None)
        result = getattr(call, 'result', None)
        if evidence is None and result is not None:
            try:
                evidence = to_evidence(result)
            except Exception:  # noqa: BLE001 - 供应商结果不是 Evidence 时按无证据处理
                evidence = None
        if not isinstance(evidence, Evidence):
            evidence = None
        if ok:
            if stage == 'search':
                candidates = _normalise_candidates(getattr(call, 'candidates', ()))
                if not candidates and result is not None:
                    try:
                        candidates = _normalise_candidates(to_search_candidates(result))
                    except Exception:  # noqa: BLE001 - 非 ProviderResult 时按无候选处理
                        candidates = ()
                if not candidates:
                    return _Outcome(False, reason or '搜索没有可用候选（https）',
                                    'not_found', elapsed_s=elapsed)
                return _Outcome(True, candidates=candidates, elapsed_s=elapsed)
            if evidence is None or not evidence.text.strip():
                return _Outcome(False, reason or '结果缺少可引用正文', 'invalid',
                                elapsed_s=elapsed)
            return _Outcome(True, evidence=evidence, elapsed_s=elapsed)
        failure_kind = classify_failure(reason, status=status)
        return _Outcome(False, reason or status or 'provider 调用失败', failure_kind,
                        elapsed_s=elapsed)

    def _elapsed(self, started: float) -> float:
        try:
            now = float(self._clock())
        except Exception:  # noqa: BLE001 - 坏时钟不能拖垮取证
            return 0.0
        return max(0.0, now - float(started))

    def _timeout_reason(self, elapsed: float) -> str:
        return (f'单请求超时：{elapsed:.3f}s 超过阈值 '
                f'{self.policy.request_timeout_s:g}s')

    def _finish(self, status: str, request: FallbackRequest,
                attempts: list[AttemptRecord], evidence: list[Evidence],
                notes: list[str], gaps: list[str], candidates: list[dict[str, str]],
                stage: str, degraded: bool, remaining: int, elapsed: float,
                last_error: str, emit: Callable[[], None]) -> FallbackResult:
        state = FallbackState(request_id=request.request_id,
                              attempts=tuple(attempts), last_error=last_error,
                              stage=stage, degraded=degraded,
                              remaining_budget=max(0, remaining),
                              elapsed_s=round(float(elapsed), 6),
                              notes=tuple(notes), gaps=tuple(gaps),
                              evidence=tuple(evidence),
                              candidates=tuple(dict(item) for item in candidates))
        result = FallbackResult(status=status, attempts=tuple(attempts),
                                evidence=tuple(evidence), notes=tuple(notes),
                                gaps=tuple(gaps),
                                candidates=tuple(dict(item) for item in candidates),
                                state=state)
        emit()
        return result


# --------------------------------------------------------------------------- 小工具
def _latest_ok(attempts: Sequence[AttemptRecord], stage: str) -> AttemptRecord | None:
    for record in reversed(attempts):
        if record.stage != stage:
            continue
        return record if record.status == 'ok' else None
    return None


def _first_candidate_url(candidates: Sequence[Mapping[str, Any]]) -> str:
    for item in candidates:
        url = item.get('url')
        if isinstance(url, str) and url.startswith('https://'):
            return url
    return ''


def _summary_source(request: FallbackRequest, evidence: Sequence[Evidence],
                    candidates: Sequence[Mapping[str, Any]]) -> str:
    parts: list[str] = [item.text for item in evidence if item.text.strip()]
    if request.fallback_text.strip():
        parts.append(request.fallback_text)
    for item in candidates:
        content = item.get('content')
        if isinstance(content, str) and content.strip():
            parts.append(content)
        snippet = item.get('snippet')
        if isinstance(snippet, str) and snippet.strip():
            parts.append(snippet)
    return '\n'.join(part.strip() for part in parts if part.strip())


def _summary_evidence(request: FallbackRequest, text: str,
                      candidates: Sequence[Mapping[str, Any]]) -> Evidence:
    digest = hashlib.sha256(f'{request.request_id}:{text}'.encode()).hexdigest()
    source_url = request.url or _first_candidate_url(candidates)
    return Evidence(
        capture_id=stable_id('capture_', {'request_id': request.request_id,
                                          'kind': 'summary', 'text': text}),
        page_version=f'sha256:{digest}',
        region='provider:summary',
        extraction='http',
        text=text,
        source_url=source_url,
        verified=False,
        note=('本地摘要降级：仅截取已获文本，不是新抓取、不是模型结论；'
              '仍为 verified=False'),
        at='',
    )


def run_fallback(router: RouterLike, request: FallbackRequest, *,
                 policy: FallbackPolicy | None = None,
                 state: FallbackState | None = None,
                 on_progress: Callable[[FallbackState], None] | None = None) -> FallbackResult:
    """一次性便捷入口；等价于构造 :class:`FallbackRunner` 后调用 ``run``。"""
    return FallbackRunner(router, policy=policy).run(
        request, state=state, on_progress=on_progress)


__all__ = [
    'ATTEMPT_STATUSES',
    'DEFAULT_CHAIN',
    'FAILURE_KINDS',
    'FALLBACK_SCHEMA',
    'RESULT_STATUSES',
    'RETRYABLE_KINDS',
    'STAGES',
    'AttemptRecord',
    'FallbackPolicy',
    'FallbackRequest',
    'FallbackResult',
    'FallbackRunner',
    'FallbackState',
    'RouterLike',
    'classify_failure',
    'is_retryable',
    'run_fallback',
]
