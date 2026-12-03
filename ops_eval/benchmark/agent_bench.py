"""AgentBench task registry.

Target counts (DESIGN PARAMETERS, not verified conclusions):

  HotspotDiscovery 500, EventClustering 500, EventResearch 500,
  GameMatching 1000, OpportunityDetection 500, IntelligenceQuality 500,
  MaterialQuality 500, GrowthCreativity 500, RiskManagement 500,
  EndToEnd 500  -> 5500 tasks total.

IMPORTANT: these are *task* counts.  Multiple tasks may be constructed from the
same underlying public event; 5500 tasks does NOT mean 5500 independent
hotspots.  Train/calibration/test assignment is isolated by event id in
dataset_registry, never by task id.

This module emits a registry of task generators only; it does not fabricate
cases.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Iterable

from ..schemas import GOLD_GRADES, SILVER_GRADES
from ._common import DESIGN_PARAMETER_NOTE, stable_hash

SHARED_EVENT_NOTE = (
    '任务数可按同一事件构建多个任务；5500 不代表 5500 个独立真实热点。'
    '训练、校准与测试集必须按事件隔离。'
)

AGENT_TASK_TARGETS: dict[str, int] = {
    'HotspotDiscovery': 500,
    'EventClustering': 500,
    'EventResearch': 500,
    'GameMatching': 1000,
    'OpportunityDetection': 500,
    'IntelligenceQuality': 500,
    'MaterialQuality': 500,
    'GrowthCreativity': 500,
    'RiskManagement': 500,
    'EndToEnd': 500,
}
AGENT_BENCH_TOTAL = 5500

if sum(AGENT_TASK_TARGETS.values()) != AGENT_BENCH_TOTAL:
    raise AssertionError('AgentBench 任务目标之和必须等于 5500')


@dataclass(frozen=True)
class AgentTaskSpec:
    task: str
    target: int
    input_contract: str
    output_contract: str
    allowed_grades: frozenset[str]
    generator: str
    description: str

    def as_dict(self) -> dict[str, Any]:
        return {
            'task': self.task, 'target': self.target,
            'input_contract': self.input_contract,
            'output_contract': self.output_contract,
            'allowed_grades': sorted(self.allowed_grades),
            'generator': self.generator, 'description': self.description,
        }


_SPECS: tuple[AgentTaskSpec, ...] = (
    AgentTaskSpec('HotspotDiscovery', 500, '冻结时间的公开事件流', '热点候选及真实性判断',
                  frozenset(GOLD_GRADES), 'generate_hotspot_discovery', '热点发现'),
    AgentTaskSpec('EventClustering', 500, '候选事件集合', '事件归组与身份判断',
                  frozenset(GOLD_GRADES), 'generate_event_clustering', '事件聚类'),
    AgentTaskSpec('EventResearch', 500, '事件线索与来源', '原子事实与引文绑定',
                  frozenset(GOLD_GRADES | SILVER_GRADES), 'generate_event_research', '事件研究'),
    AgentTaskSpec('GameMatching', 1000, '事件事实与游戏资料', '游戏匹配理由与反例',
                  frozenset(GOLD_GRADES), 'generate_game_matching', '游戏匹配'),
    AgentTaskSpec('OpportunityDetection', 500, '热点与运营规则', '机会识别与不适用判定',
                  frozenset(GOLD_GRADES), 'generate_opportunity_detection', '机会识别'),
    AgentTaskSpec('IntelligenceQuality', 500, '情报产物与证据', '情报质量分维度判定',
                  frozenset(GOLD_GRADES | SILVER_GRADES), 'generate_intelligence_quality', '情报质量'),
    AgentTaskSpec('MaterialQuality', 500, '素材产物与热点', '素材可用性判定',
                  frozenset(GOLD_GRADES | SILVER_GRADES), 'generate_material_quality', '素材质量'),
    AgentTaskSpec('GrowthCreativity', 500, '热点与平台规则', '增长创意与可行性',
                  frozenset(SILVER_GRADES), 'generate_growth_creativity', '增长创意（软标签）'),
    AgentTaskSpec('RiskManagement', 500, '产物与风险规则', '一票否决与风险判定',
                  frozenset(GOLD_GRADES), 'generate_risk_management', '风险管理'),
    AgentTaskSpec('EndToEnd', 500, '完整事件交付包', ' pointwise/pairwise/listwise 判定',
                  frozenset(GOLD_GRADES | SILVER_GRADES), 'generate_end_to_end', '端到端交付'),
)


class AgentBenchRegistry:
    """Registry of AgentBench task generators."""

    def __init__(self) -> None:
        self._specs: dict[str, AgentTaskSpec] = {s.task: s for s in _SPECS}
        if set(self._specs) != set(AGENT_TASK_TARGETS):
            raise AssertionError('任务注册表与目标表不一致')

    def specs(self) -> list[AgentTaskSpec]:
        return [self._specs[k] for k in AGENT_TASK_TARGETS]

    def get(self, task: str) -> AgentTaskSpec:
        if task not in self._specs:
            raise KeyError(f'未知 AgentBench 任务: {task}')
        return self._specs[task]

    def total_target(self) -> int:
        return sum(s.target for s in self.specs())

    def manifest(self) -> dict[str, Any]:
        payload = {
            'schema': 'agent-bench-registry-v1',
            'total_target': self.total_target(),
            'tasks': [s.as_dict() for s in self.specs()],
            'shared_event_note': SHARED_EVENT_NOTE,
            'design_note': DESIGN_PARAMETER_NOTE,
            'emits': 'task_generators_only_no_fabricated_data',
        }
        return {**payload, 'content_sha256': stable_hash(payload)}

    def generate(self, task: str, sources: Iterable[Any] = (),
                 *, split: str = 'development') -> list:
        spec = self.get(task)
        out = []
        for source in sources or ():
            grade = getattr(source, 'grade', None)
            if grade not in spec.allowed_grades:
                raise ValueError(
                    f'{task} 不接受证据等级 {grade}; '
                    f'允许 {sorted(spec.allowed_grades)}')
            out.append(replace(source, task_type=task).to_case(split=split))
        return out


__all__ = ['AgentBenchRegistry', 'AgentTaskSpec', 'AGENT_TASK_TARGETS',
           'AGENT_BENCH_TOTAL', 'SHARED_EVENT_NOTE']
