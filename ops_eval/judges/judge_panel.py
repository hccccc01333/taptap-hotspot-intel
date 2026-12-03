"""Dynamic panel of five CERTIFIED judges.

Invariants (from config.yaml judges:):
  * active panel size = 5 (configurable but never silently changed mid-run);
  * >= 3 independent model families among active judges;
  * the artifact generator's family is excluded (self-preference control);
  * only certified tiers S/A/B are eligible (certification_required);
  * a backup from the SAME certified tier is reserved;
  * the panel version is a deterministic hash and is frozen for an experiment;
  * on quota exhaustion: HOLD and STOP.  No paid fallback, no free-but-lower
    standard substitution, no silent model swap.

Roles are strategies, not deployments: assign_roles() maps each role to a
certified model; one model may play several roles in independent sessions.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

from ops_eval.rubrics.anchors import anchors_sha256
from ops_eval.schemas import JUDGE_ROLES, JUDGE_TIERS

from ._common import read_config_section, session_for

SCHEMA = 'opseval-judge-panel-v0.1'
CERTIFIED_TIERS = ('S', 'A', 'B')
TIER_RANK = {tier: i for i, tier in enumerate(CERTIFIED_TIERS)}


class PanelError(RuntimeError):
    """Base class for non-recoverable panel construction violations."""


class FrozenPanelViolation(PanelError):
    """A frozen experiment would silently change its judge lineup."""


class QuotaExhausted(PanelError):
    """Free-model quota ran out; holding is mandatory."""


@dataclass(frozen=True)
class JudgeCandidate:
    model_id: str
    family: str
    version: str
    tier: str
    quota_remaining: int = 0
    available: bool = True
    independent_session: bool = True
    certified_split: str = 'validation'


@dataclass(frozen=True)
class JudgeSlot:
    model_id: str
    family: str
    version: str
    tier: str
    quota_remaining: int

    def as_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass(frozen=True)
class PanelSpec:
    version: str
    revision: int
    experiment_id: str
    generator_family: str
    active: tuple[JudgeSlot, ...]
    backups: tuple[JudgeSlot, ...]
    panel_tier: str
    distinct_families: int
    frozen: bool
    status: str
    hold_reasons: tuple[str, ...]
    config: dict[str, Any] = field(default_factory=dict)
    anchors_sha256: str = ''
    schema: str = SCHEMA

    def as_dict(self) -> dict[str, Any]:
        return {
            'version': self.version, 'revision': self.revision,
            'experiment_id': self.experiment_id,
            'generator_family': self.generator_family,
            'active': [s.as_dict() for s in self.active],
            'backups': [s.as_dict() for s in self.backups],
            'panel_tier': self.panel_tier,
            'distinct_families': self.distinct_families,
            'frozen': self.frozen, 'status': self.status,
            'hold_reasons': list(self.hold_reasons),
            'config': dict(self.config), 'anchors_sha256': self.anchors_sha256,
            'schema': self.schema,
        }


def panel_config(overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    cfg = read_config_section('judges')
    if overrides:
        cfg.update(dict(overrides))
    cfg.setdefault('active_panel_size', 5)
    cfg.setdefault('min_independent_families', 3)
    cfg.setdefault('exclude_generator_family', True)
    cfg.setdefault('certification_required', True)
    cfg.setdefault('independent_sessions', True)
    return cfg


def _slot(candidate: JudgeCandidate) -> JudgeSlot:
    return JudgeSlot(candidate.model_id, candidate.family, candidate.version,
                     candidate.tier, candidate.quota_remaining)


def _eligible(candidates: Iterable[JudgeCandidate], generator_family: str,
              cfg: Mapping[str, Any]) -> list[JudgeCandidate]:
    out: list[JudgeCandidate] = []
    for c in candidates:
        if not c.available or c.quota_remaining <= 0:
            continue
        if cfg.get('certification_required', True) and c.tier not in CERTIFIED_TIERS:
            continue
        if cfg.get('exclude_generator_family', True) and c.family == generator_family:
            continue
        if cfg.get('independent_sessions', True) and not c.independent_session:
            continue
        out.append(c)
    return sorted(out, key=lambda c: (TIER_RANK.get(c.tier, 99), c.model_id))


def _select_active(pool: list[JudgeCandidate], size: int,
                   min_families: int) -> list[JudgeCandidate]:
    chosen: list[JudgeCandidate] = []
    used_families: set[str] = set()
    # Pass 1: one per family, in certified-tier order, for family independence.
    for candidate in pool:
        if len(chosen) >= size:
            break
        if candidate.family not in used_families:
            chosen.append(candidate)
            used_families.add(candidate.family)
    # Pass 2: fill remaining seats from any family, still tier-ranked.
    for candidate in pool:
        if len(chosen) >= size:
            break
        if candidate not in chosen:
            chosen.append(candidate)
    if len(chosen) < size or len({c.family for c in chosen}) < min_families:
        return []
    return chosen


def _panel_version(active: tuple[JudgeSlot, ...], backups: tuple[JudgeSlot, ...],
                   generator_family: str, experiment_id: str,
                   cfg: Mapping[str, Any], revision: int) -> str:
    payload = {
        'schema': SCHEMA, 'revision': revision,
        'experiment_id': experiment_id, 'generator_family': generator_family,
        'active': [s.as_dict() for s in active],
        'backups': [s.as_dict() for s in backups],
        'config': dict(cfg), 'anchors_sha256': anchors_sha256(),
    }
    digest = hashlib.sha256(json.dumps(
        payload, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()
    return f'panel-{digest[:16]}'


def _hold(version: str, revision: int, experiment_id: str, generator_family: str,
          cfg: Mapping[str, Any], frozen: bool, reasons: tuple[str, ...]) -> PanelSpec:
    return PanelSpec(
        version=version, revision=revision, experiment_id=experiment_id,
        generator_family=generator_family, active=(), backups=(),
        panel_tier='', distinct_families=0, frozen=frozen, status='hold',
        hold_reasons=reasons, config=dict(cfg), anchors_sha256=anchors_sha256(),
    )


def build_panel(candidates: Iterable[JudgeCandidate], generator_family: str, *,
                experiment_id: str = '', frozen: bool = False,
                previous: PanelSpec | None = None,
                config_overrides: Mapping[str, Any] | None = None) -> PanelSpec:
    """Construct a ready/hold panel; never silently swap a frozen lineup."""
    candidates = list(candidates)
    cfg = panel_config(config_overrides)
    size = int(cfg['active_panel_size'])
    min_families = int(cfg['min_independent_families'])
    revision = previous.revision + 1 if previous else 1
    if previous is not None and frozen and previous.experiment_id != experiment_id:
        raise FrozenPanelViolation('冻结实验的 experiment_id 不得改变')

    eligible = _eligible(candidates, generator_family, cfg)
    active_candidates = _select_active(eligible, size, min_families)
    if not active_candidates:
        reasons: list[str] = []
        if not any(c.quota_remaining > 0 for c in candidates):
            reasons.append('quota_exhausted: 免费额度耗尽，HOLD 且不降级、不转付费')
        if any(c.tier not in CERTIFIED_TIERS for c in candidates):
            reasons.append('certification_required: 未认证模型不得上评审席')
        reasons.append(f'insufficient_panel: 少于 {size} 席或独立家族少于 {min_families}')
        return _hold(_panel_version((), (), generator_family, experiment_id,
                                    cfg, revision), revision, experiment_id,
                     generator_family, cfg, frozen, tuple(reasons))

    active = tuple(_slot(c) for c in active_candidates)
    chosen_ids = {c.model_id for c in active_candidates}
    panel_tier = max((c.tier for c in active_candidates),
                     key=lambda t: TIER_RANK.get(t, 99))
    # Backup must come from the SAME certified tier as the panel.
    backups = tuple(_slot(c) for c in eligible
                    if c.model_id not in chosen_ids and c.tier == panel_tier)
    if not backups:
        return _hold(_panel_version(active, (), generator_family, experiment_id,
                                    cfg, revision), revision, experiment_id,
                     generator_family, cfg, frozen,
                     ('no_same_tier_backup: 必须与评审席同认证等级备份',))
    version = _panel_version(active, backups, generator_family, experiment_id,
                             cfg, revision)
    if previous is not None and frozen:
        prev_active = {(s.model_id, s.version) for s in previous.active}
        prev_backup = {(s.model_id, s.version) for s in previous.backups}
        if (prev_active != {(s.model_id, s.version) for s in active}
                or prev_backup != {(s.model_id, s.version) for s in backups}):
            raise FrozenPanelViolation(
                '冻结实验不得静默换模型/版本；需要显式新实验编号与新版 panel')
    return PanelSpec(
        version=version, revision=revision, experiment_id=experiment_id,
        generator_family=generator_family, active=active, backups=backups,
        panel_tier=panel_tier,
        distinct_families=len({s.family for s in active}),
        frozen=frozen, status='ready', hold_reasons=(),
        config=dict(cfg), anchors_sha256=anchors_sha256(),
    )


def check_quota(spec: PanelSpec,
                candidates: Iterable[JudgeCandidate]) -> list[str]:
    remaining = {c.model_id: c.quota_remaining for c in candidates}
    return [s.model_id for s in spec.active + spec.backups
            if remaining.get(s.model_id, 0) <= 0]


def session_map(spec: PanelSpec, role: str, request_id: str) -> dict[str, str]:
    """Independent session per (judge, role, request) as config requires."""
    if spec.status != 'ready':
        raise PanelError('panel 未就绪，不能生成评审会话')
    return {s.model_id: session_for(s.model_id, role, request_id)
            for s in spec.active}


def run_guard(spec: PanelSpec, candidates: Iterable[JudgeCandidate], *,
              role: str, request_id: str) -> dict[str, Any]:
    """Pre-flight guard: HOLD and STOP on quota exhaustion, no substitutes."""
    exhausted = check_quota(spec, candidates)
    if spec.status != 'ready':
        return {'status': 'HOLD', 'reason': list(spec.hold_reasons),
                'panel_version': spec.version, 'paid_fallback': False,
                'lower_standard_substitution': False, 'sessions': {}}
    if exhausted:
        raise QuotaExhausted(
            f'额度耗尽 {exhausted}：HOLD 停止；不启用付费回退，不降级到未认证模型')
    return {'status': 'READY', 'reason': [], 'panel_version': spec.version,
            'paid_fallback': False, 'lower_standard_substitution': False,
            'sessions': session_map(spec, role, request_id)}


def assign_roles(spec: PanelSpec,
                 roles: Iterable[str] = JUDGE_ROLES) -> dict[str, str]:
    """Roles are strategies: round-robin over certified judges, not new models."""
    if spec.status != 'ready' or not spec.active:
        return {}
    return {role: spec.active[i % len(spec.active)].model_id
            for i, role in enumerate(roles)}


__all__ = [
    'SCHEMA', 'CERTIFIED_TIERS', 'PanelError', 'FrozenPanelViolation',
    'QuotaExhausted', 'JudgeCandidate', 'JudgeSlot', 'PanelSpec',
    'panel_config', 'build_panel', 'check_quota', 'session_map',
    'run_guard', 'assign_roles', 'JUDGE_TIERS',
]
