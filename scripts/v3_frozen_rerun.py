#!/usr/bin/env python3
"""V3 frozen-input rerun entry point (V4.0 release gate G3).

The production V3 app has no delivery CLI that can be pointed at a frozen
*title + URL + collection time* snapshot.  This script builds one without
touching ``agent_v3/`` production code or ``data/v3/agent.sqlite3``:

1. read a frozen manifest (JSON), validate it strictly;
2. create a **minimal throw-away V3 store** in a per-event temp directory;
3. write the frozen clue as V3 ``evidence`` / ``topic`` / ``channel_observation``
   and enqueue the real V3 ``work_item`` rows;
4. replay the frozen collection clock (``as_of``) for freshness decisions and
   ``current_time`` prompts only, then run the production research/delivery
   path: ``main_agent.plan`` -> ``research_child.interpret`` ->
   ``pipeline.process`` (business main + creative plan/production);
5. normalize the V3 output to ``{event, creative, material, assessment}`` and
   write ``v3.json``; write ``run.json`` with calls, tokens, estimated cost,
   duration and failures.

The script never opens the production database for writing.  It does not fall
back to a fake model: a missing credential or model failure is recorded as a
failure, never as a delivery.

Usage::

    python -X utf8 scripts/v3_frozen_rerun.py \
        --manifest docs_local/evaluations/v4.26-v3-rerun-20261204/frozen-events.json \
        --out docs_local/evaluations/v4.26-v3-rerun-20261204 \
        --event event_b380f809fddf4ade9bd2f387c45b915c

    # validate manifest + build the temp store without calling a model
    python -X utf8 scripts/v3_frozen_rerun.py --manifest ... --prepare-only

Exit codes: 0 all selected events completed, 2 some events only partial,
1 any failure or no delivery.  ``--force`` reruns even when a completed
``v3.json`` already exists; repeated runs are otherwise idempotent.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SCHEMA = "v3-frozen-rerun-v0.1"
MANIFEST_SCHEMA = "v3-frozen-manifest-v0.1"
RUN_SCHEMA = "v3-frozen-rerun-run-v0.1"
DEFAULT_OUT = ROOT / "docs_local" / "evaluations" / "v4.26-v3-rerun-20261204"
PRODUCTION_DB = ROOT / "data" / "v3" / "agent.sqlite3"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_BUDGET_YUAN = 0.5
#: DeepSeek Flash peak uncached input / output prices used only for estimates.
INPUT_PRICE_YUAN_PER_M = 2.0
OUTPUT_PRICE_YUAN_PER_M = 8.0
MODEL_STEP_KINDS = frozenset(
    {"model_task", "opencode_task", "intelligence_model", "research_plan_model",
     "event_relation_model", "model"}
)
MAX_BODY_CHARS = 200_000
EVENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class FrozenRerunError(Exception):
    """Base error for manifest/store/run failures."""


class ManifestError(FrozenRerunError):
    """The frozen manifest is missing or invalid."""


class ModelUnavailable(FrozenRerunError):
    """No usable V3 model/credential: fail explicitly, never fake a delivery."""


class BudgetExceeded(FrozenRerunError):
    """The configured real-model budget would be exceeded."""


class UnsafePathError(FrozenRerunError):
    """Refuse to write the production V3 database or a protected path."""


class BusinessDecisionBlocked(FrozenRerunError):
    """V3's main Agent explicitly chose watch/archive: a decision, not a bug."""

    def __init__(self, decisions: list[dict[str, Any]]):
        self.decisions = decisions
        reasons = "；".join(
            f"{item.get('action')}:{str(item.get('reason') or '')[:120]}"
            for item in decisions
        )
        super().__init__(reasons or "V3 主 Agent 判定 watch/archive")


# ---------------------------------------------------------------------------
# Clock replay
# ---------------------------------------------------------------------------


class FrozenDateTime(datetime):
    """A datetime subclass whose ``now()`` returns the frozen collection time."""

    frozen: datetime | None = None

    @classmethod
    def now(cls, tz=None):
        value = cls.frozen or datetime.now(tz)
        if tz is not None:
            return value.astimezone(tz)
        return value.replace(tzinfo=None)


@contextmanager
def freeze_module_clock(module_name: str, at: datetime):
    """Temporarily replace ``module.datetime`` with a frozen clock.

    Production modules import ``datetime`` directly (``from datetime import
    datetime``), so patching the module attribute is the only way to replay the
    collection clock without editing ``agent_v3/``.
    """
    module = importlib.import_module(module_name)
    original = module.datetime
    shim = type("ReplayDateTime", (FrozenDateTime,), {"frozen": at})
    module.datetime = shim
    try:
        yield
    finally:
        module.datetime = original


@contextmanager
def replay_freshness(at: datetime):
    """Make ``freshness.assess`` default to the frozen ``as_of`` time."""
    from agent_v3 import freshness

    original = freshness.assess

    def assess(store, topic, *, at=None):
        return original(store, topic, at=at or FrozenDateTime.frozen or at)

    freshness.assess = assess
    previous = FrozenDateTime.frozen
    FrozenDateTime.frozen = at
    try:
        yield
    finally:
        freshness.assess = original
        FrozenDateTime.frozen = previous


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _clean(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def parse_iso(value: Any, field: str) -> datetime | None:
    text = _clean(value)
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ManifestError(f"{field} 不是合法 ISO 时间：{text}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def normalize_event(raw: Any, index: int) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ManifestError(f"events[{index}] 必须是对象")
    event_id = _clean(raw.get("event_id"))
    if not event_id:
        raise ManifestError(f"events[{index}] 缺少 event_id")
    if not EVENT_ID_RE.fullmatch(event_id) or ".." in event_id:
        raise ManifestError(f"events[{index}].event_id 不安全或格式非法：{event_id!r}")
    title = _clean(raw.get("title"))
    if not title:
        raise ManifestError(f"events[{index}] 缺少 title")
    if len(title) > 300:
        raise ManifestError(f"events[{index}].title 超过 300 字")
    url = _clean(raw.get("url"))
    if not url:
        raise ManifestError(f"events[{index}] 缺少 url")
    try:
        from agent_v3.materials import public_url

        if not public_url(url):
            raise ManifestError(f"events[{index}].url 必须是公开 http(s) 地址")
    except ImportError:
        if not url.startswith(("http://", "https://")):
            raise ManifestError(f"events[{index}].url 必须是公开 http(s) 地址")
    body = raw.get("body")
    if body is None:
        body = ""
    if not isinstance(body, str):
        raise ManifestError(f"events[{index}].body 必须是字符串")
    if len(body) > MAX_BODY_CHARS:
        raise ManifestError(f"events[{index}].body 超过 {MAX_BODY_CHARS} 字")
    published = parse_iso(raw.get("published_at"), f"events[{index}].published_at")
    collected = parse_iso(
        raw.get("collected_at") or raw.get("observed_at"),
        f"events[{index}].collected_at",
    )
    as_of = collected or published or datetime.now(UTC)
    if "as_of" in raw:
        as_of = parse_iso(raw["as_of"], f"events[{index}].as_of") or as_of

    def utc(value: datetime | None) -> str | None:
        # V3 stores and compares ISO timestamps as strings.  Normalize every
        # frozen timestamp to UTC so +08:00 input cannot break lexical cutoffs.
        return value.astimezone(UTC).isoformat(timespec="seconds") if value else None

    context = _clean(raw.get("context"))
    return {
        "event_id": event_id,
        "title": title,
        "url": url,
        "body": body,
        "published_at": utc(published),
        "collected_at": utc(collected),
        "as_of": utc(as_of),
        "context": context or title,
    }


def load_manifest(path: str | Path) -> dict[str, Any]:
    """Load and strictly validate a frozen manifest."""
    source = Path(path)
    if not source.is_file():
        raise ManifestError(f"冻结清单不存在：{source}")
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ManifestError(f"无法解析冻结清单：{source}（{exc}）") from exc
    if not isinstance(data, dict):
        raise ManifestError("冻结清单必须是 JSON 对象")
    events_raw = data.get("events")
    if not isinstance(events_raw, list) or not events_raw:
        raise ManifestError("冻结清单 events 必须是非空数组")
    events = [normalize_event(item, i) for i, item in enumerate(events_raw)]
    seen: set[str] = set()
    for event in events:
        if event["event_id"] in seen:
            raise ManifestError(f"event_id 重复：{event['event_id']}")
        seen.add(event["event_id"])
    return {
        "schema": data.get("schema") or MANIFEST_SCHEMA,
        "frozen_at": data.get("frozen_at"),
        "note": data.get("note"),
        "events": events,
        "source": str(source),
    }


# ---------------------------------------------------------------------------
# Path safety
# ---------------------------------------------------------------------------


def _resolved(path: str | Path) -> Path:
    return Path(path).expanduser().resolve()


def is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def assert_safe_store_path(path: str | Path, *, production_db: Path = PRODUCTION_DB) -> Path:
    """Refuse the production DB and the protected ``data/v3`` tree."""
    target = _resolved(path)
    production = _resolved(production_db)
    if target == production:
        raise UnsafePathError(f"拒绝写入生产 V3 数据库：{target}")
    if is_within(target, production.parent):
        raise UnsafePathError(f"拒绝写入 data/v3 生产目录：{target}")
    if target.suffix.lower() not in (".sqlite3", ".db"):
        raise UnsafePathError(f"临时库必须是 .sqlite3/.db 文件：{target}")
    return target


def assert_safe_output_dir(path: str | Path, *, production_db: Path = PRODUCTION_DB) -> Path:
    target = _resolved(path)
    production = _resolved(production_db)
    if target == production or is_within(target, production.parent):
        raise UnsafePathError(f"拒绝把输出写入 data/v3 生产目录：{target}")
    return target


def safe_event_dir(out_dir: Path, event_id: str) -> Path:
    if not EVENT_ID_RE.fullmatch(event_id) or ".." in event_id:
        raise UnsafePathError(f"event_id 不能用作目录名：{event_id!r}")
    return out_dir / event_id


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)


def file_snapshot(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"exists": False}
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    stat = path.stat()
    return {
        "exists": True,
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": digest.hexdigest(),
    }


# ---------------------------------------------------------------------------
# Frozen store preparation
# ---------------------------------------------------------------------------


def title_key(title: str) -> str:
    text = unicodedata.normalize("NFKC", title).casefold()
    return "".join(c for c in text if not c.isspace()) or title.strip()


def platform_for_url(url: str) -> tuple[str, str, str]:
    """Return ``(platform, evidence_kind, channel_id)`` for a public URL."""
    host = (url.split("//", 1)[-1].split("/", 1)[0]).lower()
    if "taptap.cn" in host:
        return "taptap", "content", "taptap:discover"
    if "bilibili.com" in host:
        return "bilibili", "video", "bilibili:popular"
    if "gcores.com" in host:
        return "gamemedia", "news", "gamemedia:news"
    if "chinanews.com" in host:
        return "chinanews", "news", "chinanews:news"
    if "tieba.baidu.com" in host:
        return "tieba", "content", "tieba:hot"
    if "baidu.com" in host:
        return "baidu", "news", "baidu:realtime"
    if "weibo.com" in host:
        return "weibo", "content", "weibo:hot"
    return "web", "news", "web:frozen"


def external_id_for_url(url: str) -> str:
    path = url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return path.rsplit("/", 1)[-1][:200]


@dataclass
class PreparedEvent:
    event: dict[str, Any]
    evidence_id: str
    topic_id: str
    temp_db: Path


@dataclass
class PreparedStore:
    temp_db: Path
    as_of: datetime
    events: list[PreparedEvent] = field(default_factory=list)


def prepare_store(
    temp_db: str | Path,
    events: Sequence[dict[str, Any]],
    *,
    model_name: str = DEFAULT_MODEL,
    production_db: Path = PRODUCTION_DB,
    rerun_at: datetime | None = None,
) -> PreparedStore:
    """Create a minimal V3 store containing only the frozen clues.

    Only ``temp_db`` is written.  ``production_db`` is used for path guards,
    never opened.
    """
    target = assert_safe_store_path(temp_db, production_db=production_db)
    target.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(target) + suffix)
        if candidate.exists():
            candidate.unlink()
    rerun = rerun_at or datetime.now(UTC)
    rerun_iso = rerun.isoformat(timespec="seconds")
    as_of_values = [datetime.fromisoformat(event["as_of"]) for event in events]
    if not as_of_values:
        raise ManifestError("冻结清单没有可运行事件")
    as_of = min(as_of_values)

    from agent_core.store import dump, now_iso, stable_id
    from agent_v3 import discovery, work
    from agent_v3.store import Store

    store = Store(str(target))
    prepared: list[PreparedEvent] = []
    try:
        # Skip legacy V1/V2 ingest and migration: a frozen rerun must not read
        # unrelated production-era files into the comparison store.
        store.conn.execute("INSERT OR REPLACE INTO settings VALUES('model',?)", (dump(model_name),))
        store.conn.execute(
            "INSERT OR REPLACE INTO settings VALUES('v2_migration',?)",
            (dump({"status": "skipped", "reason": "frozen rerun uses a minimal store"}),),
        )
        store.conn.execute(
            "INSERT OR REPLACE INTO settings VALUES('legacy_ingest_done',?)",
            (dump(now_iso()),),
        )
        store.conn.commit()

        for event in events:
            event_as_of = datetime.fromisoformat(event["as_of"])
            platform, kind, channel_id = platform_for_url(event["url"])
            evidence_id = stable_id(
                "evidence_", f"{event['event_id']}|{event['url']}"
            )
            store.upsert_evidence(
                {
                    "evidence_id": evidence_id,
                    "platform": platform,
                    "external_id": external_id_for_url(event["url"]),
                    "kind": kind,
                    "title": event["title"],
                    "body": event["body"] or event["title"],
                    "url": event["url"],
                    "published_at": event["published_at"],
                    "first_seen_at": event["collected_at"] or event["as_of"],
                    "last_seen_at": event["as_of"],
                    "context": event["context"],
                    "source_path": "v3:read_source:web",
                    "metrics": {"frozen_rerun": True},
                }
            )
            # The as-of observation drives the frozen discovery fingerprint.
            # A second current observation is added after the scan so that
            # production work cutoffs (now - 168h) still see the clue.
            store.conn.execute(
                "INSERT OR REPLACE INTO channel_observation VALUES(?,?,?,?,?)",
                (channel_id, evidence_id, event["as_of"], 1.0, dump({"frozen": True})),
            )
            store.conn.commit()

            # Discovery is replayed at this event's frozen collection time so
            # that signals and the topic fingerprint match that window.
            with freeze_module_clock("agent_v3.discovery", event_as_of):
                discovery.scan(store)

            row = store.conn.execute(
                "SELECT topic_id FROM topic_member WHERE evidence_id=? AND active=1 ORDER BY topic_id LIMIT 1",
                (evidence_id,),
            ).fetchone()
            if row is None:
                fallback = stable_id("topic_", title_key(event["title"]))
                if store.conn.execute("SELECT 1 FROM topic WHERE topic_id=?", (fallback,)).fetchone() is None:
                    raise FrozenRerunError(
                        f"V3 发现层未生成话题：{event['event_id']}（标题：{event['title']}）"
                    )
                topic_id = fallback
            else:
                topic_id = row["topic_id"]
            # Bookkeeping timestamps move to the actual rerun time; the output
            # keeps the frozen collected_at/published_at.  Freshness decisions
            # still use as_of through the clock shim.
            store.conn.execute(
                "UPDATE evidence SET last_seen_at=? WHERE evidence_id=?",
                (rerun_iso, evidence_id),
            )
            store.conn.execute(
                "INSERT OR REPLACE INTO channel_observation VALUES(?,?,?,?,?)",
                (channel_id, evidence_id, rerun_iso, 1.0, dump({"frozen_rerun": True})),
            )
            store.conn.execute(
                "UPDATE topic SET eligible=1,last_seen_at=?,priority=MAX(COALESCE(priority,0),5) WHERE topic_id=?",
                (rerun_iso, topic_id),
            )
            store.conn.commit()
            prepared.append(
                PreparedEvent(
                    event=event,
                    evidence_id=evidence_id,
                    topic_id=topic_id,
                    temp_db=target,
                )
            )
        # Re-enable every prepared topic after all per-event scans (each scan
        # starts by marking previous topics ineligible).
        with store.conn:
            for item in prepared:
                store.conn.execute(
                    "UPDATE topic SET eligible=1,last_seen_at=? WHERE topic_id=?",
                    (rerun_iso, item.topic_id),
                )
        for item in prepared:
            work.enqueue(store, topic_id=item.topic_id)
        return PreparedStore(temp_db=target, as_of=as_of, events=prepared)
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Usage / cost accounting
# ---------------------------------------------------------------------------


def _merge_usage(total: dict[str, Any], usage: Any) -> None:
    if not isinstance(usage, dict):
        return
    for key, value in usage.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        total[key] = total.get(key, 0) + value


def is_free_model(model_name: str | None) -> bool:
    """OpenCode Zen free models have no marginal token charge."""
    return bool(model_name and str(model_name).startswith("opencode/"))


def estimate_cost_cny(usage: dict[str, Any], model_name: str | None = None) -> float:
    """Estimate DeepSeek Flash spend from token usage (not a bill).

    Free OpenCode Zen models are reported as ``0.0`` with a note in run.json;
    their token usage is still recorded.
    """
    if is_free_model(model_name):
        return 0.0
    prompt = usage.get("prompt_tokens")
    completion = usage.get("completion_tokens")
    total = usage.get("total_tokens")
    if not isinstance(prompt, (int, float)) or isinstance(prompt, bool):
        prompt = 0
    if not isinstance(completion, (int, float)) or isinstance(completion, bool):
        completion = 0
    if not prompt and not completion and isinstance(total, (int, float)) and not isinstance(total, bool):
        prompt = total
    return round(
        prompt * INPUT_PRICE_YUAN_PER_M / 1_000_000
        + completion * OUTPUT_PRICE_YUAN_PER_M / 1_000_000,
        6,
    )


def collect_usage(
    store, run_id: str, *, min_sequence: int = 0
) -> tuple[dict[str, Any], dict[str, int], int]:
    """Collect token usage and model-call counts from persisted V3 steps."""
    from agent_v3.store import Store  # noqa: F401 - keeps type local

    usage: dict[str, Any] = {}
    stages: dict[str, int] = {}
    calls = 0
    run = store.get_run(run_id) or {}
    for step in run.get("steps", []):
        if int(step.get("sequence") or 0) <= min_sequence:
            continue
        if step.get("kind") not in MODEL_STEP_KINDS:
            continue
        payload = step.get("payload") or {}
        if not isinstance(payload, dict) or "usage" not in payload:
            continue
        calls += 1
        stage = payload.get("stage") or "unknown"
        stages[stage] = stages.get(stage, 0) + 1
        _merge_usage(usage, payload.get("usage"))
    if min_sequence == 0:
        for key, value in (run.get("usage") or {}).items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                usage.setdefault(key, value)
    return usage, stages, calls


class UsageMeter:
    """Track real usage and stop before a call that would clearly exceed budget."""

    def __init__(self, budget_yuan: float, *, model_name: str | None = None):
        self.budget_yuan = float(budget_yuan)
        self.model_name = model_name
        self.free = is_free_model(model_name)
        self.usage: dict[str, Any] = {}
        self.calls = 0
        self.stages: dict[str, int] = {}

    def add(self, stage: str, usage: Any) -> None:
        self.calls += 1
        self.stages[stage] = self.stages.get(stage, 0) + 1
        _merge_usage(self.usage, usage)

    @property
    def cost_cny(self) -> float:
        return estimate_cost_cny(self.usage, self.model_name)

    def guard(self, stage: str, packet: Any, system: str) -> None:
        if self.free:
            return
        if self.cost_cny >= self.budget_yuan:
            raise BudgetExceeded(
                f"预算 ¥{self.budget_yuan:.2f} 已用尽（已估算 ¥{self.cost_cny:.4f}），停止下一次 {stage} 调用"
            )
        # Conservative upper bound: Chinese text is roughly 1 token / 1.5 chars;
        # use 2 chars/token.  Creative tasks have bounded plan/production
        # schemas and normally stay far below the generic 12k output estimate;
        # using 12k for them would block a legitimate near-budget continuation.
        approximate_input = (len(system) + len(json.dumps(packet, ensure_ascii=False))) / 2
        output_estimate = 4_096 if stage.startswith("creative") else 12_000
        worst_case = (
            approximate_input * INPUT_PRICE_YUAN_PER_M / 1_000_000
            + output_estimate * OUTPUT_PRICE_YUAN_PER_M / 1_000_000
        )
        if self.cost_cny + worst_case > self.budget_yuan:
            raise BudgetExceeded(
                f"下一次 {stage} 调用的保守上限 ¥{worst_case:.4f} 会超过预算 "
                f"¥{self.budget_yuan:.2f}（已用 ¥{self.cost_cny:.4f}）"
            )


class BudgetedModel:
    """Thin wrapper around a V3 model that enforces the real-call budget."""

    def __init__(self, inner, meter: UsageMeter):
        self.inner = inner
        self.meter = meter

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def run_task(self, stage, packet, schema, system, *, timeout_seconds=180):
        self.meter.guard(stage, packet, system)
        try:
            response = self.inner.run_task(
                stage, packet, schema, system, timeout_seconds=timeout_seconds
            )
        except Exception as error:
            response = getattr(error, "response", None)
            if isinstance(response, dict):
                self.meter.add(stage, response.get("usage"))
            raise
        if isinstance(response, dict):
            self.meter.add(stage, response.get("usage"))
        return response


# ---------------------------------------------------------------------------
# Real model
# ---------------------------------------------------------------------------


def make_v3_model(store, model_name: str = DEFAULT_MODEL):
    """Build the configured V3 ``GatedModel`` (DeepSeek Flash by default).

    Missing credentials raise :class:`ModelUnavailable`; there is no fake or
    silent fallback.
    """
    try:
        from agent_v3.model import GatedModel
    except Exception as exc:  # pragma: no cover - import failure is environment-specific
        raise ModelUnavailable(f"无法加载 V3 模型层：{type(exc).__name__}: {exc}") from exc
    try:
        return GatedModel(store)
    except Exception as exc:
        message = str(exc) or type(exc).__name__
        raise ModelUnavailable(f"V3 模型不可用（{model_name}）：{message}") from exc


# ---------------------------------------------------------------------------
# Run one frozen event
# ---------------------------------------------------------------------------


@dataclass
class RunEventResult:
    event_id: str
    status: str
    v3_path: Path
    run_id: str | None = None
    model_calls: int = 0
    usage: dict[str, Any] = field(default_factory=dict)
    estimated_cost_cny: float = 0.0
    duration_seconds: float = 0.0
    error: str | None = None
    reason: str | None = None
    skipped: bool = False


def _finish_if_possible(store, run_id: str, status: str, *, result=None, error=None, model=None, usage=None):
    try:
        store.finish(run_id, status, result=result, error=error, model=model, usage=usage or {})
    except Exception:  # noqa: BLE001, S110 - best-effort audit finish, never hide delivery
        pass


def _run_status_ok(status: str) -> bool:
    return status in ("completed", "intelligence_partial")


def run_event(
    prepared: PreparedEvent,
    out_dir: Path,
    *,
    model_factory: Callable[[Any], Any],
    model_name: str,
    budget_yuan: float = DEFAULT_BUDGET_YUAN,
    force: bool = False,
) -> RunEventResult:
    """Run one prepared frozen event through the production V3 delivery chain."""
    from agent_core.store import dump
    from agent_v3 import main_agent, pipeline, research_child, work
    from agent_v3.store import Store

    event = prepared.event
    event_dir = safe_event_dir(out_dir, event["event_id"])
    v3_path = event_dir / "v3.json"
    if v3_path.is_file() and not force:
        try:
            existing = json.loads(v3_path.read_text(encoding="utf-8"))
        except ValueError:
            existing = {}
        if existing.get("delivery_status") in ("completed", "partial"):
            return RunEventResult(
                event_id=event["event_id"],
                status=existing.get("delivery_status", "completed"),
                v3_path=v3_path,
                error=existing.get("error"),
                skipped=True,
            )

    started = time.monotonic()
    run_id = None
    store = Store(str(prepared.temp_db))
    meter = UsageMeter(budget_yuan, model_name=model_name)
    stage_error = None
    blocked_decisions: list[dict[str, Any]] = []
    blocked_reason = None
    try:
        store.conn.execute("UPDATE settings SET value=? WHERE key='model'", (dump(model_name),))
        store.conn.commit()
        model = model_factory(store)
        if model is None:
            raise ModelUnavailable("模型工厂返回空对象")
        model = BudgetedModel(model, meter)
        run_id = store.create_run(f"V3 冻结输入重跑：{event['title']}")
        if not store.acquire(run_id, ttl=3600):
            raise FrozenRerunError("临时 V3 库的运行租约不可用")
        store.conn.execute("UPDATE run SET status='running' WHERE run_id=?", (run_id,))
        store.conn.commit()

        frozen_at = datetime.fromisoformat(event["as_of"])
        with (
            replay_freshness(frozen_at),
            freeze_module_clock("agent_v3.task_packets", frozen_at),
            freeze_module_clock("agent_v3.native_growth", frozen_at),
        ):
            decisions = main_agent.plan(store, run_id, model, prepared.topic_id)
            selected = [
                decision
                for decision in decisions
                if decision.get("action") in ("delegate_research", "analyze")
                and decision.get("route") != "unrelated"
            ]
            if not selected:
                plan_step = store.conn.execute(
                    "SELECT payload FROM step WHERE run_id=? AND kind='main_agent_plan' "
                    "ORDER BY sequence DESC LIMIT 1",
                    (run_id,),
                ).fetchone()
                plan_payload = json.loads(plan_step[0]) if plan_step else {}
                plan_decisions = plan_payload.get("decisions") or []
                if plan_decisions and all(
                    item.get("action") in ("watch", "archive")
                    for item in plan_decisions
                ):
                    raise BusinessDecisionBlocked(plan_decisions)
                reasons = "；".join(
                    f"{d.get('action')}:{d.get('reason', '')[:80]}" for d in decisions
                ) or "主 Agent 未返回决定"
                raise FrozenRerunError(
                    f"V3 主 Agent 未选择研究该冻结事件（{reasons}）"
                )
            for decision in selected:
                research_child.interpret(
                    store,
                    run_id,
                    model,
                    decision["topic_id"],
                    decision,
                )
            work.enqueue(store, topic_id=prepared.topic_id, topic_ids=[prepared.topic_id])
            result = pipeline.process(
                store,
                run_id,
                topic_id=prepared.topic_id,
                model=model,
                selected_topics=[prepared.topic_id],
            )
            status = result.get("status") or "failed"
            usage, stages, calls = collect_usage(store, run_id)
            # Persisted model steps are the source of truth.  The wrapper meter
            # is only a fallback for a call that failed before its step was
            # written; merging both would double-count the same call.
            if not usage and meter.usage:
                usage = dict(meter.usage)
            if not stages and meter.stages:
                stages = dict(meter.stages)
            calls = max(calls, meter.calls, sum(stages.values()))
            _finish_if_possible(
                store,
                run_id,
                status,
                result=result,
                error=result.get("error"),
                model=getattr(model, "model", model_name),
                usage=usage,
            )
            if status == "intelligence_ready":
                # Legitimate V3 watch/archive outcome: intelligence was
                # saved, but no event/creative/material was produced.
                stage_error = None
            elif status not in ("completed", "intelligence_partial", "ai_deferred", "waiting_work"):
                stage_error = result.get("error") or f"V3 返回状态 {status}"
    except BusinessDecisionBlocked as blocked:
        blocked_decisions = blocked.decisions
        blocked_reason = str(blocked)
        stage_error = None
        if run_id:
            _finish_if_possible(
                store,
                run_id,
                "blocked",
                result={"decisions": blocked.decisions, "blocked_by": "business_decision"},
                model=getattr(model, "model", model_name) if "model" in locals() else None,
                usage=dict(meter.usage),
            )
    except ModelUnavailable:
        raise
    except Exception as error:  # noqa: BLE001 - preserve any pipeline failure as audit
        stage_error = f"{type(error).__name__}: {str(error)[:400]}"
        if run_id:
            _finish_if_possible(
                store,
                run_id,
                "failed",
                error=stage_error,
                model=getattr(model, "model", model_name) if "model" in locals() else None,
                usage=dict(meter.usage),
            )
    finally:
        try:
            store.release(run_id) if run_id else None
        except Exception:  # noqa: BLE001, S110 - release is best effort; usage already recorded
            pass
        usage, stages, calls = collect_usage(store, run_id) if run_id else ({}, {}, 0)
        if not usage and meter.usage:
            usage = dict(meter.usage)
        if not stages and meter.stages:
            stages = dict(meter.stages)
        calls = max(calls, meter.calls, sum(stages.values()))
        duration = round(time.monotonic() - started, 2)
        run_row = store.get_run(run_id) if run_id else None
        store.close()

    record = build_v3_record(
        prepared,
        v3_path,
        run_row=run_row,
        usage=usage,
        stages=stages,
        calls=calls,
        duration=duration,
        model_name=model_name,
        error=stage_error or (run_row or {}).get("error"),
    )
    if blocked_decisions:
        record.update(
            {
                "delivery_status": "blocked",
                "blocked_by_business_decision": True,
                "main_decision": blocked_decisions,
                "reason": "V3 主 Agent 判定 watch/archive，未进入研究，因此没有 event/creative/material；"
                "这是 V3 的业务判断，不是入口故障。"
                + (f" 具体理由：{blocked_reason}" if blocked_reason else ""),
                "error": None,
                "run_status": (run_row or {}).get("status") or "blocked",
            }
        )
    write_json(v3_path, record)
    return RunEventResult(
        event_id=event["event_id"],
        status=record["delivery_status"],
        v3_path=v3_path,
        run_id=run_id,
        model_calls=calls,
        usage=usage,
        estimated_cost_cny=estimate_cost_cny(usage, model_name),
        duration_seconds=duration,
        error=record.get("error"),
        reason=record.get("reason"),
    )


def _connect_readonly(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _json_load(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _seconds_between(start: Any, end: Any) -> float | None:
    try:
        first = datetime.fromisoformat(str(start))
        last = datetime.fromisoformat(str(end))
    except (TypeError, ValueError):
        return None
    value = (last - first).total_seconds()
    return round(value, 2) if value >= 0 else None


def build_v3_record(
    prepared: PreparedEvent,
    v3_path: Path,
    *,
    run_row: dict[str, Any] | None,
    usage: dict[str, Any],
    stages: dict[str, int],
    calls: int,
    duration: float,
    model_name: str,
    error: str | None,
) -> dict[str, Any]:
    """Normalize the temp store into the V3 event bundle + G3 envelope."""
    event = prepared.event
    conn = _connect_readonly(prepared.temp_db)
    try:
        event_row = conn.execute(
            "SELECT * FROM event WHERE event_id=("
            "SELECT event_id FROM topic WHERE topic_id=?)",
            (prepared.topic_id,),
        ).fetchone()
        if event_row is None:
            event_row = conn.execute(
                "SELECT e.* FROM event e JOIN event_version v USING(event_id) "
                "WHERE v.run_id=? ORDER BY v.created_at DESC LIMIT 1",
                (run_row["run_id"],) if run_row else ("",),
            ).fetchone()
        assessment = _json_load(event_row["assessment"]) if event_row else None
        creative_row = None
        if event_row:
            creative_row = conn.execute(
                "SELECT * FROM creative WHERE event_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
                (event_row["event_id"],),
            ).fetchone()
        materials = []
        if event_row:
            for row in conn.execute(
                "SELECT * FROM material WHERE event_id=? ORDER BY material_id", (event_row["event_id"],)
            ):
                item = dict(row)
                for key in ("tags", "evidence_ids", "source_versions"):
                    item[key] = _json_load(item.get(key)) or ([] if key != "source_versions" else {})
                item["evidence_review"] = _json_load(item.get("evidence_review"))
                materials.append(item)
        # Intelligence can save standalone expression/source materials even when
        # the business main decides watch.  They are real V3 artifacts but are
        # NOT event/creative deliveries, so keep them in a separate list.
        standalone_materials = []
        if run_row:
            for row in conn.execute(
                "SELECT * FROM material WHERE event_id IS NULL AND run_id=? ORDER BY material_id",
                (run_row["run_id"],),
            ):
                item = dict(row)
                for key in ("tags", "evidence_ids", "source_versions"):
                    item[key] = _json_load(item.get(key)) or ([] if key != "source_versions" else {})
                item["evidence_review"] = _json_load(item.get("evidence_review"))
                standalone_materials.append(item)
        evidence_urls: list[str] = []
        if assessment:
            ids = [eid for eid in assessment.get("evidence_ids", []) if isinstance(eid, str)]
            if ids:
                placeholders = ",".join("?" for _ in ids)
                evidence_urls = [
                    row["url"]
                    for row in conn.execute(
                        f"SELECT url FROM evidence WHERE evidence_id IN ({placeholders})", ids
                    )
                    if row["url"]
                ]
        intelligence_row = conn.execute(
            "SELECT * FROM topic_intelligence WHERE topic_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
            (prepared.topic_id,),
        ).fetchone()
        interpretation_row = conn.execute(
            "SELECT * FROM topic_interpretation WHERE topic_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1",
            (prepared.topic_id,),
        ).fetchone()
    finally:
        conn.close()

    creative = None
    if creative_row:
        creative = _json_load(creative_row["payload"]) or {}
        creative = {
            **creative,
            "creative_id": creative_row["creative_id"],
            "event_id": creative_row["event_id"],
            "run_id": creative_row["run_id"],
            "created_at": creative_row["created_at"],
        }
    intelligence = _json_load(intelligence_row["payload"]) if intelligence_row else None
    interpretation = _json_load(interpretation_row["payload"]) if interpretation_row else None
    run_status = (run_row or {}).get("status")
    reason = None
    run_error = error or (run_row or {}).get("error")
    if event_row is not None and creative is not None:
        delivery_status = "completed"
    elif run_error:
        delivery_status = "failed"
        reason = run_error
    elif event_row is not None:
        delivery_status = "partial"
        reason = "V3 保存了事件与评估，但未生成创意（机会判断 watch/archive 或创意未完成）。"
    elif intelligence or interpretation:
        delivery_status = "partial"
        reason = "V3 已完成研究/情报，但机会判断为 watch/archive，未生成 event/creative/material。"
    else:
        delivery_status = "failed"
        reason = "V3 未产出任何交付记录。"
    latency = _seconds_between((run_row or {}).get("created_at"), (run_row or {}).get("finished_at"))
    if latency is None:
        latency = duration
    title = event_row["title"] if event_row else event["title"]
    return {
        "schema": SCHEMA,
        "generated_at": _now(),
        "delivery_status": delivery_status,
        "event_id": event_row["event_id"] if event_row else event["event_id"],
        "title": title,
        "url": evidence_urls[0] if evidence_urls else event["url"],
        "published_at": event["published_at"],
        "event": (
            {
                "event_id": event_row["event_id"],
                "title": event_row["title"],
                "url": evidence_urls[0] if evidence_urls else event["url"],
                "published_at": event["published_at"],
                "verdict": event_row["verdict"],
                "created_at": event_row["created_at"],
                "updated_at": event_row["updated_at"],
            }
            if event_row
            else None
        ),
        "assessment": assessment,
        "creative": creative,
        "material": materials,
        "materials": materials,
        "standalone_materials": standalone_materials,
        "intelligence": intelligence,
        "interpretation": interpretation,
        "evidence_urls": evidence_urls,
        "run_id": (run_row or {}).get("run_id"),
        "run_status": run_status,
        "run_usage": usage,
        "model_calls": calls,
        "model_call_stages": stages,
        "estimated_cost_cny": estimate_cost_cny(usage, model_name),
        "cost_basis": (
            "OpenCode Zen 免费模型：token 用量保留，边际金额按 0 记"
            if is_free_model(model_name)
            else "按 DeepSeek Flash 高峰未缓存输入 2 元/百万、输出 8 元/百万估算，不是账单"
        ),
        "latency_seconds": latency,
        "model": (run_row or {}).get("model") or model_name,
        "error": error or (run_row or {}).get("error"),
        "reason": reason,
        "input": {
            "event_id": event["event_id"],
            "title": event["title"],
            "url": event["url"],
            "published_at": event["published_at"],
            "collected_at": event["collected_at"],
            "as_of": event["as_of"],
            "body_chars": len(event["body"]),
        },
        "replay": {
            "as_of": event["as_of"],
            "method": "frozen collection clock for freshness.assess and prompt current_time",
            "note": "实际写库时间仍是重跑时间；采集/发布日期保留冻结值，未回填历史成果。",
        },
        "source": "v3 frozen rerun via production main_agent -> research_child -> pipeline",
    }


# ---------------------------------------------------------------------------
# Continue an existing frozen run to its delivery stage
# ---------------------------------------------------------------------------


@dataclass
class ContinueResult:
    event_id: str
    status: str
    v3_path: Path
    run_id: str | None
    calls: int = 0
    usage: dict[str, Any] = field(default_factory=dict)
    cost_cny: float = 0.0
    total_cost_cny: float = 0.0
    duration_seconds: float = 0.0
    error: str | None = None
    reason: str | None = None
    blocked: bool = False


def prepared_from_output(out_dir: str | Path, event: dict[str, Any]) -> PreparedEvent:
    """Re-open the temp store written by an earlier run of one frozen event."""
    out_path = Path(out_dir)
    event_dir = safe_event_dir(out_path, event["event_id"])
    temp_db = event_dir / "tmp" / "v3-agent.sqlite3"
    if not temp_db.is_file():
        raise FrozenRerunError(f"没有可继续的临时 V3 库：{temp_db}")
    conn = _connect_readonly(temp_db)
    try:
        row = conn.execute("SELECT topic_id FROM topic ORDER BY first_seen_at LIMIT 1").fetchone()
        if row is None:
            raise FrozenRerunError(f"临时 V3 库没有 topic：{temp_db}")
        topic_id = row["topic_id"]
    finally:
        conn.close()
    return PreparedEvent(event=event, evidence_id="", topic_id=topic_id, temp_db=temp_db)


def _write_continue_record(event_dir: Path, payload: dict[str, Any]) -> Path:
    target = event_dir / "continue.json"
    write_json(target, payload)
    return target


def update_run_json_continuation(
    out_dir: str | Path,
    result: ContinueResult,
    *,
    model_name: str = DEFAULT_MODEL,
) -> None:
    """Reflect a continuation attempt in the root ``run.json``.

    A successful continuation upgrades the event from partial/failed to
    completed and adds only the incremental calls/cost; a blocked attempt is
    recorded in ``continuation_checks`` without changing delivery counts.
    """
    path = Path(out_dir) / "run.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            data = {}
    else:
        data = {"schema": RUN_SCHEMA, "events": []}
    events = data.setdefault("events", [])
    entry = next(
        (item for item in events if item.get("event_id") == result.event_id), None
    )
    if result.status == "completed":
        if entry is None:
            entry = {
                "event_id": result.event_id,
                "v3_json": str(result.v3_path),
                "skipped": False,
            }
            events.append(entry)
        entry.update(
            status="completed",
            error=result.error,
            reason=result.reason,
            v3_json=str(result.v3_path),
        )
        entry["model_calls"] = (entry.get("model_calls") or 0) + result.calls
        usage = dict(entry.get("usage") or {})
        _merge_usage(usage, result.usage)
        entry["usage"] = usage
        entry["estimated_cost_cny"] = round(
            (entry.get("estimated_cost_cny") or 0.0) + result.cost_cny, 6
        )
        entry["duration_seconds"] = round(
            (entry.get("duration_seconds") or 0.0) + result.duration_seconds, 2
        )
        entry["continuation"] = {
            "model": model_name,
            "model_calls": result.calls,
            "usage": result.usage,
            "estimated_cost_cny": result.cost_cny,
        }
    else:
        checks = data.setdefault("continuation_checks", [])
        checks = [item for item in checks if item.get("event_id") != result.event_id]
        checks.append(
            {
                "event_id": result.event_id,
                "status": result.status,
                "blocked": result.blocked,
                "model_calls": result.calls,
                "estimated_cost_cny": result.cost_cny,
                "error": result.error,
                "reason": result.reason,
            }
        )
        data["continuation_checks"] = checks
    summary = data.setdefault("summary", {})
    summary["total"] = len(events)
    summary["completed"] = sum(item.get("status") == "completed" for item in events)
    summary["partial"] = sum(
        item.get("status") in ("partial", "prepared") for item in events
    )
    summary["failed"] = sum(item.get("status") == "failed" for item in events)
    summary["blocked"] = sum(item.get("status") == "blocked" for item in events)
    summary["skipped"] = sum(bool(item.get("skipped")) for item in events)
    summary["model_calls"] = sum(item.get("model_calls") or 0 for item in events)
    usage: dict[str, Any] = {}
    for item in events:
        _merge_usage(usage, item.get("usage"))
    summary["usage"] = usage
    summary["estimated_cost_cny"] = round(
        sum(item.get("estimated_cost_cny") or 0.0 for item in events), 6
    )
    summary["duration_seconds"] = round(
        sum(item.get("duration_seconds") or 0.0 for item in events), 2
    )
    budget = data.get("budget_yuan") or DEFAULT_BUDGET_YUAN
    summary["budget_status"] = (
        "within" if summary["estimated_cost_cny"] <= budget else "exceeded"
    )
    data["generated_at"] = _now()
    write_json(path, data)


def continue_delivery(
    prepared: PreparedEvent,
    out_dir: str | Path,
    *,
    model_factory: Callable[[Any], Any],
    model_name: str = DEFAULT_MODEL,
    budget_yuan: float = DEFAULT_BUDGET_YUAN,
    force: bool = False,
    reasoning_effort: str | None = None,
) -> ContinueResult:
    """Advance an existing run from intelligence to creative delivery.

    This never re-runs ``main_agent.plan`` or ``research_child.interpret``.  It
    resumes an existing deferred/pending intelligence or creative ``work_item``
    through ``pipeline.process`` (for example after an output-length failure).
    If V3's business main decided ``watch``/``archive`` and no work exists, the
    result is ``blocked_by_business_decision`` — no model call is made and no
    delivery is fabricated.
    """
    from agent_v3 import pipeline, work
    from agent_v3.store import Store

    event = prepared.event
    event_dir = safe_event_dir(Path(out_dir), event["event_id"])
    v3_path = event_dir / "v3.json"
    old_v3: dict[str, Any] = {}
    if v3_path.is_file():
        try:
            old_v3 = json.loads(v3_path.read_text(encoding="utf-8"))
        except ValueError:
            old_v3 = {}
    if old_v3.get("delivery_status") == "completed" and not force:
        return ContinueResult(
            event_id=event["event_id"],
            status="completed",
            v3_path=v3_path,
            run_id=old_v3.get("run_id"),
            total_cost_cny=old_v3.get("estimated_cost_cny") or 0.0,
            reason="已有完成交付；未重复调用模型。",
        )

    store = Store(str(prepared.temp_db))
    run_id = None
    baseline = 0
    started = time.monotonic()
    try:
        if reasoning_effort:
            store.conn.execute(
                "INSERT OR REPLACE INTO settings VALUES('deepseek_reasoning_effort',?)",
                (json.dumps(reasoning_effort),),
            )
            store.conn.commit()
        run_row = store.conn.execute(
            "SELECT * FROM run ORDER BY created_at DESC LIMIT 1"
        ).fetchone()
        if run_row is None:
            raise FrozenRerunError("临时 V3 库没有可继续的 run")
        run_id = run_row["run_id"]
        topic_row = store.conn.execute(
            "SELECT * FROM topic WHERE topic_id=?", (prepared.topic_id,)
        ).fetchone()
        if topic_row is None:
            raise FrozenRerunError("临时 V3 库没有已准备的话题")
        old_usage, old_stages, old_calls = collect_usage(store, run_id)
        baseline = store.conn.execute(
            "SELECT COALESCE(MAX(sequence),0) FROM step WHERE run_id=?", (run_id,)
        ).fetchone()[0]

        # Idempotent: this only creates a creative item if V3's saved
        # intelligence decision is opportunity and the risk policy allows it.
        work.enqueue(store, topic_id=prepared.topic_id)
        intelligence_job = store.conn.execute(
            "SELECT * FROM work_item WHERE stage='intelligence' AND topic_id=? "
            "AND status IN ('pending','deferred','running') "
            "ORDER BY created_at DESC LIMIT 1",
            (prepared.topic_id,),
        ).fetchone()
        creative_job = store.conn.execute(
            "SELECT * FROM work_item WHERE stage='creative' AND topic_id=? "
            "ORDER BY created_at DESC LIMIT 1",
            (prepared.topic_id,),
        ).fetchone()
        job = intelligence_job or creative_job
        if job is None:
            record = store.intelligence(
                prepared.topic_id, topic_row["fingerprint"]
            ) or {}
            payload = record.get("payload") or {}
            decision = ((payload.get("opportunity") or {}).get("decision")) or "missing"
            reason = (
                f"V3 机会判断为 {decision}，没有 creative work_item；"
                "重调 pipeline.process 也只会返回 no_pending_work。"
                if decision != "opportunity"
                else "机会判断为 opportunity，但 work.enqueue 未生成可领取的任务。"
            )
            status = (
                "blocked_by_business_decision"
                if decision != "opportunity"
                else "blocked_by_work_gate"
            )
            _write_continue_record(
                event_dir,
                {
                    "schema": "v3-frozen-continue-v0.1",
                    "event_id": event["event_id"],
                    "status": status,
                    "blocked": True,
                    "run_id": run_id,
                    "opportunity_decision": decision,
                    "reason": reason,
                    "model_calls": 0,
                    "usage": {},
                    "estimated_cost_cny": 0.0,
                    "error": None,
                },
            )
            return ContinueResult(
                event_id=event["event_id"],
                status=status,
                v3_path=v3_path,
                run_id=run_id,
                reason=reason,
                blocked=True,
            )
        if job["status"] == "held_risk":
            reason = f"{job['stage']} 任务被风险策略挂起：" + (job["error"] or "")
            _write_continue_record(
                event_dir,
                {
                    "schema": "v3-frozen-continue-v0.1",
                    "event_id": event["event_id"],
                    "status": "blocked_by_risk",
                    "blocked": True,
                    "run_id": run_id,
                    "reason": reason,
                    "model_calls": 0,
                    "usage": {},
                    "estimated_cost_cny": 0.0,
                    "error": None,
                },
            )
            return ContinueResult(
                event_id=event["event_id"],
                status="blocked_by_risk",
                v3_path=v3_path,
                run_id=run_id,
                reason=reason,
                blocked=True,
            )
        if job["stage"] == "creative" and job["status"] == "succeeded" and not (
            old_v3.get("creative") and old_v3.get("event")
        ):
            reason = "creative 任务已标记成功但临时库没有对应 event/creative，状态不一致。"
            return ContinueResult(
                event_id=event["event_id"],
                status="blocked_by_inconsistent_state",
                v3_path=v3_path,
                run_id=run_id,
                reason=reason,
                error=reason,
                blocked=True,
            )

        # A deferred intelligence/creative job is a maintenance resume; this is
        # the same explicit retry path V3 uses for assigned work.
        with store.conn:
            store.conn.execute(
                "UPDATE work_item SET retry_at=NULL WHERE job_id=?",
                (job["job_id"],),
            )
            store.conn.execute(
                "UPDATE run SET status='running',finished_at=NULL,error=NULL WHERE run_id=?",
                (run_id,),
            )
        # The previous run completed and released its lease with expires_at<=now.
        # RuntimeStore.acquire() treats an expired same-owner lease as failure,
        # so clear only a demonstrably expired/stale lease before resuming.
        if store.active_owner() is not None:
            raise FrozenRerunError("已有运行持有有效租约，不能继续交付")
        with store.conn:
            store.conn.execute("DELETE FROM worker_lease WHERE name='research'")
            store.conn.execute("DELETE FROM worker_fence WHERE name='research'")
        if not store.acquire(run_id, ttl=3600):
            raise FrozenRerunError("继续交付时运行租约不可用")
        try:
            model = model_factory(store)
            if model is None:
                raise ModelUnavailable("模型工厂返回空对象")
        except ModelUnavailable as error:
            message = str(error)
            _write_continue_record(
                event_dir,
                {
                    "schema": "v3-frozen-continue-v0.1",
                    "event_id": event["event_id"],
                    "status": "failed",
                    "run_id": run_id,
                    "model": model_name,
                    "model_calls": 0,
                    "usage": {},
                    "estimated_cost_cny": 0.0,
                    "error": message,
                    "reason": message,
                },
            )
            return ContinueResult(
                event_id=event["event_id"],
                status="failed",
                v3_path=v3_path,
                run_id=run_id,
                error=message,
            )
        meter = UsageMeter(budget_yuan, model_name=model_name)
        model = BudgetedModel(model, meter)
        try:
            frozen_at = datetime.fromisoformat(event["as_of"])
            with (
                replay_freshness(frozen_at),
                freeze_module_clock("agent_v3.task_packets", frozen_at),
                freeze_module_clock("agent_v3.native_growth", frozen_at),
            ):
                result = pipeline.process(
                    store,
                    run_id,
                    topic_id=prepared.topic_id,
                    model=model,
                    selected_topics=[prepared.topic_id],
                )
            status = result.get("status") or "failed"
            delta_usage, delta_stages, delta_calls = collect_usage(
                store, run_id, min_sequence=baseline
            )
            if not delta_usage and meter.usage:
                delta_usage = dict(meter.usage)
            if not delta_stages and meter.stages:
                delta_stages = dict(meter.stages)
            delta_calls = max(delta_calls, meter.calls, sum(delta_stages.values()))
            total_usage = dict(old_usage)
            _merge_usage(total_usage, delta_usage)
            total_stages = dict(old_stages)
            for stage, count in delta_stages.items():
                total_stages[stage] = total_stages.get(stage, 0) + count
            total_calls = old_calls + delta_calls
            current = store.get_run(run_id) or {}
            _finish_if_possible(
                store,
                run_id,
                status,
                result=result,
                error=result.get("error"),
                model=getattr(model, "model", model_name),
                usage=total_usage,
            )
            current = store.get_run(run_id) or current
            delta_cost = estimate_cost_cny(delta_usage, model_name)
            total_cost = estimate_cost_cny(total_usage, model_name)
            record = build_v3_record(
                prepared,
                v3_path,
                run_row=current,
                usage=total_usage,
                stages=total_stages,
                calls=total_calls,
                duration=round(time.monotonic() - started, 2),
                model_name=model_name,
                error=None,
            )
            record["continuation"] = {
                "schema": "v3-frozen-continue-v0.1",
                "run_id": run_id,
                "model": model_name,
                "model_calls": delta_calls,
                "usage": delta_usage,
                "estimated_cost_cny": delta_cost,
                "total_calls": total_calls,
                "total_estimated_cost_cny": total_cost,
                "status": status,
                "note": "只消费已有 creative work_item，未重跑 main_plan/interpretation/intelligence。",
            }
            write_json(v3_path, record)
            _write_continue_record(event_dir, record["continuation"])
            return ContinueResult(
                event_id=event["event_id"],
                status=record["delivery_status"],
                v3_path=v3_path,
                run_id=run_id,
                calls=delta_calls,
                usage=delta_usage,
                cost_cny=delta_cost,
                total_cost_cny=total_cost,
                duration_seconds=round(time.monotonic() - started, 2),
                error=record.get("error"),
                reason=record.get("reason"),
            )
        except Exception as error:  # noqa: BLE001 - preserve continuation failure
            message = f"{type(error).__name__}: {str(error)[:400]}"
            delta_usage, delta_stages, delta_calls = collect_usage(
                store, run_id, min_sequence=baseline
            )
            if not delta_usage and meter.usage:
                delta_usage = dict(meter.usage)
            if not delta_stages and meter.stages:
                delta_stages = dict(meter.stages)
            delta_calls = max(delta_calls, meter.calls, sum(delta_stages.values()))
            _finish_if_possible(
                store,
                run_id,
                "failed",
                error=message,
                model=getattr(model, "model", model_name),
                usage=delta_usage,
            )
            _write_continue_record(
                event_dir,
                {
                    "schema": "v3-frozen-continue-v0.1",
                    "event_id": event["event_id"],
                    "status": "failed",
                    "run_id": run_id,
                    "model": model_name,
                    "model_calls": delta_calls,
                    "usage": delta_usage,
                    "estimated_cost_cny": estimate_cost_cny(delta_usage, model_name),
                    "error": message,
                    "reason": message,
                },
            )
            return ContinueResult(
                event_id=event["event_id"],
                status="failed",
                v3_path=v3_path,
                run_id=run_id,
                calls=delta_calls,
                usage=delta_usage,
                cost_cny=estimate_cost_cny(delta_usage, model_name),
                duration_seconds=round(time.monotonic() - started, 2),
                error=message,
            )
    finally:
        if run_id:
            try:
                store.release(run_id)
            except Exception:  # noqa: BLE001, S110 - best effort
                pass
        store.close()


# ---------------------------------------------------------------------------
# Read-only V3 delivery replay (explicitly NOT a rerun)
# ---------------------------------------------------------------------------


def export_replay(
    production_db: str | Path,
    event_id: str,
    out_path: str | Path,
) -> dict[str, Any]:
    """Export a saved V3 production delivery, read-only and clearly labelled.

    This is a **delivery replay**, not a frozen-input rerun.  It exists so a
    V3/V4 field comparison remains possible when the rerun cannot produce a
    creative within budget.  The production database is opened with
    ``mode=ro`` and is never written.
    """
    source = _resolved(production_db)
    if not source.is_file():
        raise FrozenRerunError(f"生产 V3 数据库不存在：{source}")
    conn = _connect_readonly(source)
    try:
        row = conn.execute(
            "SELECT event_id,title,created_at,updated_at,verdict,assessment FROM event WHERE event_id=?",
            (event_id,),
        ).fetchone()
        if row is None:
            raise FrozenRerunError(f"生产 V3 中不存在 event：{event_id}")
        assessment = _json_load(row["assessment"]) or {}
        creative_rows = conn.execute(
            "SELECT * FROM creative WHERE event_id=? ORDER BY created_at,rowid", (event_id,)
        ).fetchall()
        creative_row = creative_rows[-1] if creative_rows else None
        material_rows = conn.execute(
            "SELECT * FROM material WHERE event_id=? ORDER BY material_id", (event_id,)
        ).fetchall()
        evidence_ids = [
            value for value in assessment.get("evidence_ids", []) if isinstance(value, str)
        ]
        evidence_urls: list[str] = []
        if evidence_ids:
            placeholders = ",".join("?" for _ in evidence_ids)
            evidence_urls = [
                item["url"]
                for item in conn.execute(
                    f"SELECT url FROM evidence WHERE evidence_id IN ({placeholders})",
                    evidence_ids,
                )
                if item["url"]
            ]
        run_ids = sorted({item["run_id"] for item in creative_rows if item["run_id"]})
        run_usage: dict[str, Any] = {}
        durations: list[float] = []
        model_calls = 0
        for run_id in run_ids:
            run = conn.execute(
                "SELECT run_id,created_at,finished_at,model,usage FROM run WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if run is None:
                continue
            run_usage[run_id] = _json_load(run["usage"]) or {}
            duration = _seconds_between(run["created_at"], run["finished_at"])
            if duration is not None:
                durations.append(duration)
            model_calls += conn.execute(
                "SELECT COUNT(*) FROM step WHERE run_id=? AND kind IN "
                "('model_task','opencode_task','intelligence_model','research_plan_model','event_relation_model','model')",
                (run_id,),
            ).fetchone()[0]
    finally:
        conn.close()
    materials = []
    for material in material_rows:
        item = dict(material)
        for key in ("tags", "evidence_ids", "source_versions"):
            item[key] = _json_load(item.get(key)) or ([] if key != "source_versions" else {})
        item["evidence_review"] = _json_load(item.get("evidence_review"))
        materials.append(item)
    creative = None
    if creative_row:
        creative = _json_load(creative_row["payload"]) or {}
        creative = {
            **creative,
            "creative_id": creative_row["creative_id"],
            "event_id": creative_row["event_id"],
            "run_id": creative_row["run_id"],
            "created_at": creative_row["created_at"],
        }
    total_usage: dict[str, Any] = {}
    for usage in run_usage.values():
        _merge_usage(total_usage, usage)
    record = {
        "schema": SCHEMA,
        "generated_at": _now(),
        "delivery_status": "replay_only",
        "event_id": row["event_id"],
        "title": row["title"],
        "url": evidence_urls[0] if evidence_urls else None,
        # V3's event table has no original-publication column; the compare tool
        # uses event.created_at as the production-record timestamp proxy.
        "published_at": row["created_at"],
        "event": {
            "event_id": row["event_id"],
            "title": row["title"],
            "url": evidence_urls[0] if evidence_urls else None,
            "published_at": row["created_at"],
            "verdict": row["verdict"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        },
        "assessment": assessment,
        "creative": creative,
        "material": materials,
        "materials": materials,
        "intelligence": None,
        "interpretation": None,
        "evidence_urls": evidence_urls,
        "run_id": creative_row["run_id"] if creative_row else None,
        "run_status": "replay_only",
        "run_usage": run_usage,
        "model_calls": model_calls,
        "estimated_cost_cny": estimate_cost_cny(total_usage, "deepseek-flash"),
        "cost_basis": "历史 V3 生产 run 的 token 用量按 DeepSeek Flash 现价估算，不是历史账单",
        "latency_seconds": max(durations) if durations else None,
        "model": None,
        "error": None,
        "input": {
            "event_id": row["event_id"],
            "title": row["title"],
            "url": evidence_urls[0] if evidence_urls else None,
            "published_at": None,
        },
        "replay": {
            "is_rerun": False,
            "kind": "v3_production_delivery_replay",
            "source_db": str(source),
            "note": "只读导出已保存的 V3 生产交付；不是冻结输入重跑，不证明 V3 能在当前模型下重跑出交付。",
        },
        "source": "V3 production delivery replay (read-only; not a rerun)",
    }
    target = Path(out_path)
    write_json(target, record)
    return record


# ---------------------------------------------------------------------------
# Top-level run
# ---------------------------------------------------------------------------


def select_events(manifest: dict[str, Any], event_ids: Sequence[str] | None) -> list[dict[str, Any]]:
    events = manifest["events"]
    if not event_ids:
        return events
    wanted = set(event_ids)
    selected = [event for event in events if event["event_id"] in wanted]
    missing = wanted - {event["event_id"] for event in selected}
    if missing:
        raise ManifestError(f"清单中没有这些 event_id：{', '.join(sorted(missing))}")
    return selected


def run(
    manifest_path: str | Path,
    out_dir: str | Path = DEFAULT_OUT,
    *,
    event_ids: Sequence[str] | None = None,
    model_factory: Callable[[Any], Any] | None = None,
    model_name: str = DEFAULT_MODEL,
    budget_yuan: float = DEFAULT_BUDGET_YUAN,
    force: bool = False,
    prepare_only: bool = False,
    production_db: Path = PRODUCTION_DB,
    temp_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Run the frozen manifest and return the ``run.json`` payload."""
    manifest = load_manifest(manifest_path)
    events = select_events(manifest, event_ids)
    out_path = assert_safe_output_dir(out_dir, production_db=production_db)
    out_path.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    before = file_snapshot(_resolved(production_db))

    results: list[RunEventResult] = []
    for event in events:
        event_dir = safe_event_dir(out_path, event["event_id"])
        existing_v3 = event_dir / "v3.json"
        if not prepare_only and not force and existing_v3.is_file():
            try:
                existing = json.loads(existing_v3.read_text(encoding="utf-8"))
            except ValueError:
                existing = {}
            if existing.get("delivery_status") in ("completed", "partial"):
                # Skip before rebuilding the temp store: a repeated run must
                # not destroy the audit DB of the completed/partial invocation.
                results.append(
                    RunEventResult(
                        event_id=event["event_id"],
                        status=existing["delivery_status"],
                        v3_path=existing_v3,
                        run_id=existing.get("run_id"),
                        error=existing.get("error"),
                        reason=existing.get("reason"),
                        skipped=True,
                    )
                )
                continue
        temp_db = (
            assert_safe_store_path(Path(temp_dir) / f"{event['event_id']}.sqlite3", production_db=production_db)
            if temp_dir
            else assert_safe_store_path(
                event_dir / "tmp" / "v3-agent.sqlite3", production_db=production_db
            )
        )
        try:
            prepared_store = prepare_store(
                temp_db,
                [event],
                model_name=model_name,
                production_db=production_db,
            )
            prepared = prepared_store.events[0]
            if prepare_only:
                results.append(
                    RunEventResult(
                        event_id=event["event_id"],
                        status="prepared",
                        v3_path=event_dir / "v3.json",
                    )
                )
                continue
            factory = model_factory or (lambda store: make_v3_model(store, model_name))
            results.append(
                run_event(
                    prepared,
                    out_path,
                    model_factory=factory,
                    model_name=model_name,
                    budget_yuan=budget_yuan,
                    force=force,
                )
            )
        except ModelUnavailable as error:
            v3_path = event_dir / "v3.json"
            build_failure_record(v3_path, event, str(error), model_name)
            results.append(
                RunEventResult(
                    event_id=event["event_id"],
                    status="failed",
                    v3_path=v3_path,
                    error=str(error),
                )
            )
        except Exception as error:  # noqa: BLE001 - write failure record, never fake delivery
            v3_path = event_dir / "v3.json"
            message = f"{type(error).__name__}: {str(error)[:400]}"
            build_failure_record(v3_path, event, message, model_name)
            results.append(
                RunEventResult(
                    event_id=event["event_id"],
                    status="failed",
                    v3_path=v3_path,
                    error=message,
                )
            )

    after = file_snapshot(_resolved(production_db))
    elapsed = round(time.monotonic() - started, 2)
    completed = sum(r.status == "completed" for r in results)
    partial = sum(r.status in ("partial", "prepared") for r in results)
    failed = sum(r.status == "failed" for r in results)
    blocked = sum(r.status == "blocked" for r in results)
    skipped = sum(r.skipped for r in results)
    total_usage: dict[str, Any] = {}
    total_calls = 0
    for result in results:
        _merge_usage(total_usage, result.usage)
        total_calls += result.model_calls
    payload = {
        "schema": RUN_SCHEMA,
        "generated_at": _now(),
        "manifest": str(Path(manifest_path).resolve()),
        "out_dir": str(out_path),
        "model": model_name,
        "budget_yuan": budget_yuan,
        "pricing": (
            "free (OpenCode Zen, no marginal token charge)"
            if is_free_model(model_name)
            else "deepseek_estimate"
        ),
        "prepare_only": prepare_only,
        "production_db": {
            "path": str(_resolved(production_db)),
            "opened": False,
            "before": before,
            "after": after,
            "untouched": before == after,
        },
        "summary": {
            "total": len(results),
            "completed": completed,
            "partial": partial,
            "failed": failed,
            "blocked": blocked,
            "skipped": skipped,
            "model_calls": total_calls,
            "usage": total_usage,
            "estimated_cost_cny": estimate_cost_cny(total_usage, model_name),
            "budget_status": (
                "within"
                if is_free_model(model_name) or estimate_cost_cny(total_usage, model_name) <= budget_yuan
                else "exceeded"
            ),
            "duration_seconds": elapsed,
        },
        "events": [
            {
                "event_id": result.event_id,
                "status": result.status,
                "skipped": result.skipped,
                "v3_json": str(result.v3_path),
                "run_id": result.run_id,
                "model_calls": result.model_calls,
                "usage": result.usage,
                "estimated_cost_cny": result.estimated_cost_cny,
                "duration_seconds": result.duration_seconds,
                "error": result.error,
                "reason": result.reason,
            }
            for result in results
        ],
        "failure_reason": "；".join(
            dict.fromkeys(
                value for result in results for value in (result.error, result.reason) if value
            )
        ) or None,
        "boundary": (
            "只写临时 V3 库与 --out；不写 data/v3/agent.sqlite3；"
            "失败保留错误，不伪造 event/creative/material。"
        ),
    }
    write_json(out_path / "run.json", payload)
    return payload


def build_failure_record(
    v3_path: Path,
    event: dict[str, Any],
    error: str,
    model_name: str,
) -> None:
    """Write an explicit failure record; never fill fake delivery fields."""
    write_json(
        v3_path,
        {
            "schema": SCHEMA,
            "generated_at": _now(),
            "delivery_status": "failed",
            "event_id": event["event_id"],
            "title": event["title"],
            "url": event["url"],
            "published_at": event["published_at"],
            "event": None,
            "assessment": None,
            "creative": None,
            "material": [],
            "materials": [],
            "intelligence": None,
            "interpretation": None,
            "evidence_urls": [],
            "run_id": None,
            "run_status": None,
            "run_usage": {},
            "model_calls": 0,
            "estimated_cost_cny": 0.0,
            "latency_seconds": None,
            "model": model_name,
            "error": error,
            "reason": "模型不可用或运行异常；未产出任何 V3 交付。",
            "input": {
                "event_id": event["event_id"],
                "title": event["title"],
                "url": event["url"],
                "published_at": event["published_at"],
                "collected_at": event["collected_at"],
                "as_of": event["as_of"],
                "body_chars": len(event["body"]),
            },
            "replay": {
                "as_of": event["as_of"],
                "method": "not executed",
                "note": "模型/研究/交付未完成；本记录不是 V3 交付。",
            },
        },
    )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="V3 冻结输入重跑入口（V4.0 G3）：只写临时库，输出 v3.json/run.json"
    )
    parser.add_argument("--manifest", default=None, help="冻结清单 JSON（event_id/title/url/published_at/body）")
    parser.add_argument("--replay-event", default=None, help="只读导出已保存的生产 V3 交付（不是重跑）")
    parser.add_argument("--continue-run", default=None, help="继续已有临时库到 creative 交付（不重跑研究）")
    parser.add_argument("--out", default=str(DEFAULT_OUT), help="输出目录")
    parser.add_argument("--event", action="append", default=None, help="只跑指定 event_id，可重复")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="V3 模型设置（默认 deepseek-flash）")
    parser.add_argument("--budget-yuan", type=float, default=DEFAULT_BUDGET_YUAN, help="真实调用预算（元）")
    parser.add_argument("--force", action="store_true", help="已有完成记录时仍重跑")
    parser.add_argument("--prepare-only", action="store_true", help="只校验清单并建临时库，不调用模型")
    parser.add_argument("--production-db", default=str(PRODUCTION_DB), help="生产库路径（仅用于只读边界检查）")
    parser.add_argument("--temp-dir", default=None, help="临时库目录（默认 <out>/<event>/tmp）")
    parser.add_argument(
        "--reasoning-effort",
        default=None,
        choices=("none", "low", "high", "max", "default"),
        help="继续交付时临时设置 DeepSeek 推理强度（默认沿用临时库设置）",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.continue_run:
        if not args.manifest:
            print("--continue-run 需要 --manifest", file=sys.stderr)
            return 2
        try:
            manifest = load_manifest(args.manifest)
            event = select_events(manifest, [args.continue_run])[0]
            prepared = prepared_from_output(args.out, event)
            result = continue_delivery(
                prepared,
                args.out,
                model_factory=lambda store: make_v3_model(store, args.model),
                model_name=args.model,
                budget_yuan=args.budget_yuan,
                force=args.force,
                reasoning_effort=args.reasoning_effort,
            )
            try:
                update_run_json_continuation(args.out, result, model_name=args.model)
            except OSError:
                pass
            print(
                json.dumps(
                    {
                        "schema": "v3-frozen-continue-v0.1",
                        "event_id": result.event_id,
                        "status": result.status,
                        "blocked": result.blocked,
                        "v3_json": str(result.v3_path),
                        "run_id": result.run_id,
                        "model_calls": result.calls,
                        "usage": result.usage,
                        "estimated_cost_cny": result.cost_cny,
                        "total_cost_cny": result.total_cost_cny,
                        "duration_seconds": result.duration_seconds,
                        "error": result.error,
                        "reason": result.reason,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            if result.status == "completed":
                return 0
            if result.blocked or result.status == "partial":
                return 2
            return 1
        except (FrozenRerunError, OSError, ValueError) as error:
            print(f"V3 继续交付失败：{type(error).__name__}: {error}", file=sys.stderr)
            return 1
    if args.replay_event:
        try:
            out_dir = assert_safe_output_dir(args.out, production_db=Path(args.production_db))
            target = out_dir / "replay" / args.replay_event / "v3.json"
            record = export_replay(Path(args.production_db), args.replay_event, target)
            print(json.dumps(record, ensure_ascii=False, indent=2))
            return 0
        except (FrozenRerunError, OSError, ValueError) as error:
            print(f"V3 delivery replay 失败：{type(error).__name__}: {error}", file=sys.stderr)
            return 1
    if not args.manifest:
        print("缺少 --manifest（或使用 --replay-event）", file=sys.stderr)
        return 2
    try:
        payload = run(
            args.manifest,
            args.out,
            event_ids=args.event,
            model_name=args.model,
            budget_yuan=args.budget_yuan,
            force=args.force,
            prepare_only=args.prepare_only,
            production_db=Path(args.production_db),
            temp_dir=args.temp_dir,
        )
    except (FrozenRerunError, OSError, ValueError) as error:
        print(f"V3 冻结重跑失败：{type(error).__name__}: {error}", file=sys.stderr)
        return 1
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    summary = payload["summary"]
    if payload.get("prepare_only"):
        return 0
    if summary["failed"] or summary.get("blocked"):
        return 1
    if summary["partial"]:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
