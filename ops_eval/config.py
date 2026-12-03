"""Config loader with a pure-Python YAML subset parser (no PyYAML dependency).

Supports nested maps, booleans, ints, floats and quoted strings — the shape
used by ops_eval/config.yaml.  Unknown constructs raise rather than silently
produce a wrong evaluation policy.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any


def _scalar(raw: str) -> Any:
    value = raw.strip()
    if value.lower() in ('true', 'yes'):
        return True
    if value.lower() in ('false', 'no'):
        return False
    if value.lower() in ('null', 'none', '~'):
        return None
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    try:
        return int(value)
    except ValueError:
        pass
    try:
        return float(value)
    except ValueError:
        pass
    return value


def parse_yaml(text: str) -> dict[str, Any]:
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        indent = len(line) - len(line.lstrip(' '))
        body = line.strip()
        if ':' not in body:
            raise ValueError(f'config.yaml L{lineno}: 无法解析（缺少冒号）: {body}')
        key, _, raw = body.partition(':')
        key = key.strip()
        while stack and indent <= stack[-1][0]:
            stack.pop()
        if not stack:
            raise ValueError(f'config.yaml L{lineno}: 缩进错误')
        parent = stack[-1][1]
        if raw.strip() == '':
            child: dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _scalar(raw)
    return root


def load_config(path: str | Path) -> dict[str, Any]:
    text = Path(path).read_text(encoding='utf-8')
    cfg = parse_yaml(text)
    if cfg.get('evaluation', {}).get('human_review_required') is not False:
        raise ValueError('配置必须设置 evaluation.human_review_required=false')
    if cfg.get('evaluation', {}).get('automatic_publication') is not False:
        raise ValueError('配置必须设置 evaluation.automatic_publication=false')
    if cfg.get('providers', {}).get('paid_fallback') is not False:
        raise ValueError('配置必须设置 providers.paid_fallback=false（免费模型优先）')
    return cfg
