"""V4 自主研究层：从线索到研究计划、缺口驱动取证、独立核验与交付组装。

本包不替换 V3 生产链路，也不直接写 V3 生产表。它复用
:mod:`acquisition` 的执行契约（动作、收据、预算、页面版本）与
``context/`` 的交付契约，把「一条线索」变成「一份带证据与未知项的研究产出」。

模块边界：

- :mod:`research.model`：冻结契约（问题、计划、状态、候选事实、产出）；
- :mod:`research.planner`：线索 → 研究问题清单（确定性模板优先）；
- :mod:`research.loop`：缺口驱动的多轮取证循环（复用 AcquisitionHarness）；
- :mod:`research.verifier`：引文逐字支持与页面版本绑定的确定性核验；
- :mod:`research.pack`：研究产出 → 业务事件包 → 三类交付；
- :mod:`research.cli`：端到端演示入口。
"""

from .model import (
    SCHEMA_VERSION,
    CandidateFact,
    CandidateSource,
    QuestionState,
    ResearchLead,
    ResearchOutcome,
    ResearchPlan,
    ResearchQuestion,
    ResearchState,
)

__all__ = [
    'SCHEMA_VERSION',
    'CandidateFact',
    'CandidateSource',
    'QuestionState',
    'ResearchLead',
    'ResearchOutcome',
    'ResearchPlan',
    'ResearchQuestion',
    'ResearchState',
]
