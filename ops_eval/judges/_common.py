"""Shared (non-model) machinery for the seven judge role strategies.

This module mirrors the bias-control contract of ``context/ops_judge.py``:
strict JSON, anonymous material equalisation, position/order recording, and
no model credentials in the library.  Tests use deterministic stub clients.

A ROLE is a strategy (prompt + knowledge boundary + output contract), NOT a
deployment: any certified model family may play any role, and one role may be
played by several families across sessions.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ops_eval.rubrics.anchors import (
    DIMENSION_LABELS, VETO_CODES, anchors_sha256, dimension_index,
    sensitivity_analysis_note,
)
from ops_eval.schemas import (
    ACCEPTANCE_STATES, JUDGE_ROLES, Artifact, Judgment,
)

SCHEMA = 'opseval-judges-v0.1'
CONFIG_PATH = Path(__file__).resolve().parents[1] / 'config.yaml'
MAX_EXCERPT_CHARS = 1200
SCORE_MIN, SCORE_MAX = 0, 4
SCORING_STATES = frozenset({'ACCEPT', 'REVISE', 'REJECT', 'ABSTAIN', 'NOT_APPLICABLE'})


class JudgeClient(Protocol):
    """Same call signature as context/ops_judge.py JudgeClient (no keys here)."""

    def complete(self, prompt: str, *, model: str, max_tokens: int,
                 event_id: str, session: str) -> dict[str, Any]:
        ...


@dataclass(frozen=True)
class RoleDefinition:
    name: str
    title: str
    system_prompt: str
    knowledge_scopes: tuple[str, ...]
    dimensions: tuple[str, ...]
    rubric_ids: tuple[str, ...]
    veto_codes: tuple[str, ...] = ()
    artifact_types: tuple[str, ...] = ()


@dataclass(frozen=True)
class RoleVerdict:
    role: str
    verdict: str
    scores: dict[str, int] = field(default_factory=dict)
    reasons: dict[str, str] = field(default_factory=dict)
    evidence_refs: tuple[str, ...] = ()
    veto_candidates: tuple[dict[str, Any], ...] = ()
    valid: bool = True
    invalid_reason: str = ''
    raw_sha256: str = ''

    def as_dict(self) -> dict[str, Any]:
        return {
            'role': self.role, 'verdict': self.verdict,
            'scores': dict(self.scores), 'reasons': dict(self.reasons),
            'evidence_refs': list(self.evidence_refs),
            'veto_candidates': [dict(v) for v in self.veto_candidates],
            'valid': self.valid, 'invalid_reason': self.invalid_reason,
            'raw_sha256': self.raw_sha256,
        }


def canonical_text(value: Any) -> str:
    return re.sub(r'\s+', ' ', str(value or '')).strip()


def sha256_text(text: str) -> str:
    return hashlib.sha256(canonical_text(text).encode('utf-8')).hexdigest()


def session_for(model_id: str, role: str, request_id: str) -> str:
    """One independent session per (model, role, request) when configured."""
    return f'opseval::{model_id}::{role}::{request_id}'


def _dim_anchor_lines(role: RoleDefinition) -> str:
    index = dimension_index()
    lines: list[str] = []
    for name in role.dimensions:
        dim = index[name]
        lines.append(f"- {name}（{DIMENSION_LABELS[name]}）：0..4 分，{dim.anchors['0']} / "
                     f"1: {dim.anchors['1']} / 2: {dim.anchors['2']} / "
                     f"3: {dim.anchors['3']} / 4: {dim.anchors['4']}")
    return '\n'.join(lines)


def build_role_prompt(role: RoleDefinition, artifact: Artifact, *,
                      max_chars: int = MAX_EXCERPT_CHARS,
                      extra_context: str = '') -> tuple[str, dict[str, Any]]:
    """Build a blind, scope-limited prompt.  No generator identity is exposed.

    The generator family must be stripped by the caller; this function never
    reads ``artifact.generator_model`` / ``artifact.generator_family``.
    """
    text = canonical_text(artifact.content)[:max_chars]
    contract = {
        'verdict': '|'.join(sorted(SCORING_STATES)),
        'scores': {name: 'integer 0-4' for name in role.dimensions},
        'reasons': {name: 'one material-based sentence' for name in role.dimensions},
        'evidence_refs': ['<=8 verifiable locator strings'],
        'veto_candidates': [
            {'code': 'one of ' + '|'.join(role.veto_codes),
             'evidence_ref': 'verifiable locator', 'quote': 'verbatim excerpt'}
        ],
        'instruction': (
            '只输出合法 JSON，不要 Markdown 代码围栏。scores 的键必须恰好是本角色职责内的维度；'
            '若 verdict 为 ABSTAIN 或 NOT_APPLICABLE，scores 可为空对象。'
            '任何否决候选都必须附可定位证据；没有证据的怀疑不要提交。'
        ),
    }
    payload = {
        'schema': SCHEMA,
        'role': role.name,
        'knowledge_scope': list(role.knowledge_scopes),
        'artifact_type': artifact.artifact_type,
        'artifact_id': artifact.artifact_id,
        'anchors': _dim_anchor_lines(role),
        'material': text,
        'extra_context': canonical_text(extra_context),
        'output_contract': contract,
        'policy_notice': sensitivity_analysis_note(),
    }
    prompt = role.system_prompt + '\n\n' + json.dumps(
        payload, ensure_ascii=False, sort_keys=True)
    meta = {
        'role': role.name,
        'shown_chars': len(text),
        'truncated': len(canonical_text(artifact.content)) > max_chars,
        'artifact_sha256': sha256_text(artifact.content),
        'anchors_sha256': anchors_sha256(),
        'prompt_sha256': sha256_text(prompt),
    }
    return prompt, meta


def parse_role_response(role: RoleDefinition, content: str, *,
                        strict_scope: bool = True) -> RoleVerdict:
    """Strict JSON parse + role-scope isolation enforcement."""
    raw = str(content or '').strip()
    digest = sha256_text(raw)
    if raw.startswith('```'):
        raw = re.sub(r'^```[a-zA-Z]*\s*', '', raw)
        raw = re.sub(r'\s*```$', '', raw)
    start, end = raw.find('{'), raw.rfind('}')
    if start < 0 or end <= start:
        return RoleVerdict(role.name, 'invalid', valid=False,
                           invalid_reason='judge 未返回 JSON', raw_sha256=digest)
    try:
        value = json.loads(raw[start:end + 1])
    except json.JSONDecodeError:
        return RoleVerdict(role.name, 'invalid', valid=False,
                           invalid_reason='judge JSON 解析失败', raw_sha256=digest)
    if not isinstance(value, dict):
        return RoleVerdict(role.name, 'invalid', valid=False,
                           invalid_reason='顶层不是对象', raw_sha256=digest)

    verdict = str(value.get('verdict', '')).strip().upper()
    if verdict not in ACCEPTANCE_STATES:
        return RoleVerdict(role.name, 'invalid', valid=False,
                           invalid_reason=f'verdict 非法: {verdict}', raw_sha256=digest)

    scores_raw = value.get('scores') if isinstance(value.get('scores'), dict) else {}
    out_of_scope = sorted(set(scores_raw) - set(role.dimensions))
    if strict_scope and out_of_scope:
        return RoleVerdict(role.name, 'invalid', valid=False,
                           invalid_reason='out_of_scope_dimensions: ' + ','.join(out_of_scope),
                           raw_sha256=digest)
    scores: dict[str, int] = {}
    if verdict in SCORING_STATES and verdict not in ('ABSTAIN', 'NOT_APPLICABLE'):
        for name in role.dimensions:
            try:
                score = int(scores_raw[name])
            except (KeyError, TypeError, ValueError):
                return RoleVerdict(role.name, 'invalid', valid=False,
                                   invalid_reason=f'scores.{name} 缺失或非整数',
                                   raw_sha256=digest)
            if not SCORE_MIN <= score <= SCORE_MAX:
                return RoleVerdict(role.name, 'invalid', valid=False,
                                   invalid_reason=f'scores.{name} 越界',
                                   raw_sha256=digest)
            scores[name] = score
    elif out_of_scope:
        return RoleVerdict(role.name, 'invalid', valid=False,
                           invalid_reason='out_of_scope_dimensions: ' + ','.join(out_of_scope),
                           raw_sha256=digest)

    reasons_raw = value.get('reasons') if isinstance(value.get('reasons'), dict) else {}
    reasons = {str(k): str(v).strip()[:600] for k, v in reasons_raw.items()
               if str(k) in role.dimensions}

    refs_raw = value.get('evidence_refs')
    evidence_refs = tuple(str(x).strip()[:300] for x in refs_raw
                          if isinstance(refs_raw, list) and str(x).strip())[:8]

    veto_candidates: list[dict[str, Any]] = []
    raw_vetoes = value.get('veto_candidates')
    if isinstance(raw_vetoes, list):
        for item in raw_vetoes:
            if not isinstance(item, dict):
                continue
            code = str(item.get('code', '')).strip()
            if code not in VETO_CODES:
                continue
            if strict_scope and code not in role.veto_codes:
                continue  # silent, explicit duty boundary: never a veto from outside duty
            ref = str(item.get('evidence_ref', '')).strip()
            if not ref:
                continue  # no evidence -> suspicion, not a veto candidate
            veto_candidates.append({
                'code': code, 'evidence_ref': ref,
                'quote': str(item.get('quote', '')).strip()[:400],
                'nominated_by_role': role.name,
            })
    return RoleVerdict(role.name, verdict, scores, reasons, evidence_refs,
                       tuple(veto_candidates), True, '', digest)


def weighted_score(scores: dict[str, int], rubric_id: str) -> float | None:
    """Normalise 0-4 anchor scores to a 0-100 proxy score (diagnostic only).

    Only supplied dimensions are used; missing dimensions reduce effective
    coverage and must be reported, never silently treated as full marks.
    """
    index = dimension_index_for_rubric(rubric_id)
    total_w = 0.0
    acc = 0.0
    for name, score in scores.items():
        if name in index and SCORE_MIN <= score <= SCORE_MAX:
            total_w += index[name]
            acc += index[name] * (score / SCORE_MAX)
    return round(100.0 * acc / total_w, 2) if total_w > 0 else None


def dimension_index_for_rubric(rubric_id: str) -> dict[str, float]:
    from ops_eval.rubrics.anchors import get_rubric
    return {d.name: d.weight for d in get_rubric(rubric_id)}


def effective_coverage(scores: dict[str, int], rubric_id: str) -> float:
    """Fraction of rubric weight actually scored (0..1)."""
    weights = dimension_index_for_rubric(rubric_id)
    if not weights:
        return 0.0
    return round(sum(weights[n] for n in scores if n in weights) / sum(weights.values()), 4)


def make_judgment(role: RoleDefinition, verdict: RoleVerdict, *,
                  request_id: str, model: str, family: str, mode: str,
                  order: str, rubric_id: str, prompt_sha256: str = '',
                  content_sha256: str = '') -> Judgment:
    """Freeze one raw call into the immutable schemas.Judgment contract."""
    return Judgment(
        request_id=request_id, judge_model=model, judge_family=family,
        role=role.name, mode=mode, order=order, verdict=verdict.verdict,
        scores={k: float(v) for k, v in verdict.scores.items()},
        reasons=dict(verdict.reasons), valid=verdict.valid,
        prompt_sha256=prompt_sha256, content_sha256=content_sha256,
        flagged_issues=tuple(v['code'] for v in verdict.veto_candidates),
        called_at='',
    )


def read_config_section(section: str) -> dict[str, Any]:
    """Minimal YAML reader for scalar key: value pairs (no PyYAML dependency)."""
    out: dict[str, Any] = {}
    in_section = False
    for line in CONFIG_PATH.read_text(encoding='utf-8').splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        if not line[0].isspace():
            in_section = line.strip().rstrip(':') == section
            continue
        if not in_section:
            continue
        if ':' not in line:
            continue
        key, raw = line.strip().split(':', 1)
        raw = raw.split('#', 1)[0].strip()
        if raw.lower() in ('true', 'false'):
            out[key] = raw.lower() == 'true'
        else:
            try:
                out[key] = int(raw)
            except ValueError:
                out[key] = raw.strip('"\'')
    return out


class StubClient:
    """Deterministic offline judge client: returns queued JSON contents.

    No API key, no network, no paid fallback.  Any call after the queue is
    exhausted is an error, so tests cannot silently pass on invented output.
    """

    def __init__(self, responses: list[dict[str, Any]] | list[str]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def complete(self, prompt: str, *, model: str, max_tokens: int,
                 event_id: str, session: str) -> dict[str, Any]:
        if not self.responses:
            raise AssertionError('StubClient 响应队列已耗尽')
        response = self.responses.pop(0)
        self.calls.append({
            'prompt': prompt, 'model': model, 'max_tokens': max_tokens,
            'event_id': event_id, 'session': session,
        })
        if isinstance(response, str):
            return {'content': response}
        return dict(response)


__all__ = [
    'SCHEMA', 'SCORE_MIN', 'SCORE_MAX', 'SCORING_STATES', 'JudgeClient',
    'RoleDefinition', 'RoleVerdict', 'Artifact', 'Judgment', 'JUDGE_ROLES',
    'canonical_text', 'sha256_text', 'session_for', 'build_role_prompt',
    'parse_role_response', 'weighted_score', 'effective_coverage',
    'make_judgment', 'read_config_section', 'StubClient',
]
