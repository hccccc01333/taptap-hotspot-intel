"""TapTap 业务知识引擎（V4.05）：结构化业务知识单元 + 可追溯来源。

当前包含第一批知识单元（官方运营手册与官方 CLI Skills 派生）与
第一批公开运营案例（发布会 / 试玩节 / 玩聚节）。案例库、社区观察与知识增强评测
尚未完整实现，不得把本包当作完整知识库。
"""
from .cases import (
    CASE_SCHEMA_VERSION,
    EFFECT_STATUSES,
    CaseError,
    CaseStudy,
    describe_cases,
    load_cases,
    parse_cases,
    save_cases,
    validate_cases,
)
from .player_needs import (
    CATEGORIES,
    NEED_SCHEMA_VERSION,
    NeedError,
    NeedObservation,
    describe_needs,
    load_needs,
    parse_needs,
    save_needs,
    validate_needs,
)
from .schema import (
    EVIDENCE_STATUSES,
    KB_IDS,
    KnowledgeError,
    KnowledgeUnit,
    OFFICIAL_SOURCE_TYPES,
    SCHEMA_VERSION,
    SOURCE_TYPES,
    STAGES,
    digest_text,
    validate_units,
)
from .store import (
    describe,
    load_units,
    parse_units,
    render_context,
    save_units,
    select_units,
)

__all__ = [
    'CASE_SCHEMA_VERSION',
    'CATEGORIES',
    'EFFECT_STATUSES',
    'EVIDENCE_STATUSES',
    'KB_IDS',
    'CaseError',
    'CaseStudy',
    'KnowledgeError',
    'KnowledgeUnit',
    'NEED_SCHEMA_VERSION',
    'NeedError',
    'NeedObservation',
    'OFFICIAL_SOURCE_TYPES',
    'SCHEMA_VERSION',
    'SOURCE_TYPES',
    'STAGES',
    'describe',
    'describe_cases',
    'describe_needs',
    'digest_text',
    'load_cases',
    'load_needs',
    'load_units',
    'parse_cases',
    'parse_needs',
    'parse_units',
    'render_context',
    'save_cases',
    'save_needs',
    'save_units',
    'select_units',
    'validate_cases',
    'validate_needs',
    'validate_units',
]
