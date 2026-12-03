"""Declared free-model registry for the Autonomous OpsEval judge pool.

Design discipline (also see ops_eval/config.yaml and the provider design spec):

* A model id here is a *declaration*, not proof of availability. Availability
  must be observed separately (see ``model_discovery.py``).
* ``family`` is recorded only when it is reliably known from the vendor/model
  naming. Every other model uses ``'unknown'``. An unknown family is never
  treated as independent evidence: ``independent_families`` skips it, so it
  cannot help satisfy ``min_independent_families``.
* The two Nemotron variants are one family (``nemotron``), never two
  independent families.
* Iceman's terms may allow training on prompts/completions
  (``context.model_router.MODEL_CAPABILITIES['iceman-contributor-free']``);
  it is marked ``training=True`` and is not eligible under the default
  no-training policy.
* ``version`` is the declared registry snapshot version. Since a live provider
  version cannot be verified offline, it stays ``'unverified'`` until observed;
  the audit record always carries both the model id and this version string.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from .errors import UnregisteredModel

UNKNOWN_FAMILY = 'unknown'
DECLARED_PRICING = 'free'
VERSION_UNAVERIFIABLE = 'unverified'


@dataclass(frozen=True)
class ModelSpec:
    """One declared free model and the policy-relevant facts we actually know."""

    model_id: str
    family: str = UNKNOWN_FAMILY
    version: str = VERSION_UNAVERIFIABLE
    pricing: str = DECLARED_PRICING
    training: bool = False
    capped: bool = False
    note: str = ''

    @property
    def family_known(self) -> bool:
        return self.family != UNKNOWN_FAMILY

    @property
    def free(self) -> bool:
        return self.pricing == DECLARED_PRICING

    def as_dict(self) -> dict[str, object]:
        return {'model_id': self.model_id, 'family': self.family,
                'family_known': self.family_known, 'version': self.version,
                'pricing': self.pricing, 'training': self.training,
                'capped': self.capped, 'note': self.note}


# Known families come only from reliable vendor/model naming. Everything else
# is deliberately 'unknown' rather than guessed.
MODELS: tuple[ModelSpec, ...] = (
    ModelSpec('beam-free', note='free; region-restricted observed in model_router'),
    ModelSpec('deepseek-v4.1-flash-free', family='deepseek',
              note='DeepSeek family identifiable from model id; availability unverified'),
    ModelSpec('mimo-v2.6-flash-free', family='mimo',
              note='MiMo family identifiable from model id; availability unverified'),
    ModelSpec('nemotron-3.5-lightning-free', family='nemotron',
              note='Nemotron variant; shares one family with nemotron-3.5-super-vl-free'),
    ModelSpec('nemotron-3.5-super-vl-free', family='nemotron',
              note='Nemotron variant; shares one family with nemotron-3.5-lightning-free'),
    ModelSpec('flint-40b-free', note='family not reliably known'),
    ModelSpec('hy4-flash-free', note='family not reliably known'),
    ModelSpec('iceman-free', training=True,
              note='terms may allow training on prompts/completions '
                   '(see MODEL_CAPABILITIES["iceman-contributor-free"])'),
    ModelSpec('tidepool-alpha-free', note='family not reliably known'),
    ModelSpec('seaglass-alpha-free', note='family not reliably known'),
)

REGISTRY: dict[str, ModelSpec] = {spec.model_id: spec for spec in MODELS}


def get_model(model_id: str) -> ModelSpec:
    """Return a registered spec or fail closed with ``UnregisteredModel``."""
    spec = REGISTRY.get(str(model_id))
    if spec is None or not spec.free:
        raise UnregisteredModel(f'{model_id} 不是已声明的免费模型；拒绝调用')
    return spec


def is_registered_free(model_id: str) -> bool:
    spec = REGISTRY.get(str(model_id))
    return bool(spec is not None and spec.free)


def free_models() -> tuple[ModelSpec, ...]:
    """All declared free specs. Declaration is not availability."""
    return tuple(spec for spec in MODELS if spec.free)


def known_family(model_id: str) -> str | None:
    """Known family string, or None when the family is unknown/unregistered."""
    spec = REGISTRY.get(str(model_id))
    if spec is None or not spec.family_known:
        return None
    return spec.family


def independent_families(model_ids: Iterable[str], *,
                         generator_family: str | None = None) -> frozenset[str]:
    """Distinct *known* families, excluding the generator's family.

    'unknown' and unregistered ids contribute zero families: they must not be
    assumed independent. Both Nemotron variants collapse to one 'nemotron'
    family because they map to the same family string.
    """
    families: set[str] = set()
    for model_id in model_ids:
        family = known_family(model_id)
        if family is None:
            continue
        if generator_family is not None and family == generator_family:
            continue
        families.add(family)
    return frozenset(families)


def count_independent_families(model_ids: Iterable[str], *,
                               generator_family: str | None = None) -> int:
    return len(independent_families(model_ids, generator_family=generator_family))


def validate_panel(model_ids: Iterable[str], *, generator_family: str | None = None,
                   min_independent_families: int = 3,
                   active_panel_size: int = 5) -> dict[str, object]:
    """Check a judge panel against the config's independence requirements."""
    ids = tuple(model_ids)
    families = independent_families(ids, generator_family=generator_family)
    unknown_ids = tuple(mid for mid in ids if known_family(mid) is None)
    reasons: list[str] = []
    if len(families) < min_independent_families:
        reasons.append(f'独立模型族 {len(families)} < 要求 {min_independent_families}')
    if len(ids) != len(set(ids)):
        reasons.append('裁判模型重复；独立会话必须由不同调用实现，不能用重复 id 冒充')
    if len(ids) > active_panel_size:
        reasons.append(f'裁判数 {len(ids)} 超过 {active_panel_size}')
    return {'valid': not reasons, 'model_ids': ids,
            'families': tuple(sorted(families)), 'independent_family_count': len(families),
            'unknown_family_ids': unknown_ids,
            'excluded_generator_family': generator_family, 'reasons': tuple(reasons)}
