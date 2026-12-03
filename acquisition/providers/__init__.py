"""V4 Provider 层：通用能力（搜索/抓取/OCR）的统一接入与降级。

供应商不写死；结果统一进证据契约；未接入或未验证的供应商如实报告不可用。
"""

from .base import (
    CAPABILITIES,
    RESULT_STATUSES,
    Provider,
    ProviderResult,
    failed,
    merge_cost,
    unavailable,
)
from .evidence_adapter import to_evidence, to_search_candidates
from .registry import (
    Candidate,
    ProviderEntry,
    ProviderRegistry,
    default_registry,
)
from .tool_router import Attempt, ToolCall, ToolRouter

__all__ = [
    'CAPABILITIES',
    'RESULT_STATUSES',
    'Attempt',
    'Candidate',
    'Provider',
    'ProviderEntry',
    'ProviderRegistry',
    'ProviderResult',
    'ToolCall',
    'ToolRouter',
    'default_registry',
    'failed',
    'merge_cost',
    'to_evidence',
    'to_search_candidates',
    'unavailable',
]
