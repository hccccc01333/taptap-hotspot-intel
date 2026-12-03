"""Deterministic bootstrap utilities with optional event-level clustering.

Config defaults mirror ``ops_eval/config.yaml`` → ``statistics``:

    bootstrap_iterations: 10000
    confidence_level: 0.95
    clustered_by_event: true

The bootstrap uses ``random.Random(seed)`` (never the global RNG), so the same
inputs and seed always produce the same interval.  When ``clustered_by_event``
is true, whole events are resampled with replacement rather than rows: cases
from one event are correlated and treating them as independent would produce
over-confident intervals.
"""
from __future__ import annotations

import math
import random
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence


def _norm_cdf(z: float) -> float:
    """Standard-normal CDF via math.erf (no stdlib statistics dependency)."""
    return 0.5 * (1.0 + math.erf(z / math.sqrt(2.0)))


def _norm_inv_cdf(p: float) -> float:
    """Acklam's rational approximation for the standard-normal quantile.

    Absolute error < 1.15e-9, which is ample for confidence intervals.  Kept
    local so this module works even when a package named ``statistics``
    shadows the Python standard library on sys.path.
    """
    if not 0.0 < p < 1.0:
        raise ValueError('p 必须在 (0, 1) 内')
    a = (-39.69683028665376, 220.9460984245205, -275.9285104469687,
         138.3577518672690, -30.66479806614716, 2.506628277459239)
    b = (-54.47609879822406, 161.5858368580409, -155.6989798598866,
         66.80131188771972, -13.28068155288572)
    c = (-0.007784894002430293, -0.3223964580411365, -2.400758277161838,
         -2.549732539343734, 4.374664141464968, 2.938163982698783)
    d = (0.007784695709041462, 0.3224671290700398, 2.445134137142996,
         3.754408661907416)
    p_low, p_high = 0.02425, 1.0 - 0.02425
    if p < p_low:
        q = math.sqrt(-2.0 * math.log(p))
        return (((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
               ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    if p > p_high:
        q = math.sqrt(-2.0 * math.log(1.0 - p))
        return -(((((c[0] * q + c[1]) * q + c[2]) * q + c[3]) * q + c[4]) * q + c[5]) / \
                ((((d[0] * q + d[1]) * q + d[2]) * q + d[3]) * q + 1.0)
    q = p - 0.5
    r = q * q
    return (((((a[0] * r + a[1]) * r + a[2]) * r + a[3]) * r + a[4]) * r + a[5]) * q / \
           (((((b[0] * r + b[1]) * r + b[2]) * r + b[3]) * r + b[4]) * r + 1.0)

DEFAULT_ITERATIONS = 10000
DEFAULT_CONFIDENCE = 0.95
DEFAULT_CLUSTERED_BY_EVENT = True
DEFAULT_SEED = 0


def load_statistics_config(path: str | Path | None = None) -> dict[str, Any]:
    """Read the ``statistics`` section of config.yaml.

    Uses PyYAML when installed and a minimal line parser otherwise.  Missing
    keys fall back to the documented defaults; the function never raises for a
    missing file.
    """
    cfg: dict[str, Any] = {
        'iterations': DEFAULT_ITERATIONS,
        'confidence_level': DEFAULT_CONFIDENCE,
        'clustered_by_event': DEFAULT_CLUSTERED_BY_EVENT,
    }
    if path is None:
        path = Path(__file__).resolve().parents[1] / 'config.yaml'
    try:
        text = Path(path).read_text(encoding='utf-8')
    except (OSError, UnicodeError):
        return cfg
    section: dict[str, str] = {}
    in_section = False
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if not line or line.lstrip().startswith('#'):
            continue
        if not line[:1].isspace():
            in_section = line.strip() == 'statistics:'
            continue
        if in_section and ':' in line:
            key, _, value = line.strip().partition(':')
            section[key.strip()] = value.split('#', 1)[0].strip()
    if not section:  # PyYAML path (handles nested/odd indentation)
        try:
            import yaml  # type: ignore
            section = dict(yaml.safe_load(text).get('statistics') or {})
        except Exception:
            pass
    mapping = {
        'bootstrap_iterations': 'iterations',
        'confidence_level': 'confidence_level',
        'clustered_by_event': 'clustered_by_event',
    }
    for key, target in mapping.items():
        if key in section:
            value = section[key]
            if isinstance(value, str):
                low = value.strip().lower()
                if low in ('true', 'false'):
                    value = low == 'true'
                else:
                    try:
                        value = float(value) if '.' in value else int(value)
                    except ValueError:
                        continue
            cfg[target] = value
    return cfg


def mean(values: Sequence[float]) -> float | None:
    vals = [float(v) for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def quantile(sorted_values: Sequence[float], q: float) -> float | None:
    """Linear-interpolated quantile of an already sorted sequence."""
    if not sorted_values:
        return None
    q = min(1.0, max(0.0, q))
    pos = q * (len(sorted_values) - 1)
    lo, hi = int(math.floor(pos)), int(math.ceil(pos))
    if lo == hi:
        return float(sorted_values[lo])
    return float(sorted_values[lo] * (hi - pos) + sorted_values[hi] * (pos - lo))


def normal_quantile(p: float) -> float:
    return float(_norm_inv_cdf(min(1 - 1e-12, max(1e-12, p))))


def normal_two_sided_p(z: float) -> float:
    return float(2 * (1 - _norm_cdf(abs(z))))


def wilson_interval(successes: int, n: int, confidence: float = DEFAULT_CONFIDENCE) -> dict[str, Any]:
    """Wilson score interval for a binomial proportion (denominator included)."""
    if n <= 0:
        return {'estimate': None, 'ci': [None, None], 'successes': int(successes),
                'n': int(n), 'confidence': confidence, 'method': 'wilson'}
    p = successes / n
    z = normal_quantile((1 + confidence) / 2)
    denom = 1 + z * z / n
    center = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return {
        'estimate': float(p),
        'ci': [float(max(0.0, center - half)), float(min(1.0, center + half))],
        'successes': int(successes), 'n': int(n), 'confidence': confidence,
        'method': 'wilson',
    }


def bootstrap_ci(
    values: Sequence[float],
    *,
    statistic: Callable[[list[float]], float | None] | None = None,
    iterations: int = DEFAULT_ITERATIONS,
    confidence: float = DEFAULT_CONFIDENCE,
    clustered_by_event: bool | None = None,
    clusters: Sequence[Any] | None = None,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Percentile bootstrap CI for a statistic of ``values``.

    ``clustered_by_event=True`` resamples whole event groups (from ``clusters``)
    with replacement; otherwise rows are resampled i.i.d.  Returns estimate,
    CI, and all denominators so a report never shows a naked point estimate.
    """
    if clustered_by_event is None:
        clustered_by_event = DEFAULT_CLUSTERED_BY_EVENT
    stat = statistic or mean
    vals = [float(v) for v in values if v is not None]
    n = len(vals)
    result: dict[str, Any] = {
        'estimate': stat(list(vals)) if n else None,
        'ci': [None, None], 'confidence': confidence, 'iterations': int(iterations),
        'n': n, 'n_clusters': None, 'method': 'cluster' if clustered_by_event else 'iid',
        'seed': int(seed),
    }
    if n == 0 or int(iterations) <= 0:
        return result

    groups: dict[Any, list[float]] = {}
    if clustered_by_event:
        if clusters is None or len(clusters) != len(values):
            raise ValueError('clustered_by_event=true 需要等长的 clusters（event_id）')
        # Keep only values that were not None, aligned by original position.
        for value, cluster in zip(values, clusters):
            if value is None:
                continue
            groups.setdefault(cluster, []).append(float(value))
        if len(groups) < 2:
            # A single cluster cannot be resampled meaningfully; fall back but
            # make the fallback explicit rather than silently pretending.
            result['method'] = 'iid_single_cluster_fallback'
            clustered_by_event = False
        else:
            result['n_clusters'] = len(groups)
            cluster_keys = list(groups)

    rng = random.Random(seed)
    boots: list[float] = []
    for _ in range(int(iterations)):
        if clustered_by_event:
            sample: list[float] = []
            for _ in range(len(cluster_keys)):
                sample.extend(groups[cluster_keys[rng.randrange(len(cluster_keys))]])
        else:
            sample = [vals[rng.randrange(n)] for _ in range(n)]
        value = stat(sample)
        if value is not None:
            boots.append(float(value))
    boots.sort()
    alpha = (1 - confidence) / 2
    result['ci'] = [quantile(boots, alpha), quantile(boots, 1 - alpha)]
    result['n_bootstrap'] = len(boots)
    return result


def bootstrap_difference(
    values_a: Sequence[float],
    values_b: Sequence[float],
    *,
    iterations: int = DEFAULT_ITERATIONS,
    confidence: float = DEFAULT_CONFIDENCE,
    clusters: Sequence[Any] | None = None,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """CI for mean(a) - mean(b), resampling paired rows (or events)."""
    if len(values_a) != len(values_b):
        raise ValueError('values_a 与 values_b 必须等长（配对比较）')
    diffs = [float(a) - float(b) for a, b in zip(values_a, values_b)]
    out = bootstrap_ci(diffs, iterations=iterations, confidence=confidence,
                       clustered_by_event=clusters is not None, clusters=clusters,
                       seed=seed)
    out['metric'] = 'mean_difference'
    return out
