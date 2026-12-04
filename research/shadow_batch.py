"""多对 V3/V4 影子对照的聚合（离线）。

`v3_v4_shadow_compare.py` 一次只比较一对；本模块把多对 `compare.json` 汇总成
可读的表，并明确：

- 只接受 ``mode=real`` 且事件匹配的对照；fixture 或事件不一致的**不得混入统计**；
- 缺失字段保持 ``None``，不算 0；
- 只做描述统计（计数/均值/不可比字段频率），不宣称质量胜负。
"""
from __future__ import annotations

from typing import Any, Iterable, Sequence

SCHEMA = 'research-shadow-batch-v0.1'
FIELDS = ('fact_count', 'quote_support_count', 'source_count', 'status',
          'checks_passed', 'cost', 'latency')


class ShadowBatchError(ValueError):
    """对照记录不合法。"""


def parse_compare(compare: dict[str, Any], *, label: str = '') -> dict[str, Any]:
    if not isinstance(compare, dict):
        raise ShadowBatchError('compare 必须是对象')
    if compare.get('mode') != 'real':
        raise ShadowBatchError(f'{label or "?"} 不是真实对照（mode={compare.get("mode")!r}）')
    same = compare.get('same_event') or {}
    if not same.get('matched'):
        raise ShadowBatchError(f'{label or "?"} 事件不匹配，不能进入统计')
    metrics = compare.get('metrics')
    if not isinstance(metrics, dict):
        raise ShadowBatchError(f'{label or "?"} 缺少 metrics')
    row: dict[str, Any] = {'label': label or same.get('v4_title') or '?',
                           'mode': 'real', 'matched': True, 'fields': {}}
    for field in FIELDS:
        metric = metrics.get(field) or {}
        row['fields'][field] = {
            'v3': metric.get('v3'),
            'v4': metric.get('v4'),
            'comparable': bool(metric.get('comparable')),
        }
    row['incomparable'] = [item.get('field') for item in compare.get('incomparable') or []
                           if isinstance(item, dict)]
    return row


def _mean(values: Sequence[float]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def summarize(rows: Iterable[dict[str, Any]]) -> dict[str, Any]:
    rows = list(rows)
    if not rows:
        return {'total': 0, 'comparable_fact_rows': 0}
    facts_v3 = [row['fields']['fact_count']['v3'] for row in rows
                if row['fields']['fact_count']['comparable']
                and isinstance(row['fields']['fact_count']['v3'], int)]
    facts_v4 = [row['fields']['fact_count']['v4'] for row in rows
                if row['fields']['fact_count']['comparable']
                and isinstance(row['fields']['fact_count']['v4'], int)]
    checks = [row['fields']['checks_passed']['v4'] for row in rows
              if isinstance(row['fields']['checks_passed']['v4'], int)]
    latency = [row['fields']['latency']['v3'] for row in rows
               if isinstance(row['fields']['latency']['v3'], (int, float))]
    incomparable: dict[str, int] = {}
    for row in rows:
        for field in row['incomparable']:
            incomparable[field] = incomparable.get(field, 0) + 1
    v4_zero = sum(1 for value in facts_v4 if value == 0)
    v4_higher = sum(1 for a, b in zip(facts_v3, facts_v4) if b > a)
    return {
        'schema': SCHEMA,
        'total': len(rows),
        'comparable_fact_rows': len(facts_v4),
        'avg_facts_v3': _mean([float(v) for v in facts_v3]) if facts_v3 else None,
        'avg_facts_v4': _mean([float(v) for v in facts_v4]) if facts_v4 else None,
        'v4_zero_fact_rows': v4_zero,
        'v4_more_facts_rows': v4_higher,
        'v4_checks_rows': len(checks),
        'avg_latency_v3_s': _mean([float(v) for v in latency]) if latency else None,
        'incomparable_fields': dict(sorted(incomparable.items())),
    }


def render_report(rows: Sequence[dict[str, Any]], summary: dict[str, Any]) -> str:
    lines = ['# 多对 V3/V4 影子对照汇总（字段级）', '',
             '- 只含 `mode=real` 且事件匹配的对照；fixture 与不匹配记录已排除。',
             '- 只做描述统计，不判断质量胜负；V3 是历史记录，V4 是同日重跑。', '',
             '## 汇总', '',
             f"- 对数：{summary['total']}（事实可比 {summary['comparable_fact_rows']}）",
             f"- 平均事实数：V3 {summary['avg_facts_v3']} / V4 {summary['avg_facts_v4']}",
             f"- V4 事实为 0 的对数：{summary['v4_zero_fact_rows']}；V4 事实更多的对数：{summary['v4_more_facts_rows']}",
             f"- 有 checks 的 V4 对数：{summary['v4_checks_rows']}",
             f"- V3 平均 run 时长（代理）：{summary['avg_latency_v3_s']} s",
             f"- 不可比字段：{summary['incomparable_fields']}", '',
             '## 逐对', '',
             '| 事件 | V3 事实 | V4 事实 | V4 检查 | V3 时长(s) | 不可比 |',
             '| --- | --- | --- | --- | --- | --- |']
    for row in rows:
        f = row['fields']
        lines.append(f"| {row['label']} | {f['fact_count']['v3']} | {f['fact_count']['v4']} | "
                     f"{f['checks_passed']['v4']} | {f['latency']['v3']} | "
                     f"{', '.join(row['incomparable'])} |")
    lines += ['', '## 边界', '',
              '- V3 与 V4 的输入不是同一快照：V3 是 2026-10 的历史记录，V4 是同日重新抓取；',
              '- 事实条数受抓取正文长度影响，不能直接读成质量；',
              '- checks/成本/延迟在 V3/V4 之间多数不可比，见每一行的「不可比」。']
    return '\n'.join(lines)


__all__ = ['FIELDS', 'SCHEMA', 'ShadowBatchError', 'parse_compare', 'render_report',
           'summarize']
