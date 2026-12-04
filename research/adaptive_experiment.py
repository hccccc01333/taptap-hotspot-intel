"""V4.23 受控实验与晋升/拒绝（离线、可注入运行器）。

把 :mod:`research.adaptive_learning` 生成的提案推进到**可复算的对照实验**：

1. 冻结样本集（``sample_id`` / ``features`` / ``reference``）→ 固定 seed 切成
   ``tuning``（调参集）与 ``holdout``（留出集）；
2. 由调用方注入 ``Runner``（``run(arm, sample) -> score dict``），在调参集上跑
   control（当前策略）与 treatment（提案变更）；
3. 按预设指标、最小增益与 Wilson 下界做确定性显著性判断；不达标直接 reject，
   不消耗留出集；
4. 通过调参集后在**未见留出集**复跑：treatment 必须继续优于 control 且达到最小增益，
   且无风险命中、无约束缺失、无次指标回归，才返回 ``promote``；
5. 任何风险命中 / 约束缺失 / 数据缺失 / runner 异常 / 预算耗尽 → ``reject``。

边界（必须与结果一起读）
------------------------

- **只返回决定**：``promote`` / ``reject`` 都只是离线实验判定，本模块不修改任何
  prompt、知识库、路由或生产默认值，也没有自动应用/自动回滚入口；
- **Runner 由调用方注入**：测试与演示使用 fake runner；本模块不联网、不调用模型；
- **统计是确定性阈值**：逐样本 0/1 的 rate 指标用 Wilson 下界做保守比较，mean 指标
  用均值差；没有 bootstrap、没有多重比较校正，也不是完整推断统计；
- **没有数据不允许晋升**：任一样本缺分、指标非有限数值、runner 异常、预算不足、
  风险/约束指标缺失，都会直接 reject；
- 调参集与留出集的切分是**分层轮转**（默认按 ``reference.stage`` 分层），固定 seed
  下与输入顺序无关；分层是为了让每个阶段在两边都有样本，不代表总体分布。
"""
from __future__ import annotations

import copy
import json
import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from context.file_io import atomic_write_json, atomic_write_text

if TYPE_CHECKING:  # pragma: no cover - 仅用于类型标注
    from .adaptive_learning import Proposal

SCHEMA = 'research-adaptive-experiment-v0.1'
PLAN_SCHEMA = 'research-adaptive-experiment-plan-v0.1'
DECISIONS = ('promote', 'reject')
STAGES = ('tuning', 'holdout')
ARM_NAMES = ('control', 'treatment')
METRIC_KINDS = ('rate', 'mean')
DIRECTIONS = ('higher', 'lower')
GUARDRAILS = ('requires_human_approval', 'requires_frozen_comparison',
              'never_auto_apply')
DEFAULT_SEED = 20261204
DEFAULT_WILSON_Z = 1.96
TOLERANCE = 1e-9
#: 默认均值指标（其余按 rate 处理）。
_MEAN_METRICS = frozenset({
    'risk_hits', 'risk_count', 'cost', 'latency', 'latency_s', 'elapsed_s',
    'chars', 'tokens', 'prompt_tokens', 'completion_tokens'})
#: 只用于判断“是否回归”的次指标不做显著性要求。
_REGRESSION_TOLERANCE = 1e-9


class ExperimentError(ValueError):
    """实验计划、样本或结果不合法。"""


# ---------------------------------------------------------------------------
# 样本、指标与配置
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Sample:
    """一条冻结样本。

    - ``sample_id``：稳定标识（同一实验内唯一）；
    - ``features``：线索/输入特征（例如 ``{"title": ..., "brief": ...}``）；
    - ``reference``：参考标签（例如 ``{"stage": "long_term"}``）。切分默认按
      ``reference["stage"]`` 分层；没有 stage 时按 ``stratum`` 或 ``all``。
    """

    sample_id: str
    features: Mapping[str, Any]
    reference: Mapping[str, Any]

    def __post_init__(self) -> None:
        if not isinstance(self.sample_id, str) or not self.sample_id.strip():
            raise ExperimentError('sample_id 必须是非空字符串')
        for name in ('features', 'reference'):
            value = getattr(self, name)
            if not isinstance(value, Mapping) or not value:
                raise ExperimentError(f'{self.sample_id}.{name} 必须是非空对象')
            object.__setattr__(self, name, copy.deepcopy(dict(value)))

    @property
    def stratum(self) -> str:
        for key in ('stage', 'stratum'):
            value = self.reference.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        value = self.features.get('stratum')
        if isinstance(value, str) and value.strip():
            return value.strip()
        return 'all'

    def as_dict(self) -> dict[str, Any]:
        return {'sample_id': self.sample_id,
                'stratum': self.stratum,
                'features': copy.deepcopy(dict(self.features)),
                'reference': copy.deepcopy(dict(self.reference))}


@dataclass(frozen=True)
class MetricSpec:
    """一个指标的聚合方式与方向。

    :param kind: ``rate`` = 逐样本 0/1，用 Wilson 下界；``mean`` = 普通均值。
    :param direction: ``higher`` = 越大越好；``lower`` = 越小越好。
    """

    name: str
    kind: str = 'rate'
    direction: str = 'higher'

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ExperimentError('指标名不能为空')
        if self.kind not in METRIC_KINDS:
            raise ExperimentError(f'未知指标类型：{self.kind!r}')
        if self.direction not in DIRECTIONS:
            raise ExperimentError(f'未知指标方向：{self.direction!r}')

    def as_dict(self) -> dict[str, str]:
        return {'name': self.name, 'kind': self.kind,
                'direction': self.direction}


def metric_spec(name: str) -> MetricSpec:
    """按指标名给出默认聚合方式；未知指标按连续均值（越高越好）处理。"""
    text = str(name or '').strip()
    if not text:
        raise ExperimentError('指标名不能为空')
    if text in _MEAN_METRICS or text.endswith(('_count', '_ms')):
        return MetricSpec(text, 'mean', 'lower' if text == 'risk_hits' else 'higher')
    return MetricSpec(text, 'rate', 'higher')


@dataclass(frozen=True)
class ExperimentConfig:
    """实验设计参数；全部有确定默认值，可逐项覆盖。"""

    seed: int | str = DEFAULT_SEED
    tuning_ratio: float = 0.5
    min_tuning: int = 3
    min_holdout: int = 3
    min_gain_tuning: float = 0.10
    min_gain_holdout: float = 0.10
    max_calls: int | None = None
    risk_metric: str = 'risk_hits'
    risk_max: float = 0.0
    constraints_metric: str = 'constraints_rate'
    constraints_min: float = 1.0
    secondary_metrics: tuple[MetricSpec, ...] = ()
    current_policy: Mapping[str, Any] = field(
        default_factory=lambda: {'name': 'current_policy', 'source': 'baseline'})
    wilson_z: float = DEFAULT_WILSON_Z

    def __post_init__(self) -> None:
        if isinstance(self.seed, bool) or not isinstance(self.seed, (int, str)):
            raise ExperimentError('seed 必须是整数或非空字符串')
        if isinstance(self.seed, str) and not self.seed.strip():
            raise ExperimentError('seed 不能为空字符串')
        ratio = _finite(self.tuning_ratio, 'tuning_ratio')
        if not 0.0 < ratio < 1.0:
            raise ExperimentError('tuning_ratio 必须在 (0, 1) 内')
        for name in ('min_tuning', 'min_holdout'):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ExperimentError(f'{name} 必须是正整数')
        for name in ('min_gain_tuning', 'min_gain_holdout'):
            value = _finite(getattr(self, name), name)
            if value < 0:
                raise ExperimentError(f'{name} 不能为负')
        if self.max_calls is not None and (isinstance(self.max_calls, bool)
                or not isinstance(self.max_calls, int) or self.max_calls < 1):
            raise ExperimentError('max_calls 必须是正整数或 None')
        if not isinstance(self.risk_metric, str) or not self.risk_metric.strip():
            raise ExperimentError('risk_metric 不能为空')
        if not isinstance(self.constraints_metric, str) or not self.constraints_metric.strip():
            raise ExperimentError('constraints_metric 不能为空')
        if _finite(self.risk_max, 'risk_max') < 0:
            raise ExperimentError('risk_max 不能为负')
        if _finite(self.constraints_min, 'constraints_min') < 0:
            raise ExperimentError('constraints_min 不能为负')
        if _finite(self.wilson_z, 'wilson_z') <= 0:
            raise ExperimentError('wilson_z 必须为正')
        secondary = []
        for item in self.secondary_metrics:
            metric = item if isinstance(item, MetricSpec) else metric_spec(str(item))
            secondary.append(metric)
        names = [metric.name for metric in secondary]
        if len(names) != len(set(names)):
            raise ExperimentError('secondary_metrics 不能重名')
        object.__setattr__(self, 'secondary_metrics', tuple(secondary))
        if not isinstance(self.current_policy, Mapping) or not self.current_policy:
            raise ExperimentError('current_policy 必须是非空对象')
        object.__setattr__(self, 'current_policy',
                           copy.deepcopy(dict(self.current_policy)))


@dataclass(frozen=True)
class Arm:
    """实验臂：control = 当前策略，treatment = 提案变更。"""

    name: str
    policy: Mapping[str, Any]

    def __post_init__(self) -> None:
        if self.name not in ARM_NAMES:
            raise ExperimentError(f'未知实验臂：{self.name!r}')
        if not isinstance(self.policy, Mapping) or not self.policy:
            raise ExperimentError(f'{self.name}.policy 必须是非空对象')
        object.__setattr__(self, 'policy', copy.deepcopy(dict(self.policy)))

    @property
    def role(self) -> str:
        return self.name

    def as_dict(self) -> dict[str, Any]:
        return {'name': self.name, 'role': self.role,
                'policy': copy.deepcopy(dict(self.policy))}


# ---------------------------------------------------------------------------
# 切分与计划
# ---------------------------------------------------------------------------


def _finite(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ExperimentError(f'{name} 必须是数值')
    number = float(value)
    if not math.isfinite(number):
        raise ExperimentError(f'{name} 必须是有限数值')
    return number


def _validate_samples(samples: Sequence[Sample]) -> tuple[Sample, ...]:
    if isinstance(samples, (str, bytes)) or not isinstance(samples, Sequence):
        raise ExperimentError('samples 必须是 Sample 序列')
    rows = list(samples)
    if not rows:
        raise ExperimentError('samples 不能为空：没有样本不能做实验')
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, Sample):
            raise ExperimentError(f'样本必须是 Sample：{row!r}')
        if row.sample_id in seen:
            raise ExperimentError(f'sample_id 重复：{row.sample_id!r}')
        seen.add(row.sample_id)
    return tuple(rows)


def split_samples(samples: Sequence[Sample], *, seed: int | str = DEFAULT_SEED,
                  ratio: float = 0.5, min_tuning: int = 3,
                  min_holdout: int = 3) -> tuple[tuple[Sample, ...], tuple[Sample, ...]]:
    """按 seed 分层轮转切分调参集/留出集。

    - 先按 ``stratum``（默认 ``reference["stage"]``）分组，组内按 ``sample_id``
      排序后用固定 seed 洗牌；
    - 然后在各组之间轮转取样本，直到达到调参集目标数量；
    - 因此同样的样本集合与 seed 得到同样的划分，且**与输入顺序无关**。

    小样本下这是有意的分层设计：保证每个阶段在两边都有样本；它不是总体抽样。
    """
    rows = _validate_samples(samples)
    seed_ok = (not isinstance(seed, bool)
               and isinstance(seed, (int, str))
               and not (isinstance(seed, str) and not seed.strip()))
    if not seed_ok:
        raise ExperimentError('seed 必须是整数或非空字符串')
    ratio_value = _finite(ratio, 'ratio')
    if not 0.0 < ratio_value < 1.0:
        raise ExperimentError('ratio 必须在 (0, 1) 内')
    for name, value in (('min_tuning', min_tuning), ('min_holdout', min_holdout)):
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ExperimentError(f'{name} 必须是正整数')
    total = len(rows)
    if total < min_tuning + min_holdout:
        raise ExperimentError(
            f'样本不足：需要至少 {min_tuning + min_holdout} 条，实际 {total} 条')

    target = math.floor(total * ratio_value + 0.5)
    target = max(min_tuning, min(total - min_holdout, target))

    groups: dict[str, list[Sample]] = {}
    for row in sorted(rows, key=lambda item: item.sample_id):
        groups.setdefault(row.stratum, []).append(row)
    rng = random.Random(seed)
    for key in sorted(groups):
        rng.shuffle(groups[key])

    picked: list[Sample] = []
    active = [key for key in sorted(groups) if groups[key]]
    while len(picked) < target and active:
        next_active: list[str] = []
        for key in active:
            if len(picked) >= target:
                break
            if groups[key]:
                picked.append(groups[key].pop(0))
            if groups[key]:
                next_active.append(key)
        active = next_active

    tuning_ids = {row.sample_id for row in picked}
    ordered = sorted(rows, key=lambda item: item.sample_id)
    tuning = tuple(row for row in ordered if row.sample_id in tuning_ids)
    holdout = tuple(row for row in ordered if row.sample_id not in tuning_ids)
    return tuning, holdout


def _proposal_field(proposal: Any, name: str) -> Any:
    if isinstance(proposal, Mapping):
        return proposal.get(name)
    return getattr(proposal, name, None)


@dataclass(frozen=True)
class _ProposalView:
    proposal_id: str
    kind: str
    target: str
    change: dict[str, Any]
    expected_metric: str


def _proposal_view(proposal: Any) -> _ProposalView:
    proposal_id = _proposal_field(proposal, 'proposal_id')
    if not isinstance(proposal_id, str) or not proposal_id.startswith('TAP-ADAPT-'):
        raise ExperimentError('proposal_id 需以 TAP-ADAPT- 开头')
    kind = _proposal_field(proposal, 'kind')
    if not isinstance(kind, str) or not kind.strip():
        raise ExperimentError('提案缺少 kind')
    target = _proposal_field(proposal, 'target')
    if not isinstance(target, str) or not target.strip():
        raise ExperimentError('提案缺少 target')
    change = _proposal_field(proposal, 'change')
    if not isinstance(change, Mapping) or not change:
        raise ExperimentError('提案 change 必须是非空对象')
    expected = _proposal_field(proposal, 'expected_metric')
    if not isinstance(expected, str) or not expected.strip():
        raise ExperimentError('提案缺少 expected_metric')
    return _ProposalView(proposal_id=proposal_id, kind=kind.strip(),
                         target=target.strip(),
                         change=copy.deepcopy(dict(change)),
                         expected_metric=expected.strip())


@dataclass(frozen=True)
class ExperimentPlan:
    """一次冻结实验的完整设计（可落盘审计）。"""

    proposal_id: str
    kind: str
    target: str
    change: Mapping[str, Any]
    expected_metric: str
    seed: int | str
    tuning_ratio: float
    samples: tuple[Sample, ...]
    tuning_ids: tuple[str, ...]
    holdout_ids: tuple[str, ...]
    arms: tuple[Arm, ...]
    primary: MetricSpec
    secondary: tuple[MetricSpec, ...]
    risk_metric: str
    risk_max: float
    constraints_metric: str
    constraints_min: float
    min_gain_tuning: float
    min_gain_holdout: float
    max_calls: int
    wilson_z: float
    stop_conditions: Mapping[str, Any]
    guardrails: tuple[str, ...] = GUARDRAILS
    schema: str = PLAN_SCHEMA

    def __post_init__(self) -> None:
        if len(self.arms) != 2 or tuple(arm.name for arm in self.arms) != ARM_NAMES:
            raise ExperimentError('实验臂必须是 control/treatment 两条')
        tuning, holdout = set(self.tuning_ids), set(self.holdout_ids)
        if tuning & holdout:
            raise ExperimentError('调参集与留出集不能重叠')
        if len(tuning) + len(holdout) != len(self.samples):
            raise ExperimentError('调参集与留出集必须覆盖全部样本')
        if isinstance(self.max_calls, bool) or not isinstance(self.max_calls, int) \
                or self.max_calls < 1:
            raise ExperimentError('max_calls 必须是正整数')
        if not isinstance(self.stop_conditions, Mapping) or not self.stop_conditions:
            raise ExperimentError('stop_conditions 不能为空')

    @property
    def control(self) -> Arm:
        return self.arms[0]

    @property
    def treatment(self) -> Arm:
        return self.arms[1]

    @property
    def sample_by_id(self) -> dict[str, Sample]:
        return {row.sample_id: row for row in self.samples}

    @property
    def tuning_samples(self) -> tuple[Sample, ...]:
        by_id = self.sample_by_id
        return tuple(by_id[sid] for sid in self.tuning_ids)

    @property
    def holdout_samples(self) -> tuple[Sample, ...]:
        by_id = self.sample_by_id
        return tuple(by_id[sid] for sid in self.holdout_ids)

    def as_dict(self) -> dict[str, Any]:
        return {
            'schema': self.schema,
            'proposal_id': self.proposal_id,
            'kind': self.kind,
            'target': self.target,
            'change': copy.deepcopy(dict(self.change)),
            'expected_metric': self.expected_metric,
            'seed': self.seed,
            'tuning_ratio': self.tuning_ratio,
            'split': {'tuning': list(self.tuning_ids),
                      'holdout': list(self.holdout_ids)},
            'samples': [row.as_dict() for row in self.samples],
            'arms': [arm.as_dict() for arm in self.arms],
            'metrics': {
                'primary': self.primary.as_dict(),
                'secondary': [metric.as_dict() for metric in self.secondary],
            },
            'gates': {
                'risk': {'metric': self.risk_metric, 'max': self.risk_max},
                'constraints': {'metric': self.constraints_metric,
                                'min': self.constraints_min},
            },
            'budget': {'max_calls': self.max_calls,
                       'planned_calls': 2 * len(self.samples)},
            'stop_conditions': copy.deepcopy(dict(self.stop_conditions)),
            'guardrails': list(self.guardrails),
        }


def build_plan(proposal: Proposal | Mapping[str, Any],
               samples: Sequence[Sample], *,
               config: ExperimentConfig | None = None) -> ExperimentPlan:
    """由提案 + 冻结样本集构造实验计划（纯函数，不执行 runner）。"""
    cfg = config if config is not None else ExperimentConfig()
    if not isinstance(cfg, ExperimentConfig):
        raise ExperimentError('config 必须是 ExperimentConfig')
    view = _proposal_view(proposal)
    rows = _validate_samples(samples)
    tuning, holdout = split_samples(rows, seed=cfg.seed, ratio=cfg.tuning_ratio,
                                    min_tuning=cfg.min_tuning,
                                    min_holdout=cfg.min_holdout)
    primary = metric_spec(view.expected_metric)
    secondary = tuple(cfg.secondary_metrics)
    names = [primary.name] + [metric.name for metric in secondary]
    if len(names) != len(set(names)):
        raise ExperimentError('primary/secondary 指标不能重名')

    total = len(rows)
    max_calls = cfg.max_calls if cfg.max_calls is not None else 2 * total
    if max_calls < 1:
        raise ExperimentError('max_calls 必须为正整数')
    control = Arm('control', cfg.current_policy)
    treatment = Arm('treatment', {
        'proposal_id': view.proposal_id,
        'kind': view.kind,
        'target': view.target,
        'change': view.change,
    })
    stop_conditions = {
        'tuning': (f'调参集 primary 增益 < {cfg.min_gain_tuning} 或显著性不足 → '
                   'reject，不进入留出集'),
        'holdout': (f'留出集 primary 增益 < {cfg.min_gain_holdout}、风险命中、约束缺失'
                    '或次指标回归 → reject'),
        'budget': f'runner 调用超过 {max_calls} 次 → 立即停止并 reject',
        'data': '任一样本缺分、指标非有限数值、runner 异常 → reject',
        'promotion': '只有调参集与留出集都通过才 promote；promote 不自动应用配置',
    }
    return ExperimentPlan(
        proposal_id=view.proposal_id, kind=view.kind, target=view.target,
        change=view.change, expected_metric=view.expected_metric,
        seed=cfg.seed, tuning_ratio=cfg.tuning_ratio,
        samples=tuple(rows), tuning_ids=tuple(row.sample_id for row in tuning),
        holdout_ids=tuple(row.sample_id for row in holdout),
        arms=(control, treatment), primary=primary, secondary=secondary,
        risk_metric=cfg.risk_metric, risk_max=cfg.risk_max,
        constraints_metric=cfg.constraints_metric,
        constraints_min=cfg.constraints_min,
        min_gain_tuning=cfg.min_gain_tuning,
        min_gain_holdout=cfg.min_gain_holdout, max_calls=max_calls,
        wilson_z=cfg.wilson_z, stop_conditions=stop_conditions)


# ---------------------------------------------------------------------------
# Runner 与执行
# ---------------------------------------------------------------------------


class Runner(Protocol):
    """运行器协议：调用方注入，返回该样本在该臂上的指标字典。"""

    def run(self, arm: Arm, sample: Sample) -> Mapping[str, float | int | bool]:
        ...


@dataclass(frozen=True)
class _Observation:
    sample_id: str
    arm: str
    status: str
    score: Mapping[str, Any] = field(default_factory=dict)
    error: str = ''

    def __post_init__(self) -> None:
        object.__setattr__(self, 'score', copy.deepcopy(dict(self.score)))

    def as_dict(self) -> dict[str, Any]:
        return {'status': self.status,
                'score': copy.deepcopy(dict(self.score)),
                'error': self.error}


class _Budget:
    def __init__(self, max_calls: int) -> None:
        self.max_calls = int(max_calls)
        self.calls = 0
        self.exhausted = False

    def take(self) -> bool:
        if self.calls >= self.max_calls:
            self.exhausted = True
            return False
        self.calls += 1
        return True


def _call_runner(runner: Runner, arm: Arm, sample: Sample,
                 budget: _Budget) -> _Observation:
    if not budget.take():
        return _Observation(sample.sample_id, arm.name, 'budget_exhausted',
                            error=f'预算耗尽：最多 {budget.max_calls} 次调用')
    try:
        raw = runner.run(arm, sample)
    except Exception as exc:  # noqa: BLE001 - runner 故障必须变成可审计的拒绝
        return _Observation(sample.sample_id, arm.name, 'runner_error',
                            error=f'{type(exc).__name__}: {exc}')
    if not isinstance(raw, Mapping):
        return _Observation(sample.sample_id, arm.name, 'bad_score',
                            error='runner 必须返回 score 对象')
    score: dict[str, Any] = {}
    for key, value in raw.items():
        name = str(key)
        if not name:
            continue
        if isinstance(value, bool):
            score[name] = 1.0 if value else 0.0
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            number = float(value)
            score[name] = number if math.isfinite(number) else repr(value)
        elif isinstance(value, (str, type(None))):
            score[name] = value
        else:
            score[name] = repr(value)
    return _Observation(sample.sample_id, arm.name, 'ok', score=score)


def _run_split(plan: ExperimentPlan, split: str, ids: Sequence[str],
               runner: Runner, budget: _Budget) -> tuple[_Observation, ...]:
    observations: list[_Observation] = []
    stopped = False
    by_id = plan.sample_by_id
    for sample_id in ids:
        sample = by_id[sample_id]
        for arm in plan.arms:
            if stopped:
                observations.append(_Observation(
                    sample_id, arm.name, 'budget_exhausted',
                    error='预算耗尽，未执行'))
                continue
            observation = _call_runner(runner, arm, sample, budget)
            observations.append(observation)
            if observation.status == 'budget_exhausted':
                stopped = True
    return tuple(observations)


def _score_value(observation: _Observation | None,
                 metric: str) -> tuple[float | None, str]:
    if observation is None:
        return None, '缺少观测'
    if observation.status != 'ok':
        return None, f'观测状态 {observation.status}：{observation.error}'
    if metric not in observation.score:
        return None, f'缺少指标 {metric}'
    value = observation.score[metric]
    if isinstance(value, bool):
        return (1.0 if value else 0.0), ''
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if math.isfinite(number):
            return number, ''
    return None, f'指标 {metric} 不是有限数值：{value!r}'


def _is_rate_value(value: float) -> bool:
    return abs(value) <= TOLERANCE or abs(value - 1.0) <= TOLERANCE


def _collect_metric(plan: ExperimentPlan, ids: Sequence[str],
                    observations: Mapping[tuple[str, str], _Observation],
                    metric: MetricSpec, *,
                    arms: Sequence[str] = ARM_NAMES
                    ) -> tuple[dict[str, list[float]], list[dict[str, str]]]:
    values: dict[str, list[float]] = {arm: [] for arm in arms}
    errors: list[dict[str, str]] = []
    for arm in arms:
        for sample_id in ids:
            observation = observations.get((sample_id, arm))
            value, reason = _score_value(observation, metric.name)
            if value is None:
                errors.append({'sample_id': sample_id, 'arm': arm,
                               'reason': reason})
                continue
            if metric.kind == 'rate' and not _is_rate_value(value):
                errors.append({'sample_id': sample_id, 'arm': arm,
                               'reason': f'rate 指标 {metric.name} 必须是 0/1：{value!r}'})
                continue
            values[arm].append(value)
    return values, errors


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def wilson_bounds(successes: float, n: int, z: float = DEFAULT_WILSON_Z
                  ) -> tuple[float, float]:
    """Wilson 得分区间（确定性；成功率口径）。"""
    if isinstance(n, bool) or not isinstance(n, int) or n <= 0:
        raise ExperimentError('n 必须是正整数')
    if isinstance(successes, bool) or not isinstance(successes, (int, float)):
        raise ExperimentError('successes 必须是数值')
    if not math.isfinite(float(successes)):
        raise ExperimentError('successes 必须是有限数值')
    if not math.isfinite(float(z)) or z <= 0:
        raise ExperimentError('z 必须为正')
    count = min(max(float(successes), 0.0), float(n))
    p = count / n
    denominator = 1.0 + z * z / n
    centre = (p + z * z / (2.0 * n)) / denominator
    margin = (z * math.sqrt(p * (1.0 - p) / n + z * z / (4.0 * n * n))
              / denominator)
    return max(0.0, centre - margin), min(1.0, centre + margin)


def wilson_lower(successes: float, n: int, z: float = DEFAULT_WILSON_Z) -> float:
    """Wilson 下界（rate 指标的保守比较用）。"""
    return wilson_bounds(successes, n, z)[0]


def _summary(values: Sequence[float], metric: MetricSpec,
             z: float) -> dict[str, Any]:
    n = len(values)
    payload: dict[str, Any] = {'n': n,
                               'mean': round(_mean(values), 6) if n else None}
    if metric.kind == 'rate' and n:
        lower, upper = wilson_bounds(sum(values), n, z)
        payload['wilson_lower'] = round(lower, 6)
        payload['wilson_upper'] = round(upper, 6)
    else:
        payload['wilson_lower'] = None
        payload['wilson_upper'] = None
    return payload


def _compare(metric: MetricSpec, control: Sequence[float],
             treatment: Sequence[float], min_gain: float, stage: str,
             z: float) -> dict[str, Any]:
    control_summary = _summary(control, metric, z)
    treatment_summary = _summary(treatment, metric, z)
    if not control or not treatment:
        return {
            'stage': stage, 'metric': metric.name, 'kind': metric.kind,
            'direction': metric.direction,
            'control': control_summary, 'treatment': treatment_summary,
            'delta': None, 'gain': None, 'min_gain': min_gain,
            'significant': False, 'passed': False,
            'error': 'missing_values',
        }
    delta = float(treatment_summary['mean']) - float(control_summary['mean'])
    gain = delta if metric.direction == 'higher' else -delta
    significant = gain >= min_gain - TOLERANCE
    if metric.direction == 'higher':
        significant = significant and delta > TOLERANCE
    else:
        significant = significant and delta < -TOLERANCE
    if metric.kind == 'rate':
        if metric.direction == 'higher':
            significant = (significant
                           and float(treatment_summary['wilson_lower'])
                           > float(control_summary['wilson_lower']) + TOLERANCE)
        else:
            significant = (significant
                           and float(treatment_summary['wilson_upper'])
                           < float(control_summary['wilson_upper']) - TOLERANCE)
    return {
        'stage': stage,
        'metric': metric.name,
        'kind': metric.kind,
        'direction': metric.direction,
        'control': control_summary,
        'treatment': treatment_summary,
        'delta': round(delta, 6),
        'gain': round(gain, 6),
        'min_gain': min_gain,
        'significant': bool(significant),
        'passed': bool(significant),
    }


def _gate(name: str, passed: bool, detail: Mapping[str, Any] | None = None
          ) -> dict[str, Any]:
    return {'gate': name, 'passed': bool(passed),
            'detail': copy.deepcopy(dict(detail or {}))}


def _evaluate_stage(plan: ExperimentPlan, split: str, ids: Sequence[str],
                    observations: Sequence[_Observation], *,
                    budget_exhausted: bool, min_gain: float,
                    check_secondary: bool
                    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    by_key = {(row.sample_id, row.arm): row for row in observations}
    gates: list[dict[str, Any]] = []
    gates.append(_gate(f'{split}.budget', not budget_exhausted, {
        'calls': len([row for row in observations
                      if row.status != 'budget_exhausted']),
        'max_calls': plan.max_calls}))

    primary_values, primary_errors = _collect_metric(
        plan, ids, by_key, plan.primary)
    secondary_values: dict[str, dict[str, list[float]]] = {}
    secondary_errors: list[dict[str, str]] = []
    for metric in plan.secondary:
        values, errors = _collect_metric(plan, ids, by_key, metric)
        secondary_values[metric.name] = values
        secondary_errors.extend(errors)
    data_errors = primary_errors + secondary_errors
    gates.append(_gate(f'{split}.data_complete', not data_errors, {
        'error_count': len(data_errors),
        'errors': data_errors[:12]}))

    risk_metric = MetricSpec(plan.risk_metric, 'mean')
    risk_values, risk_errors = _collect_metric(
        plan, ids, by_key, risk_metric, arms=ARM_NAMES)
    treatment_risk = risk_values['treatment']
    risk_hits = [value for value in treatment_risk
                 if value > plan.risk_max + TOLERANCE]
    risk_regression = bool(
        treatment_risk and risk_values['control']
        and _mean(treatment_risk) - _mean(risk_values['control']) > TOLERANCE)
    risk_ok = not risk_errors and not risk_hits and not risk_regression
    risk_summary = {
        'metric': plan.risk_metric,
        'max': plan.risk_max,
        'control': (_summary(risk_values['control'], risk_metric, plan.wilson_z)
                    if risk_values['control'] else None),
        'treatment': (_summary(treatment_risk, risk_metric, plan.wilson_z)
                      if treatment_risk else None),
        'hits': len(risk_hits),
        'regression': risk_regression,
        'errors': risk_errors,
    }
    gates.append(_gate(f'{split}.risk', risk_ok, {
        'max': plan.risk_max, 'hits': risk_hits[:12],
        'regression': risk_regression, 'errors': risk_errors[:12]}))

    constraints_metric = MetricSpec(plan.constraints_metric, 'mean')
    constraints_values, constraints_errors = _collect_metric(
        plan, ids, by_key, constraints_metric, arms=ARM_NAMES)
    treatment_constraints = constraints_values['treatment']
    control_constraints = constraints_values['control']
    below_min = [value for value in treatment_constraints
                 if value < plan.constraints_min - TOLERANCE]
    regression = bool(treatment_constraints and control_constraints
                      and _mean(control_constraints)
                      - _mean(treatment_constraints) > TOLERANCE)
    constraints_ok = (not constraints_errors and treatment_constraints
                      and control_constraints and not below_min and not regression)
    constraints_summary = {
        'metric': plan.constraints_metric,
        'min': plan.constraints_min,
        'control': (_summary(control_constraints, constraints_metric,
                             plan.wilson_z)
                    if control_constraints else None),
        'treatment': (_summary(treatment_constraints, constraints_metric,
                               plan.wilson_z)
                      if treatment_constraints else None),
        'below_min': len(below_min),
        'regression': regression,
        'errors': constraints_errors,
    }
    gates.append(_gate(f'{split}.constraints', bool(constraints_ok), {
        'min': plan.constraints_min, 'below_min': below_min[:12],
        'regression': regression, 'errors': constraints_errors[:12]}))

    primary_compare: dict[str, Any] | None = None
    if not primary_errors and primary_values['control'] and primary_values['treatment']:
        primary_compare = _compare(plan.primary, primary_values['control'],
                                   primary_values['treatment'], min_gain,
                                   split, plan.wilson_z)
    gates.append(_gate(f'{split}.primary_gain',
                       bool(primary_compare and primary_compare['passed']),
                       primary_compare or {'errors': primary_errors[:6]}))

    secondary_compare: dict[str, Any] = {}
    regressions: list[dict[str, Any]] = []
    for metric in plan.secondary:
        values = secondary_values[metric.name]
        compare = _compare(metric, values['control'], values['treatment'],
                           0.0, split, plan.wilson_z)
        compare['min_gain'] = None
        compare['passed'] = (compare['gain'] is not None
                             and compare['gain'] >= -_REGRESSION_TOLERANCE)
        secondary_compare[metric.name] = compare
        if (check_secondary and not compare['passed']
                and compare['gain'] is not None):
            regressions.append({'metric': metric.name,
                                'gain': compare['gain'],
                                'direction': metric.direction})
    if check_secondary:
        secondary_ok = (not secondary_errors and not regressions)
        gates.append(_gate(f'{split}.secondary_no_regression', secondary_ok, {
            'regressions': regressions,
            'errors': secondary_errors[:12]}))

    summary = {
        'split': split,
        'n': {'control': len(primary_values['control']),
              'treatment': len(primary_values['treatment'])},
        'primary': primary_compare,
        'secondary': secondary_compare,
        'risk': risk_summary,
        'constraints': constraints_summary,
    }
    return summary, gates


_REASON_BY_GATE = {
    'budget': ('budget_exhausted', 'runner 调用预算耗尽，实验未完成'),
    'data_complete': ('incomplete_data', '样本数据不完整，不允许在缺数据时晋升'),
    'risk': ('risk_gate',
             '风险门禁未通过：treatment 出现风险命中、风险指标缺失或风险高于 control'),
    'constraints': ('constraints_gate',
                    '约束门禁未通过：treatment 约束缺失或低于最低要求'),
    'primary_gain': ('no_gain', 'primary 指标未达到最小增益或显著性要求'),
    'secondary_no_regression': ('performance_regression',
                                 '次指标出现回归'),
}


def _reasons(failed_gates: Sequence[Mapping[str, Any]]) -> tuple[dict[str, Any], ...]:
    reasons: list[dict[str, Any]] = []
    seen: set[str] = set()
    for gate in failed_gates:
        name = str(gate.get('gate') or '')
        stage = name.split('.', 1)[0]
        suffix = name.split('.', 1)[1] if '.' in name else name
        code, message = _REASON_BY_GATE.get(
            suffix, ('gate_failed', f'{name} 未通过'))
        if suffix == 'primary_gain':
            code = f'{stage}_no_gain'
            message = f'{stage} 的 primary 指标未达到最小增益或显著性要求'
        if code in seen:
            continue
        seen.add(code)
        reasons.append({'code': code,
                        'stage': stage,
                        'gate': name,
                        'message': message,
                        'detail': copy.deepcopy(dict(gate.get('detail') or {}))})
    return tuple(reasons)


def _promote_reason(metrics: Mapping[str, Any], primary: MetricSpec) -> dict[str, Any]:
    holdout = metrics.get('holdout') or {}
    compare = holdout.get('primary') or {}
    gain = compare.get('gain')
    return {
        'code': 'holdout_passed',
        'stage': 'holdout',
        'gate': 'holdout.primary_gain',
        'message': (f'留出集 {primary.name} 增益 {gain} ≥ '
                    f'{compare.get("min_gain")}，风险/约束/次指标门禁通过'),
        'detail': copy.deepcopy(compare),
    }


def _rollback_plan(plan: ExperimentPlan, decision: str) -> dict[str, Any]:
    promote = decision == 'promote'
    steps = (
        ['control_policy 保持为唯一生效配置（当前基线）。',
         '人工审批通过前，不应用 treatment。',
         '若应用后 primary 指标低于基线，或出现风险/约束回归，恢复到 control_policy。',
         '用同一冻结留出集复跑 control，确认指标恢复到实验前基线。']
        if promote else
        ['本次决定为 reject：treatment 从未应用，无需执行回滚。',
         'control_policy 保持为唯一生效策略。',
         '保留本实验记录与样本级明细，供下一轮提案复验。']
    )
    return {
        'action': 'restore_control',
        'target': 'control',
        'required': promote,
        'applied': False,
        'control_policy': copy.deepcopy(dict(plan.control.policy)),
        'discarded_policy': copy.deepcopy(dict(plan.treatment.policy)),
        'steps': steps,
        'verification': {
            'sample_set': 'frozen holdout',
            'metric': plan.primary.name,
            'expectation': 'control 恢复到实验前基线',
            'holdout_ids': list(plan.holdout_ids),
        },
        'note': ('回滚计划只是文本说明；本模块没有应用、发布或回滚配置的入口，'
                 'promote 也不等于生产晋升。'),
    }


def _compliance() -> dict[str, Any]:
    return {
        'auto_apply': False,
        'requires_human_approval': True,
        'production_config_modified': False,
        'promotion_effective_in_production': False,
        'scope': 'offline_decision_only',
        'note': ('promote/reject 只是离线实验判定；本模块不修改任何 prompt、'
                 '知识库、路由或生产默认值。'),
    }


def _evidence(plan: ExperimentPlan,
              tuning_observations: Sequence[_Observation],
              holdout_observations: Sequence[_Observation],
              budget: _Budget, runner_label: str) -> dict[str, Any]:
    observations = tuple(tuning_observations) + tuple(holdout_observations)
    by_key = {(row.sample_id, row.arm): row for row in observations}
    split_by_id = {sample_id: 'tuning' for sample_id in plan.tuning_ids}
    split_by_id.update({sample_id: 'holdout' for sample_id in plan.holdout_ids})
    rows: list[dict[str, Any]] = []
    for sample in plan.samples:
        row: dict[str, Any] = {
            'sample_id': sample.sample_id,
            'stratum': sample.stratum,
            'split': split_by_id.get(sample.sample_id, ''),
            'reference': copy.deepcopy(dict(sample.reference)),
            'control': None,
            'treatment': None,
        }
        for arm in plan.arms:
            observation = by_key.get((sample.sample_id, arm.name))
            row[arm.name] = (observation.as_dict() if observation is not None
                             else {'status': 'not_run', 'score': {},
                                   'error': '该阶段未执行'})
        rows.append(row)
    errors = [{'sample_id': row.sample_id, 'arm': row.arm,
               'status': row.status, 'error': row.error}
              for row in observations if row.status != 'ok']
    calls_by_split = {
        'tuning': len([row for row in tuning_observations
                       if row.status != 'budget_exhausted']),
        'holdout': len([row for row in holdout_observations
                        if row.status != 'budget_exhausted']),
    }
    return {
        'runner_label': runner_label,
        'calls': budget.calls,
        'call_budget': plan.max_calls,
        'budget_exhausted': budget.exhausted,
        'calls_by_split': calls_by_split,
        'samples': rows,
        'errors': errors,
        'note': ('样本级明细含每个样本在 control/treatment 两臂上的原始分数与状态；'
                 'not_run 表示该阶段未执行，budget_exhausted 表示没有发起调用。'),
    }


@dataclass(frozen=True)
class ExperimentResult:
    """一次实验的完整决定与证据（``as_dict()`` 可落盘）。"""

    plan: ExperimentPlan
    decision: str
    stage_reached: str
    reasons: tuple[Mapping[str, Any], ...]
    metrics: Mapping[str, Any]
    gates: tuple[Mapping[str, Any], ...]
    evidence: Mapping[str, Any]
    rollback_plan: Mapping[str, Any]
    compliance: Mapping[str, Any]
    runner_label: str
    schema: str = SCHEMA

    def __post_init__(self) -> None:
        if self.decision not in DECISIONS:
            raise ExperimentError(f'未知决定：{self.decision!r}')
        if self.stage_reached not in STAGES:
            raise ExperimentError(f'未知阶段：{self.stage_reached!r}')
        if not self.reasons:
            raise ExperimentError('每个决定都必须带原因')

    @property
    def decision_reason(self) -> str:
        return '；'.join(str(item.get('message') or item.get('code'))
                        for item in self.reasons)

    def as_dict(self) -> dict[str, Any]:
        return {
            'schema': self.schema,
            'proposal_id': self.plan.proposal_id,
            'runner_label': self.runner_label,
            'decision': self.decision,
            'stage_reached': self.stage_reached,
            'decision_reason': self.decision_reason,
            'reasons': [copy.deepcopy(dict(item)) for item in self.reasons],
            'plan': self.plan.as_dict(),
            'metrics': copy.deepcopy(dict(self.metrics)),
            'gates': [copy.deepcopy(dict(item)) for item in self.gates],
            'evidence': copy.deepcopy(dict(self.evidence)),
            'rollback_plan': copy.deepcopy(dict(self.rollback_plan)),
            'compliance': copy.deepcopy(dict(self.compliance)),
        }


def run_experiment(plan: ExperimentPlan, runner: Runner, *,
                   runner_label: str = 'injected-runner') -> ExperimentResult:
    """执行计划：调参集筛选 → 留出集验证 → promote/reject。"""
    if not isinstance(plan, ExperimentPlan):
        raise ExperimentError('plan 必须是 ExperimentPlan')
    if not hasattr(runner, 'run') or not callable(runner.run):
        raise ExperimentError('runner 必须实现 run(arm, sample)')

    budget = _Budget(plan.max_calls)
    tuning_observations = _run_split(plan, 'tuning', plan.tuning_ids,
                                     runner, budget)
    tuning_summary, tuning_gates = _evaluate_stage(
        plan, 'tuning', plan.tuning_ids, tuning_observations,
        budget_exhausted=budget.exhausted,
        min_gain=plan.min_gain_tuning, check_secondary=False)
    gates = list(tuning_gates)
    tuning_failed = [gate for gate in gates if not gate['passed']]

    if tuning_failed:
        decision, stage_reached = 'reject', 'tuning'
        holdout_observations: tuple[_Observation, ...] = ()
        holdout_summary = None
        reasons = _reasons(tuning_failed)
    else:
        holdout_observations = _run_split(plan, 'holdout', plan.holdout_ids,
                                          runner, budget)
        holdout_summary, holdout_gates = _evaluate_stage(
            plan, 'holdout', plan.holdout_ids, holdout_observations,
            budget_exhausted=budget.exhausted,
            min_gain=plan.min_gain_holdout, check_secondary=True)
        gates.extend(holdout_gates)
        holdout_failed = [gate for gate in holdout_gates if not gate['passed']]
        if holdout_failed:
            decision, stage_reached = 'reject', 'holdout'
            reasons = _reasons(holdout_failed)
        else:
            decision, stage_reached = 'promote', 'holdout'
            reasons = (_promote_reason({'holdout': holdout_summary},
                                       plan.primary),)

    metrics = {'tuning': tuning_summary, 'holdout': holdout_summary}
    evidence = _evidence(plan, tuning_observations, holdout_observations,
                         budget, runner_label)
    return ExperimentResult(
        plan=plan, decision=decision, stage_reached=stage_reached,
        reasons=reasons, metrics=metrics, gates=tuple(gates),
        evidence=evidence, rollback_plan=_rollback_plan(plan, decision),
        compliance=_compliance(), runner_label=runner_label)


# ---------------------------------------------------------------------------
# 报告与落盘
# ---------------------------------------------------------------------------


def _short_json(value: Any, limit: int = 240) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[:limit] + '…'


def _format_metric(summary: Mapping[str, Any] | None) -> str:
    if not summary:
        return '—'
    mean = summary.get('mean')
    text = '—' if mean is None else f'{mean:.3f}'
    lower = summary.get('wilson_lower')
    if lower is not None:
        text += f'（WL {lower:.3f}）'
    return text


def _observation_value(observation: Any, metric: str) -> str:
    if not isinstance(observation, Mapping):
        return '—'
    if observation.get('status') != 'ok':
        return str(observation.get('status') or '—')
    score = observation.get('score') or {}
    value = score.get(metric)
    if value is None:
        return '—'
    if isinstance(value, bool):
        return '1' if value else '0'
    if isinstance(value, (int, float)):
        return f'{float(value):.3f}'
    return str(value)


def _signed(value: Any) -> str:
    return '—' if value is None else f'{float(value):+.3f}'


def _render_plan(result: ExperimentResult, lines: list[str]) -> None:
    plan = result.plan
    lines += [
        '## 1. 实验计划', '',
        f'- 提案：`{plan.proposal_id}`（{plan.kind}，目标 `{plan.target}`）',
        f'- 变更（treatment）：`{_short_json(plan.change, 400)}`',
        (f'- 切分：seed `{plan.seed}`，比例 {plan.tuning_ratio}，'
        f'调参集 {len(plan.tuning_ids)} 条 / 留出集 {len(plan.holdout_ids)} 条；'
        '按 `reference.stage` 分层轮转'),
        (f'- primary：`{plan.primary.name}`（{plan.primary.kind} / '
        f'{plan.primary.direction}），最小增益 调参 {plan.min_gain_tuning} / '
        f'留出 {plan.min_gain_holdout}'),
    ]
    if plan.secondary:
        lines.append('- 次指标（留出集不得回归）：' + '、'.join(
            f'`{metric.name}`' for metric in plan.secondary))
    else:
        lines.append('- 次指标：无')
    lines += [
        f'- 风险门禁：`{plan.risk_metric}` ≤ {plan.risk_max}（treatment）',
        (f'- 约束门禁：`{plan.constraints_metric}` ≥ {plan.constraints_min}'
        '（treatment）且不得低于 control'),
        (f'- 预算：最多 {plan.max_calls} 次 runner 调用（计划 '
        f'{2 * len(plan.samples)} 次）'),
        '',
        '### 1.1 停止条件', '',
        '| 条件 | 规则 |', '| --- | --- |',
    ]
    for key, value in plan.stop_conditions.items():
        lines.append(f'| `{key}` | {value} |')
    lines.append('')


def _render_stage(metrics: Mapping[str, Any], split: str,
                  lines: list[str]) -> None:
    summary = metrics.get(split)
    label = '调参集' if split == 'tuning' else '留出集'
    lines += [f'## 3. {label}指标' if split == 'holdout' else '## 2. 调参集指标', '']
    if summary is None:
        lines += ['_留出集未执行：调参集未通过筛选，没有消耗留出集预算。_', '']
        return
    n = summary.get('n') or {}
    lines += [(f"- 样本：control {n.get('control', 0)} / treatment "
              f"{n.get('treatment', 0)}"), '']
    primary = summary.get('primary')
    lines += ['| 指标 | control | treatment | delta | gain | 最小增益 | 显著 | 通过 |',
              '| --- | --- | --- | --- | --- | --- | --- | --- |']
    if primary:
        lines.append(
            f"| `{primary['metric']}` | {_format_metric(primary['control'])} | "
            f"{_format_metric(primary['treatment'])} | {_signed(primary['delta'])} | "
            f"{_signed(primary['gain'])} | {primary['min_gain']} | "
            f"{'是' if primary['significant'] else '否'} | "
            f"{'是' if primary['passed'] else '否'} |")
    else:
        lines.append('| — | — | — | — | — | — | — | — |')
    for name, compare in (summary.get('secondary') or {}).items():
        lines.append(
            f"| `{name}`（次） | {_format_metric(compare['control'])} | "
            f"{_format_metric(compare['treatment'])} | {_signed(compare['delta'])} | "
            f"{_signed(compare['gain'])} | — | — | "
            f"{'是' if compare['passed'] else '否'} |")
    risk = summary.get('risk') or {}
    constraints = summary.get('constraints') or {}
    lines += ['',
              '| 门禁 | control | treatment | 结果 |',
              '| --- | --- | --- | --- |',
              (f"| 风险 `{risk.get('metric')}`（≤ {risk.get('max')}） | "
              f"{_format_metric(risk.get('control'))} | "
              f"{_format_metric(risk.get('treatment'))} | "
              f"命中 {risk.get('hits', 0)} 条；"
              f"回归 {'是' if risk.get('regression') else '否'} |"),
              (f"| 约束 `{constraints.get('metric')}`（≥ {constraints.get('min')}） | "
              f"{_format_metric(constraints.get('control'))} | "
              f"{_format_metric(constraints.get('treatment'))} | "
              f"低于下限 {constraints.get('below_min', 0)} 条；"
              f"回归 {'是' if constraints.get('regression') else '否'} |"),
              '']


def _render_gates(result: ExperimentResult, lines: list[str]) -> None:
    lines += ['## 4. 门禁明细', '',
              '| 门禁 | 通过 | 明细 |', '| --- | --- | --- |']
    for gate in result.gates:
        lines.append(f"| `{gate['gate']}` | {'✅' if gate['passed'] else '❌'} | "
                     f"{_short_json(gate.get('detail') or {})} |")
    lines.append('')


def _render_samples(result: ExperimentResult, lines: list[str]) -> None:
    plan = result.plan
    primary = plan.primary.name
    lines += ['## 5. 样本级明细', '',
              (f'| 样本 | 分层 | 切分 | control {primary} | treatment {primary} | '
              f'control 风险 | treatment 风险 | 状态 |'),
              '| --- | --- | --- | --- | --- | --- | --- | --- |']
    for row in result.evidence.get('samples') or []:
        control = row.get('control') or {}
        treatment = row.get('treatment') or {}
        statuses = f"{control.get('status', '—')}/{treatment.get('status', '—')}"
        lines.append(
            f"| `{row.get('sample_id')}` | {row.get('stratum')} | "
            f"{row.get('split')} | {_observation_value(control, primary)} | "
            f"{_observation_value(treatment, primary)} | "
            f"{_observation_value(control, plan.risk_metric)} | "
            f"{_observation_value(treatment, plan.risk_metric)} | {statuses} |")
    lines.append('')


def _render_rollback(result: ExperimentResult, lines: list[str]) -> None:
    plan = result.rollback_plan
    lines += ['## 6. 回滚计划', '',
              f"- 动作：`{plan.get('action')}` → `{plan.get('target')}`",
              (f"- 是否需要回滚：{'是' if plan.get('required') else '否'}；"
              f"是否已执行：{'是' if plan.get('applied') else '否'}"),
              '- 步骤：']
    for step in plan.get('steps') or []:
        lines.append(f'  - {step}')
    lines += [f"- 验证：{_short_json(plan.get('verification') or {}, 300)}",
              f"- 说明：{plan.get('note')}", '']


def render_report(result: ExperimentResult) -> str:
    """把结果渲染成 Markdown（确定性，不含时间戳）。"""
    if not isinstance(result, ExperimentResult):
        raise ExperimentError('render_report 需要 ExperimentResult')
    plan = result.plan
    lines = [
        f'# V4.23 受控实验：{plan.proposal_id}', '',
        '> 运行器：`' + result.runner_label + '`。若这是 fake runner，分数是预设的，'
        '**不代表真实模型效果**，不能据此晋升生产策略。', '',
        '## 0. 决定', '',
        f"- **decision**：`{result.decision}`",
        f"- **stage_reached**：`{result.stage_reached}`",
        f"- 原因：{result.decision_reason}",
        '',
    ]
    _render_plan(result, lines)
    _render_stage(result.metrics, 'tuning', lines)
    _render_stage(result.metrics, 'holdout', lines)
    _render_gates(result, lines)
    _render_samples(result, lines)
    _render_rollback(result, lines)
    lines += [
        '## 7. 边界与局限', '',
        '1. **只返回决定**：promote 不自动应用任何配置；reject 也不会删样本或改策略。',
        '2. **统计是确定性的**：rate 指标用 Wilson 下界做保守比较，mean 指标用均值差；',
        '   没有 bootstrap、没有多重比较校正，也不是完整的推断统计。',
        '3. **小样本 + 分层切分**：留出集不是总体抽样；调参/留出都通过只说明在这批',
        '   冻结样本上达标，不等于线上效果。',
        '4. **runner 由调用方注入**：fake runner 的分数不能当真实效果；真实运行必须',
        '   另行接线并保留模型/提示词/成本记录。',
        '5. **晋升不是生产发布**：即使 decision=promote，也仍需人工审批；生产默认值',
        '   没有被本模块修改。',
        '',
    ]
    return '\n'.join(lines) + '\n'


def write_evaluation(result: ExperimentResult, out_dir: str | Path, *,
                     stem: str = 'experiment',
                     run: Mapping[str, Any] | None = None
                     ) -> tuple[Path, Path]:
    """写出 ``<stem>.json`` + ``<stem>.md``；``run`` 只记录调用信息，不参与判定。"""
    if not isinstance(stem, str) or not stem.strip():
        raise ExperimentError('stem 不能为空')
    if any(token in stem for token in ('/', '\\', '..')):
        raise ExperimentError('stem 不能包含路径分隔符')
    folder = Path(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    payload = result.as_dict()
    if run:
        payload['run'] = copy.deepcopy(dict(run))
    json_path = folder / f'{stem}.json'
    markdown_path = folder / f'{stem}.md'
    atomic_write_json(json_path, payload)
    atomic_write_text(markdown_path, render_report(result))
    return json_path, markdown_path


# ---------------------------------------------------------------------------
# 演示（fake runner；不是真实效果）
# ---------------------------------------------------------------------------


def _demo() -> int:  # pragma: no cover - 手动运行
    """用真实提案 TAP-ADAPT-001 + fake runner 演示晋升与拒绝两条路径。"""
    from datetime import datetime, timedelta, timezone  # 局部导入，模块导入时不依赖时间

    root = Path(__file__).resolve().parents[1]
    proposals_path = (root / 'docs_local' / 'evaluations'
                      / 'v4.12-adaptive-20261204' / 'proposals.json')
    if not proposals_path.is_file():
        print(f'找不到真实提案：{proposals_path}')
        return 2
    payload = json.loads(proposals_path.read_text(encoding='utf-8'))
    proposals = payload.get('proposals') or []
    proposal = next((item for item in proposals
                     if item.get('proposal_id') == 'TAP-ADAPT-001'), None)
    if proposal is None:
        print('提案文件里没有 TAP-ADAPT-001')
        return 2

    try:
        from scripts.knowledge_ab_eval import SAMPLES  # 复用同一批真实线索
    except Exception as exc:  # noqa: BLE001 - 演示需要明确失败
        print(f'无法读取线索集：{exc}')
        return 2

    samples = tuple(
        Sample(item['id'],
               {'title': item['title'], 'brief': item['brief'],
                'synthetic': bool(item.get('synthetic')),
                'source': 'scripts/knowledge_ab_eval.py:SAMPLES'},
               {'stage': item['reference_stage']})
        for item in SAMPLES)
    config = ExperimentConfig(
        seed=DEFAULT_SEED, tuning_ratio=0.5, min_tuning=3, min_holdout=3,
        min_gain_tuning=0.10, min_gain_holdout=0.10,
        secondary_metrics=(MetricSpec('valid_json_rate'),),
        current_policy={'name': 'current_stage_context',
                        'source': 'v4.10-abcd20 baseline (frozen)'})
    plan = build_plan(proposal, samples, config=config)

    long_term = [row.sample_id for row in plan.samples
                 if row.stratum == 'long_term']
    tuning_long_term = [sid for sid in plan.tuning_ids if sid in long_term]
    holdout_long_term = [sid for sid in plan.holdout_ids if sid in long_term]
    if not tuning_long_term or not holdout_long_term:
        print('演示切分未在两侧都包含 long_term 样本，无法构造可观察的 fake 效果')
        return 2

    class _DemoFakeRunner:
        """演示用 fake runner：按预设表返回分数，不调用模型。"""

        def __init__(self, control_wrong: set[str]) -> None:
            self.control_wrong = frozenset(control_wrong)

        def run(self, arm: Arm, sample: Sample) -> Mapping[str, float]:
            stage = 0.0 if (arm.name == 'control'
                            and sample.sample_id in self.control_wrong) else 1.0
            return {'stage_match_rate': stage,
                    'valid_json_rate': 1.0,
                    'risk_hits': 0.0,
                    'constraints_rate': 1.0}

    # 晋升场景：假想在调参/留出各有一条 long_term 样本被 control 判错、treatment 判对。
    uplift_wrong = {tuning_long_term[0], holdout_long_term[0]}
    promote_result = run_experiment(
        plan, _DemoFakeRunner(uplift_wrong),
        runner_label='demo-fake-runner: synthetic uplift (not a model)')
    # 拒绝场景：只在调参集假想一处修正；留出集没有可测增益，验证“留出不过 → reject”。
    null_wrong = {tuning_long_term[0]}
    reject_result = run_experiment(
        plan, _DemoFakeRunner(null_wrong),
        runner_label='demo-fake-runner: tuning-only fix / null holdout '
                     '(not a model)')

    stamp = datetime.now(timezone(timedelta(hours=8))).isoformat(timespec='seconds')
    out = (root / 'docs_local' / 'evaluations'
           / 'v4.23-adaptive-experiment-20261204')
    run_meta = {
        'generated_at': stamp,
        'command': 'python -X utf8 -m research.adaptive_experiment',
        'proposal_source': str(proposals_path.relative_to(root)),
        'runner': 'demo fake runner (preset scores; no model, no network)',
        'warning': 'fake runner 分数是预设的，不是真实效果，不能据此晋升生产策略。',
    }
    write_evaluation(promote_result, out, stem='experiment', run=run_meta)
    write_evaluation(reject_result, out, stem='experiment-null', run=run_meta)
    combined = '\n'.join([
        '# V4.23 受控实验演示（fake runner）', '',
        ('> **演示用 fake runner：所有分数都是预设的，不是真实模型效果，'
        '不能据此晋升任何生产策略。**'), '',
        (f"- 真实提案：`TAP-ADAPT-001`（{proposal.get('kind')}，"
        f"目标 `{proposal.get('target')}`）"),
        f'- 冻结样本：{len(samples)} 条（来自 `scripts/knowledge_ab_eval.py:SAMPLES`）',
        (f'- 切分：seed `{config.seed}`，调参 {len(plan.tuning_ids)} / '
        f'留出 {len(plan.holdout_ids)}'),
        f'- 命令：`{run_meta["command"]}`',
        '',
        f'## 场景 A：fake 提升 → `{promote_result.decision}`', '',
        render_report(promote_result),
        '---', '',
        f'## 场景 B：fake 单侧修正（留出无增益） → `{reject_result.decision}`', '',
        render_report(reject_result),
        '---', '',
        '## 演示结论（不是真实效果）', '',
        (f'- 场景 A 的 fake runner 假想在调参/留出各修正一条 long_term 样本，'
        f'结果为 `{promote_result.decision}`；回滚计划已生成但未应用。'),
        (f'- 场景 B 的 fake runner 只在调参集修正一条 long_term 样本，'
        f'留出集没有增益，结果为 `{reject_result.decision}`。'),
        '- 两个场景都使用同一份冻结样本与同一个 seed；差异只来自 fake runner 的预设分数。',
        '- 本演示没有联网、没有调用模型；真实效果必须用真实 runner 重跑。',
        '',
    ])
    atomic_write_text(out / 'report.md', combined)
    print(json.dumps({
        'out': str(out.relative_to(root)),
        'proposal_id': proposal.get('proposal_id'),
        'promote_decision': promote_result.decision,
        'reject_decision': reject_result.decision,
        'promote_calls': promote_result.evidence['calls'],
        'reject_calls': reject_result.evidence['calls'],
    }, ensure_ascii=False))
    return 0


__all__ = [
    'ARM_NAMES',
    'DECISIONS',
    'DEFAULT_SEED',
    'DEFAULT_WILSON_Z',
    'DIRECTIONS',
    'GUARDRAILS',
    'METRIC_KINDS',
    'PLAN_SCHEMA',
    'SCHEMA',
    'STAGES',
    'TOLERANCE',
    'Arm',
    'ExperimentConfig',
    'ExperimentError',
    'ExperimentPlan',
    'ExperimentResult',
    'MetricSpec',
    'Runner',
    'Sample',
    'build_plan',
    'metric_spec',
    'render_report',
    'run_experiment',
    'split_samples',
    'wilson_bounds',
    'wilson_lower',
    'write_evaluation',
]


if __name__ == '__main__':  # pragma: no cover - 手动演示入口
    raise SystemExit(_demo())
