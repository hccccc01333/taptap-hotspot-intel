"""Shared helpers for the autonomous evaluation/arbitration layer.

Every value produced here is a *proxy signal*.  Nothing in this layer can
approve, publish, or promote a model into production.  The configuration file
is deliberately parsed with a tiny dependency-free reader (PyYAML is not a
project dependency), so thresholds are read from ``ops_eval/config.yaml``
without adding a new runtime requirement.
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any, Mapping

SCHEMA = 'opseval-evaluation-common-v0.1'
PROXY_NOTE = (
    '所有分数与一致度均为代理信号，不是事实核验、人工批准、发布授权或生产晋升；'
    '外部效度只能来自可观察的公开行为与已核验事实。'
)


class ConfigError(ValueError):
    """Raised when the frozen configuration cannot be read."""


def _scalar(token: str) -> Any:
    text = token.strip()
    if not text:
        return None
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ('"', "'"):
        return text[1:-1]
    low = text.lower()
    if low in ('true', 'yes', 'on'):
        return True
    if low in ('false', 'no', 'off'):
        return False
    if low in ('null', 'none', '~'):
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        return text


def load_config(path: str | Path | None = None) -> dict[str, Any]:
    """Read the simple nested-mapping subset of YAML used by config.yaml."""
    target = Path(path) if path is not None else Path(__file__).resolve().parents[1] / 'config.yaml'
    try:
        lines = target.read_text(encoding='utf-8').splitlines()
    except OSError as exc:  # pragma: no cover - configuration is shipped
        raise ConfigError(f'无法读取配置 {target}: {exc}') from exc
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    for line in lines:
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        indent = len(line) - len(line.lstrip(' '))
        key, sep, rest = line.strip().partition(':')
        if not sep or not key.strip():
            raise ConfigError(f'配置项格式错误: {line!r}')
        while stack and stack[-1][0] >= indent:
            stack.pop()
        parent = stack[-1][1]
        if rest.strip():
            parent[key.strip()] = _scalar(rest)
        else:
            child: dict[str, Any] = {}
            parent[key.strip()] = child
            stack.append((indent, child))
    return root


def cfg(section: Mapping[str, Any] | None, key: str, default: Any) -> Any:
    """Fetch one config value with an explicit, documented initial default."""
    if not isinstance(section, Mapping):
        return default
    value = section.get(key)
    return default if value is None else value


def clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def finite_float(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(result):
        return default
    return result


def monotone_calibrate(raw: Any, scale: float = 4.0) -> float:
    """Monotone (non-decreasing) map from a rubric raw score to [0, 1]."""
    scale = finite_float(scale, 4.0) or 4.0
    return clamp(finite_float(raw, 0.0) / scale, 0.0, 1.0)


def isotonic(values: list[float]) -> list[float]:
    """Pool-adjacent-violators: enforce a non-decreasing sequence.

    Used when several raw observations of the same dimension are calibrated,
    so a calibration step can never invert the judge ordering.
    """
    if not values:
        return []
    blocks: list[tuple[float, int]] = []
    for value in values:
        blocks.append((finite_float(value, 0.0), 1))
        while len(blocks) >= 2 and blocks[-2][0] > blocks[-1][0]:
            hi, count_hi = blocks.pop()
            lo, count_lo = blocks.pop()
            merged = (lo * count_lo + hi * count_hi) / (count_lo + count_hi)
            blocks.append((merged, count_lo + count_hi))
    out: list[float] = []
    for value, count in blocks:
        out.extend([value] * count)
    return out


def normalize(value: Mapping[str, Any] | Any) -> dict[str, Any]:
    """Convert a dataclass with ``as_dict`` (or a mapping) to a plain dict."""
    if isinstance(value, Mapping):
        return dict(value)
    as_dict = getattr(value, 'as_dict', None)
    return dict(as_dict()) if callable(as_dict) else {}


def proxy_authorization() -> dict[str, Any]:
    """The only authorization object this layer is ever allowed to emit."""
    return {
        'proxy_only': True,
        'approved': False,
        'publication': False,
        'production_default': 'V3',
        'production_config_modified': False,
        'human_operators_involved': False,
    }


def norm_text(value: Any) -> str:
    """Whitespace-insensitive normalization used ONLY for verbatim matching."""
    return re.sub(r'\s+', '', str(value or ''))
