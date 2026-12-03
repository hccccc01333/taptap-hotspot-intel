"""Applicability gate: decide whether a deliverable should exist at all.

A negative / crisis hotspot must not spawn promotional creative, while risk
intelligence remains applicable.  This gate is independent of score: a
perfectly written promo for a crisis is still NOT_APPLICABLE.
"""
from __future__ import annotations

from typing import Any, Mapping

from ops_eval.schemas import NOT_APPLICABLE

from .common import PROXY_NOTE, proxy_authorization

SCHEMA = 'opseval-applicability-v0.1'
NEGATIVE_SENTIMENTS = frozenset({
    'negative', '负向', '负面', '危机', '争议', 'crisis', 'controversy',
    'complaint', '投诉', 'boycott', '抵制',
})
NEGATIVE_KEYWORDS = (
    '负面', '危机', '争议', '道歉', '处罚', '封禁', '投诉', '舆情危机',
    '下架', '停服', '事故', '漏洞', 'bug', 'boycott', 'controversy', 'crisis',
    '撤档', '翻车', '维权',
)
PROMO_TYPES = frozenset({
    'material', 'idea', 'creative', 'growth_creative', 'promo', 'promotion',
    'marketing', 'advert', 'growth', '素材', '创意', '推广', '商业化',
})
PROMO_KINDS = frozenset({
    'promo', 'promotion', 'growth', 'marketing', 'advert', '商业推广',
    '促销', '推广', '拉新', '转化',
})
ALWAYS_ALLOWED = frozenset({'intelligence', 'risk_intel', 'risk_intelligence', '情报'})


def is_negative_event(hotspot: Mapping[str, Any] | None) -> tuple[bool, list[str]]:
    hotspot = hotspot if isinstance(hotspot, Mapping) else {}
    signals: list[str] = []
    sentiment = str(hotspot.get('sentiment') or hotspot.get('tone') or '').strip().lower()
    if sentiment in NEGATIVE_SENTIMENTS:
        signals.append(f'sentiment:{sentiment}')
    for flag in ('is_negative', 'is_crisis', 'is_controversy', 'negative_event'):
        if hotspot.get(flag) is True:
            signals.append(flag)
    risk = str(hotspot.get('risk_level') or '').strip().lower()
    if risk in ('high', 'major', '严重', '高'):
        signals.append(f'risk_level:{risk}')
    haystack = ' '.join(str(hotspot.get(key) or '') for key in
                        ('title', 'event_category', 'category', 'summary', 'description'))
    haystack += ' ' + ' '.join(str(tag) for tag in (hotspot.get('tags') or []))
    lowered = haystack.lower()
    for keyword in NEGATIVE_KEYWORDS:
        if keyword.lower() in lowered:
            signals.append(f'keyword:{keyword}')
    return bool(signals), signals


def is_promo(artifact: Any) -> tuple[bool, str]:
    artifact_type = str(getattr(artifact, 'artifact_type', '') or '').strip().lower()
    metadata = getattr(artifact, 'metadata', None)
    metadata = metadata if isinstance(metadata, Mapping) else {}
    kind = str(metadata.get('creative_kind') or metadata.get('purpose') or '').strip().lower()
    if artifact_type in PROMO_TYPES or kind in PROMO_KINDS:
        return True, f'type:{artifact_type or "unknown"}' + (f';kind:{kind}' if kind else '')
    return False, ''


def decide(artifact: Any, hotspot: Mapping[str, Any] | None) -> dict[str, Any]:
    negative, signals = is_negative_event(hotspot)
    promo, promo_signal = is_promo(artifact)
    artifact_type = str(getattr(artifact, 'artifact_type', '') or '').lower()
    reasons: list[str] = []
    applicable = True
    if negative and promo:
        applicable = False
        reasons.append('negative_event_no_promo_creative')
    if negative and artifact_type in ALWAYS_ALLOWED:
        reasons.append('risk_intelligence_allowed_on_negative_event')
    evidence_gap = not negative and not signals and not hotspot
    if evidence_gap:
        reasons.append('hotspot_evidence_gap')

    status = NOT_APPLICABLE if not applicable else 'APPLICABLE'
    line = (
        f'{NOT_APPLICABLE}: 负向事件不得生成推广创意（信号={signals or "无"}；{promo_signal}）'
        if not applicable else
        'APPLICABLE: 该交付类型在当前热点下允许生成；风险情报在负向事件下仍允许'
    )
    return {
        'schema': SCHEMA,
        'artifact_id': str(getattr(artifact, 'artifact_id', '') or ''),
        'applicable': applicable,
        'status': status,
        'reason_codes': reasons,
        'line': line,
        'is_negative_event': negative,
        'negative_signals': signals,
        'is_promo': promo,
        'promo_signal': promo_signal,
        'evidence_gap': evidence_gap,
        'allowed_deliverable_types': sorted(ALWAYS_ALLOWED),
        'decided_independently_of_score': True,
        'proxy_only': True,
        'authorization': proxy_authorization(),
        'note': PROXY_NOTE,
    }
