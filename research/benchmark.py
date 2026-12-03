"""评测基准冻结：把「用哪些样本、什么版本、什么参数」固定下来。

没有冻结清单的评测结果只能算一次运行，不能算结论。本模块提供：

1. **冻结**：扫描取证目录，按 ``event_id`` 去重，记录每个样本的 ``page_version``
   与 ``body_sha256``；
2. **校验**：运行前逐条核对文件是否仍是冻结时的版本；不一致直接拒绝，不静默重算；
3. **运行**：按清单顺序跑研究循环，报告带清单摘要（``manifest_digest``），
   同一清单 + 同一参数才能得到同一结果。

它不评价事实正确性，也不比较策略优劣；只保证「同一份样本、同一套参数、可复核」。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from acquisition.model import Budget, now_iso
from acquisition.store import AcquisitionStore

from .loop import ResearchRunner
from .model import ResearchLead, normalize_text
from .planner import plan_with_template
from .replay import ReplayDriver, ReplayError, load_replay_event

BENCHMARK_SCHEMA = 'research-benchmark-v0.1'
#: 正文下限：与 ``ingest_pack`` 一致，低于它的样本不能进入事件包。
MIN_BODY_CHARS = 200


class BenchmarkError(ValueError):
    """基准清单或样本不满足冻结契约。"""


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


@dataclass(frozen=True)
class BenchmarkCase:
    case_id: str
    event_id: str
    event_type: str
    evidence_path: str
    page_version: str
    body_sha256: str
    title: str
    url: str
    body_chars: int

    def as_dict(self) -> dict[str, Any]:
        return {'case_id': self.case_id, 'event_id': self.event_id,
                'event_type': self.event_type, 'evidence_path': self.evidence_path,
                'page_version': self.page_version, 'body_sha256': self.body_sha256,
                'title': self.title, 'url': self.url, 'body_chars': self.body_chars}


@dataclass(frozen=True)
class BenchmarkManifest:
    created_at: str
    source_dir: str
    event_types: tuple[str, ...]
    cases: tuple[BenchmarkCase, ...]
    skipped: tuple[dict[str, str], ...] = ()
    schema: str = BENCHMARK_SCHEMA

    @property
    def digest(self) -> str:
        payload = {'schema': self.schema, 'event_types': list(self.event_types),
                   'cases': [case.as_dict() for case in self.cases]}
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True)
                              .encode('utf-8')).hexdigest()

    def as_dict(self) -> dict[str, Any]:
        return {'schema': self.schema, 'created_at': self.created_at,
                'source_dir': self.source_dir,
                'event_types': list(self.event_types),
                'cases': [case.as_dict() for case in self.cases],
                'skipped': list(self.skipped),
                'manifest_digest': self.digest}


def build_manifest(evidence_dir: str | Path, *,
                   event_types: Sequence[str] = ('event', 'patch', 'collab',
                                                 'controversy'),
                   min_body_chars: int = MIN_BODY_CHARS) -> BenchmarkManifest:
    """扫描取证目录并冻结清单；同一事件取正文最长的一份。"""
    root = Path(evidence_dir)
    if not root.is_dir():
        raise BenchmarkError(f'取证目录不存在: {root}')
    best: dict[str, tuple[int, Any, Path]] = {}
    skipped: list[dict[str, str]] = []
    for path in sorted(root.rglob('*/evidence.json')):
        try:
            event = load_replay_event(path)
        except ReplayError as exc:
            skipped.append({'path': str(path), 'reason': f'无效证据: {exc}'})
            continue
        if len(event.body) < min_body_chars:
            skipped.append({'path': str(path),
                            'reason': f'正文不足 {min_body_chars} 字'})
            continue
        current = best.get(event.event_id)
        if current is None or len(event.body) > current[0]:
            best[event.event_id] = (len(event.body), event, path)
    if not best:
        raise BenchmarkError('没有满足条件的样本，无法冻结基准')
    cases: list[BenchmarkCase] = []
    for event_id in sorted(best):
        _, event, path = best[event_id]
        cases.append(BenchmarkCase(
            case_id=event_id, event_id=event_id,
            event_type='event',  # 由运行参数决定模板，清单只记录样本
            evidence_path=str(path), page_version=event.page_version,
            body_sha256=_sha256(event.body), title=event.title, url=event.url,
            body_chars=len(event.body)))
    return BenchmarkManifest(created_at=now_iso(), source_dir=str(root),
                             event_types=tuple(event_types), cases=tuple(cases),
                             skipped=tuple(skipped))


def write_manifest(manifest: BenchmarkManifest, path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest.as_dict(), ensure_ascii=False,
                               indent=2, sort_keys=True), encoding='utf-8')
    return path


def load_manifest(path: str | Path) -> BenchmarkManifest:
    path = Path(path)
    try:
        payload = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchmarkError(f'无法读取基准清单: {exc}') from exc
    if not isinstance(payload, dict) or payload.get('schema') != BENCHMARK_SCHEMA:
        raise BenchmarkError('基准清单 schema 不匹配')
    cases = tuple(BenchmarkCase(
        case_id=str(item['case_id']), event_id=str(item['event_id']),
        event_type=str(item.get('event_type') or 'event'),
        evidence_path=str(item['evidence_path']),
        page_version=str(item['page_version']),
        body_sha256=str(item['body_sha256']), title=str(item.get('title') or ''),
        url=str(item.get('url') or ''), body_chars=int(item.get('body_chars') or 0))
        for item in payload.get('cases') or ())
    if not cases:
        raise BenchmarkError('基准清单没有样本')
    return BenchmarkManifest(
        created_at=str(payload.get('created_at') or ''),
        source_dir=str(payload.get('source_dir') or ''),
        event_types=tuple(payload.get('event_types') or ()),
        cases=cases,
        skipped=tuple(item for item in (payload.get('skipped') or ())
                      if isinstance(item, dict)))


def verify_case(case: BenchmarkCase) -> tuple[bool, str]:
    """核对样本是否仍是冻结时的版本；返回 ``(是否一致, 原因)``。"""
    path = Path(case.evidence_path)
    if not path.is_file():
        return False, '样本文件不存在'
    try:
        event = load_replay_event(path)
    except ReplayError as exc:
        return False, f'样本无法读取: {exc}'
    if event.page_version != case.page_version:
        return False, f'page_version 变化: {case.page_version} -> {event.page_version}'
    if _sha256(event.body) != case.body_sha256:
        return False, '正文哈希变化'
    return True, 'ok'


def run_case(case: BenchmarkCase, event_type: str, *,
             trim: bool = True, expand: bool = True,
             budgets: Budget | None = None) -> dict[str, Any]:
    """按清单跑一个样本 × 一个事件类型。"""
    ok, reason = verify_case(case)
    if not ok:
        raise BenchmarkError(f'{case.case_id} 校验失败: {reason}')
    event = load_replay_event(case.evidence_path)
    lead = ResearchLead(lead_id=f'lead_{case.event_id}', title=case.title or event.title,
                        event_type=event_type, source_urls=(case.url or event.url,),
                        observed_at=event.published_at)
    plan = plan_with_template(lead, trim=trim, expand=expand)
    budgets = budgets or Budget(max_units=24, max_captures=8, max_ocr_calls=8,
                                max_vlm_calls=0, max_steps=30)
    with tempfile_store() as store:
        runner = ResearchRunner(driver_factory=lambda source: ReplayDriver(event),
                                store=store, budgets=budgets)
        outcome = runner.run(plan)
    covered, required = outcome.coverage()
    body_normalized = normalize_text(event.body)
    quotes_ok = sum(1 for fact in outcome.facts
                    if normalize_text(fact.quote) in body_normalized)
    return {
        'case_id': case.case_id, 'event_id': case.event_id,
        'event_type': event_type,
        'page_version': case.page_version,
        'body_chars': len(event.body),
        'required': required, 'covered': covered,
        'coverage_ratio': round(covered / required, 3) if required else 0.0,
        'unknowns': list(outcome.unknowns),
        'facts_total': len(outcome.facts),
        'facts_verified': len(outcome.verified_facts),
        'quotes_in_body': quotes_ok,
        'cost': dict(outcome.cost),
    }


class tempfile_store:  # noqa: N801 - 轻量上下文管理器，保持调用处简洁
    """临时 SQLite 存储：运行结束即清理，不落生产数据目录。"""

    def __enter__(self) -> AcquisitionStore:
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.store = AcquisitionStore(Path(self._tmp.name) / 'store.sqlite3')
        return self.store

    def __exit__(self, *exc: Any) -> None:
        self.store.close()
        self._tmp.cleanup()


def run_manifest(manifest: BenchmarkManifest, *,
                 trim: bool = True, expand: bool = True,
                 event_types: Sequence[str] | None = None,
                 budgets: Budget | None = None) -> dict[str, Any]:
    """按清单跑全部样本 × 事件类型，返回带清单摘要的报告。"""
    types = tuple(event_types or manifest.event_types or ('event',))
    rows: list[dict[str, Any]] = []
    failures: list[dict[str, str]] = []
    for case in manifest.cases:
        for event_type in types:
            try:
                rows.append(run_case(case, event_type, trim=trim, expand=expand,
                                     budgets=budgets))
            except (BenchmarkError, ValueError) as exc:
                failures.append({'case_id': case.case_id, 'event_type': event_type,
                                 'error': f'{type(exc).__name__}: {exc}'})
    ratios = [row['coverage_ratio'] for row in rows]
    summary = {
        'runs': len(rows), 'failures': len(failures),
        'mean_coverage_ratio': round(sum(ratios) / len(ratios), 3) if ratios else 0.0,
        'full_coverage_runs': sum(1 for row in rows if row['coverage_ratio'] >= 1.0),
        'facts_total': sum(row['facts_total'] for row in rows),
        'facts_verified': sum(row['facts_verified'] for row in rows),
        'quotes_in_body': sum(row['quotes_in_body'] for row in rows),
        'units_total': sum(int(row['cost'].get('units') or 0) for row in rows),
    }
    return {
        'schema': 'research-benchmark-report-v0.1',
        'generated_at': now_iso(),
        'manifest_digest': manifest.digest,
        'manifest_created_at': manifest.created_at,
        'source_dir': manifest.source_dir,
        'cases': len(manifest.cases),
        'event_types': list(types),
        'trim': trim, 'expand': expand,
        'summary': summary,
        'runs': rows,
        'failures': failures,
        'note': '基准运行：同一清单 + 同一参数才可复现；覆盖是召回级，'
                '引文核验是确定性代理，不声明事实正确率或业务效果',
    }


__all__ = ['BENCHMARK_SCHEMA', 'BenchmarkCase', 'BenchmarkError', 'BenchmarkManifest',
           'build_manifest', 'load_manifest', 'run_case', 'run_manifest',
           'verify_case', 'write_manifest']
