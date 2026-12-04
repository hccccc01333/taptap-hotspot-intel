"""V4.0.0 发布清单：门禁 8/8 后才允许生成（不自动打标签）。

这个模块只做「把发布事实写成一个可审计 manifest」；打标签与部署仍由人执行。
"""
from __future__ import annotations

from typing import Any

SCHEMA = 'v4-release-manifest-v0.1'


class FinalizeError(ValueError):
    """门禁未通过或证据不完整。"""


def build_manifest(*, version: str, commit: str, gate_result: dict[str, Any],
                   evidence: dict[str, Any], generated_at: str) -> dict[str, Any]:
    if not isinstance(gate_result, dict) or gate_result.get('ready_for_release') is not True:
        blockers = (gate_result or {}).get('blocking_gates') or ['unknown']
        raise FinalizeError(f'门禁未通过：{blockers}')
    if not version.startswith('v4.0.0'):
        raise FinalizeError('version 需以 v4.0.0 开头')
    if len(commit.strip()) < 7:
        raise FinalizeError('commit 至少 7 位')
    tests = (evidence or {}).get('tests') or {}
    if tests.get('green') is not True:
        raise FinalizeError('证据中 tests.green 不为 true')
    suites = tests.get('suites') or {}
    return {
        'schema': SCHEMA,
        'version': version,
        'commit': commit.strip(),
        'generated_at': generated_at,
        'gate': {
            'ready_for_release': True,
            'blocking_gates': [],
            'total': len(gate_result.get('gates') or []),
        },
        'tests': {'green': True, 'suites': dict(suites)},
        'review': (evidence or {}).get('review') or {},
        'note': '清单只记录发布事实；打标签、部署与切换默认入口仍由人执行。',
    }


__all__ = ['SCHEMA', 'FinalizeError', 'build_manifest']
