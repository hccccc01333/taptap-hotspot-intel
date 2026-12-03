"""TapTap 业务知识引擎（V4.05）：结构化业务知识单元 + 可追溯来源。

当前只实现第一批：官方运营手册与官方 CLI Skills 派生出的知识单元（``seeds/``）。
案例库、社区观察与知识增强评测尚未实现，不得把本包当作完整知识库。
"""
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
    'EVIDENCE_STATUSES',
    'KB_IDS',
    'KnowledgeError',
    'KnowledgeUnit',
    'OFFICIAL_SOURCE_TYPES',
    'SCHEMA_VERSION',
    'SOURCE_TYPES',
    'STAGES',
    'describe',
    'digest_text',
    'load_units',
    'parse_units',
    'render_context',
    'save_units',
    'select_units',
    'validate_units',
]
