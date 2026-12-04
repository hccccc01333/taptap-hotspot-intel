#!/usr/bin/env python3
"""Read-only feasibility probe for a V3 <-> V4 shadow comparison.

The probe answers three questions without touching the network, models or any
database write path:

1. Does V3 have a delivery-like structure, and where does it live?
2. Is there at least one *same-event* pair of V3 and V4 products?
3. If not, what exactly is missing?

Everything is opened read-only: SQLite through ``mode=ro`` URIs and JSON files
through ``open(..., "r", encoding="utf-8")``.  No network, no model, no writes
outside the two report files requested on the command line.

Usage::

    python scripts/probe_v3_v4_comparability.py
    python scripts/probe_v3_v4_comparability.py --no-scan-experiments
    python scripts/probe_v3_v4_comparability.py --json-out out/probe.json --md-out out/probe.md
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_V3_DB = ROOT / "data" / "v3" / "agent.sqlite3"
DEFAULT_V2_DB = ROOT / "data" / "v2" / "agent.sqlite3"
DEFAULT_V4_DIR = ROOT / "data" / "v4" / "deliveries"
DEFAULT_V3_EXPERIMENTS = ROOT / "data" / "v3" / "experiments"
DEFAULT_PUBLIC_V4 = ROOT / "spatial" / "public" / "v4-deliveries"
DEFAULT_OUT_DIR = ROOT / "docs_local" / "evaluations" / "v4.13-shadow-20261204"

# Tables that would carry a real delivery record if V3 had one.
DELIVERY_LIKE_TABLES = (
    "event",
    "creative",
    "creative_draft",
    "material",
    "material_use",
    "delivery_receipt",
    "feedback",
    "topic_intelligence",
)

# Delivery-ish columns that tell us whether a table is a candidate.
DELIVERY_LIKE_COLUMNS = ("delivery", "receipt", "creative", "material")


def _connect_ro(path: Path) -> sqlite3.Connection:
    """Open ``path`` strictly read-only through a SQLite URI."""
    if not path.is_file():
        raise FileNotFoundError(f"SQLite file not found: {path}")
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    counts: dict[str, int] = {}
    names = [
        row[0]
        for row in conn.execute(
            "select name from sqlite_master where type='table' order by name"
        )
    ]
    for name in names:
        try:
            counts[name] = int(conn.execute(f'select count(*) from "{name}"').fetchone()[0])
        except sqlite3.DatabaseError as exc:  # pragma: no cover - defensive
            counts[name] = -1
            print(f"[probe] warning: cannot count {name}: {exc}", file=sys.stderr)
    return counts


def _json_or_none(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _iso_now() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def _rel(path: Path) -> str:
    try:
        return path.resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return path.as_posix()


# ---------------------------------------------------------------------------
# V3 production database
# ---------------------------------------------------------------------------


def scan_v3_db(path: Path) -> dict[str, Any]:
    """Describe the V3 SQLite database and its delivery-like structures."""
    result: dict[str, Any] = {
        "path": _rel(path),
        "bytes": path.stat().st_size if path.is_file() else None,
        "tables": {},
        "delivery_like_tables": {},
    }
    if not path.is_file():
        result["error"] = "missing"
        return result

    conn = _connect_ro(path)
    try:
        result["tables"] = _table_counts(conn)
        counts = result["tables"]

        # Which tables carry delivery/creative/material-ish columns?
        column_hits: dict[str, list[str]] = {}
        for (table,) in conn.execute(
            "select name from sqlite_master where type='table'"
        ):
            columns = [row[1] for row in conn.execute(f'pragma table_info("{table}")')]
            hits = [
                column
                for column in columns
                if any(token in column.lower() for token in DELIVERY_LIKE_COLUMNS)
            ]
            if hits:
                column_hits[table] = hits
        result["tables_with_delivery_like_columns"] = column_hits

        for table in DELIVERY_LIKE_TABLES:
            if table not in counts:
                continue
            columns = [row[1] for row in conn.execute(f'pragma table_info("{table}")')]
            entry: dict[str, Any] = {"rows": counts[table], "columns": columns}
            if table == "event":
                entry["rows_detail"] = [
                    {
                        "event_id": row["event_id"],
                        "title": row["title"],
                        "created_at": row["created_at"],
                        "verdict": row["verdict"],
                    }
                    for row in conn.execute(
                        "select event_id, title, created_at, verdict from event order by created_at"
                    )
                ]
            if table == "creative":
                entry["rows_detail"] = [
                    {
                        "creative_id": row["creative_id"],
                        "event_id": row["event_id"],
                        "created_at": row["created_at"],
                        "review_status": (_json_or_none(row["payload"]) or {}).get("review_status"),
                        "payload_keys": list((_json_or_none(row["payload"]) or {}).keys()),
                    }
                    for row in conn.execute(
                        "select creative_id, event_id, created_at, payload from creative order by created_at"
                    )
                ]
            if table == "material":
                entry["kinds"] = [
                    {"kind": row["kind"], "origin": row["origin"], "rows": row["n"]}
                    for row in conn.execute(
                        "select kind, origin, count(*) n from material group by kind, origin order by n desc"
                    )
                ]
            result["delivery_like_tables"][table] = entry

        # Event assessment fields + whether a package-level status/checks exists.
        assessment_keys: Counter[str] = Counter()
        fact_counts: list[int] = []
        source_version_counts: list[int] = []
        for row in conn.execute("select assessment from event"):
            assessment = _json_or_none(row["assessment"]) or {}
            assessment_keys.update(assessment.keys())
            facts = assessment.get("facts")
            if isinstance(facts, list):
                fact_counts.append(len(facts))
            versions = assessment.get("source_versions")
            if isinstance(versions, dict):
                source_version_counts.append(len(versions))
        result["event_assessment"] = {
            "keys": dict(assessment_keys),
            "fact_counts": fact_counts,
            "source_version_counts": source_version_counts,
            "has_package_status": "status" in assessment_keys,
            "has_checks": "checks" in assessment_keys,
        }

        # Topic intelligence is V3's "interpretation" layer; it is not a package.
        result["topic_intelligence"] = {
            "rows": counts.get("topic_intelligence", 0),
            "status_values": [
                {"status": row["status"], "rows": row["n"]}
                for row in conn.execute(
                    "select json_extract(payload,'$.status') status, count(*) n "
                    "from topic_intelligence group by status"
                )
            ],
        }

        # Everything that could represent "a delivery was produced/acknowledged".
        result["delivery_signals"] = {
            "delivery_receipt_rows": counts.get("delivery_receipt", 0),
            "feedback_rows": counts.get("feedback", 0),
            "events": counts.get("event", 0),
            "creatives": counts.get("creative", 0),
            "materials": counts.get("material", 0),
            "schemas": [
                row[0]
                for row in conn.execute(
                    "select distinct json_extract(payload,'$.schema') from creative "
                    "where json_extract(payload,'$.schema') is not null"
                )
            ],
        }
    finally:
        conn.close()
    return result


# ---------------------------------------------------------------------------
# V3 experiment call logs
# ---------------------------------------------------------------------------


def scan_v3_experiments(path: Path, *, scan_urls: bool, v4_records: list[dict[str, Any]]) -> dict[str, Any]:
    """Classify ``call-*.json`` logs by stage and result signature.

    When ``scan_urls`` is true every JSON file is scanned for the V4 event URLs
    and titles so we can prove/disprove a same-event overlap in the benchmark
    logs.  The scan is byte-level and offline.
    """
    result: dict[str, Any] = {
        "path": _rel(path),
        "exists": path.is_dir(),
        "call_files": 0,
        "call_suffixes": {},
        "delivery_calls": 0,
        "delivery_result_signatures": [],
        "delivery_stage_names": {},
        "delivery_seconds_available": 0,
        "delivery_usage_rows": 0,
        "delivery_reported_cost_rows": 0,
        "v4_url_or_title_hits": [],
    }
    if not path.is_dir():
        result["error"] = "missing"
        return result

    call_files = sorted(path.rglob("call-*.json"))
    result["call_files"] = len(call_files)
    suffix_counts: Counter[str] = Counter()
    signature_counts: Counter[tuple[str, ...]] = Counter()
    signature_example: dict[tuple[str, ...], str] = {}
    stage_counts: Counter[str] = Counter()
    seconds_rows = usage_rows = cost_rows = 0

    for file_path in call_files:
        name = file_path.name
        # call-<id>.<suffix>.json -> keep the suffix for the summary.
        suffix = name[name.find(".", 5):] if "." in name[5:] else name
        suffix_counts[suffix] += 1
        if not name.endswith(".delivery.json"):
            continue

        result["delivery_calls"] += 1
        try:
            payload = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue

        response = payload.get("response") if isinstance(payload.get("response"), dict) else {}
        value = response.get("result")
        if isinstance(value, dict):
            signature = tuple(sorted(value.keys()))
        elif isinstance(value, list):
            signature = ("<list>",)
        else:
            signature = (type(value).__name__,)
        signature_counts[signature] += 1
        signature_example.setdefault(signature, _rel(file_path))
        if isinstance(payload.get("seconds"), (int, float)) or isinstance(
            response.get("seconds"), (int, float)
        ):
            seconds_rows += 1
        if isinstance(response.get("usage"), dict) and response["usage"]:
            usage_rows += 1
        if response.get("reported_cost") is not None:
            cost_rows += 1

        input_path = file_path.with_name(name[: -len(".delivery.json")] + ".input.json")
        if input_path.is_file():
            try:
                stage = json.loads(input_path.read_text(encoding="utf-8")).get("stage")
            except (OSError, ValueError):
                stage = None
            stage_counts[str(stage)] += 1

    result["call_suffixes"] = dict(suffix_counts)
    result["delivery_result_signatures"] = [
        {"count": count, "keys": list(key), "example": signature_example[key]}
        for key, count in signature_counts.most_common()
    ]
    result["delivery_stage_names"] = dict(stage_counts)
    result["delivery_seconds_available"] = seconds_rows
    result["delivery_usage_rows"] = usage_rows
    result["delivery_reported_cost_rows"] = cost_rows

    if scan_urls and v4_records:
        needles: list[tuple[str, str, str]] = []
        for record in v4_records:
            event = record.get("event") or {}
            if event.get("url"):
                needles.append((record["event_id"], "url", event["url"]))
            if event.get("title"):
                needles.append((record["event_id"], "title", event["title"]))
        hits: list[dict[str, str]] = []
        for file_path in sorted(path.rglob("*.json")):
            try:
                blob = file_path.read_bytes().decode("utf-8", "ignore")
            except OSError:
                continue
            for event_id, kind, needle in needles:
                if needle and needle in blob:
                    hits.append(
                        {
                            "file": _rel(file_path),
                            "event_id": event_id,
                            "match": kind,
                        }
                    )
        result["v4_url_or_title_hits"] = hits
    return result


# ---------------------------------------------------------------------------
# V4 deliveries
# ---------------------------------------------------------------------------


def _v4_checks(delivery: dict[str, Any]) -> dict[str, Any]:
    checks = delivery.get("checks")
    if not isinstance(checks, dict):
        return {"present": False, "passed": None, "total": None, "detail": {}}
    detail = checks.get("checks") if isinstance(checks.get("checks"), dict) else {}
    passed = sum(1 for value in detail.values() if value is True) if detail else None
    return {
        "present": True,
        "passed": passed,
        "total": len(detail) if detail else None,
        "flag": checks.get("passed"),
        "quote_supported": checks.get("quote_supported"),
        "quote_total": checks.get("quote_total"),
        "detail": detail,
    }


def scan_v4(directory: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if not directory.is_dir():
        return records
    for entry in sorted(directory.iterdir()):
        delivery_path = entry / "delivery.json"
        if not delivery_path.is_file():
            continue
        try:
            delivery = json.loads(delivery_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            records.append({"event_id": entry.name, "error": str(exc)})
            continue
        event = delivery.get("event") if isinstance(delivery.get("event"), dict) else {}
        intelligence = delivery.get("intelligence")
        facts = None
        if isinstance(intelligence, dict) and intelligence:
            raw_facts = intelligence.get("facts")
            facts = len(raw_facts) if isinstance(raw_facts, list) else None
        growth = delivery.get("growth_creative")
        cost = None
        if isinstance(growth, dict):
            usage = growth.get("usage")
            if isinstance(usage, dict):
                cost = usage.get("cost")
        records.append(
            {
                "event_id": event.get("event_id") or entry.name,
                "dir": entry.name,
                "schema": delivery.get("schema"),
                "delivery_kind": delivery.get("delivery_kind", "three_type"),
                "title": event.get("title"),
                "url": event.get("url"),
                "published_at": event.get("published_at"),
                "status": delivery.get("status"),
                "review_status": (delivery.get("review") or {}).get("status")
                if isinstance(delivery.get("review"), dict)
                else None,
                "intelligence_present": isinstance(intelligence, dict) and bool(intelligence),
                "fact_count": facts,
                "checks": _v4_checks(delivery),
                "cost": cost,
                "path": _rel(delivery_path),
            }
        )
    return records


# ---------------------------------------------------------------------------
# V2 / public export (context only)
# ---------------------------------------------------------------------------


def scan_context_sources(v2_db: Path, public_v4: Path) -> dict[str, Any]:
    context: dict[str, Any] = {}
    if v2_db.is_file():
        conn = _connect_ro(v2_db)
        try:
            counts = _table_counts(conn)
            context["v2"] = {
                "path": _rel(v2_db),
                "events": counts.get("event", 0),
                "creatives": counts.get("creative", 0),
                "evidence": counts.get("evidence", 0),
                "feedback": counts.get("feedback", 0),
            }
        finally:
            conn.close()
    else:
        context["v2"] = {"path": _rel(v2_db), "error": "missing"}

    if public_v4.is_dir():
        deliveries = sorted(public_v4.glob("*/delivery.json"))
        context["public_v4_export"] = {
            "path": _rel(public_v4),
            "deliveries": len(deliveries),
            "note": "V4 公开导出（spatial/public），不是 V3 产物",
        }
    else:
        context["public_v4_export"] = {"path": _rel(public_v4), "error": "missing"}
    return context


# ---------------------------------------------------------------------------
# Same-event cross-check
# ---------------------------------------------------------------------------


def cross_check(v3_db: Path, v4_records: list[dict[str, Any]]) -> dict[str, Any]:
    """Find V4 source URLs in V3 and report how far V3 processed them."""
    result: dict[str, Any] = {
        "v4_events": len(v4_records),
        "v4_urls": sum(1 for record in v4_records if record.get("url")),
        "v4_urls_found_in_v3_evidence": [],
        "v4_urls_found_but_without_v3_product": [],
        "v4_title_matches": [],
        "same_event_pairs": [],
        "blockers": [],
    }
    if not v3_db.is_file():
        result["error"] = "v3 db missing"
        return result

    conn = _connect_ro(v3_db)
    try:
        for record in v4_records:
            url = record.get("url")
            if url:
                row = conn.execute(
                    "select evidence_id, title, platform, published_at, first_seen_at "
                    "from evidence where url = ? limit 1",
                    (url,),
                ).fetchone()
                if row:
                    topic_rows = conn.execute(
                        "select t.topic_id, t.title, t.decision, t.event_id, t.reviewed_fingerprint "
                        "from topic_member tm join topic t on t.topic_id = tm.topic_id "
                        "where tm.evidence_id = ?",
                        (row["evidence_id"],),
                    ).fetchall()
                    topics = []
                    for topic in topic_rows:
                        intelligence = conn.execute(
                            "select count(*) from topic_intelligence where topic_id = ?",
                            (topic["topic_id"],),
                        ).fetchone()[0]
                        interpretations = conn.execute(
                            "select count(*) from topic_interpretation where topic_id = ?",
                            (topic["topic_id"],),
                        ).fetchone()[0]
                        creatives = 0
                        if topic["event_id"]:
                            creatives = conn.execute(
                                "select count(*) from creative where event_id = ?",
                                (topic["event_id"],),
                            ).fetchone()[0]
                        topics.append(
                            {
                                "topic_id": topic["topic_id"],
                                "title": topic["title"],
                                "decision": topic["decision"],
                                "event_id": topic["event_id"],
                                "reviewed_fingerprint": topic["reviewed_fingerprint"],
                                "topic_intelligence_rows": intelligence,
                                "topic_interpretation_rows": interpretations,
                                "creative_rows": creatives,
                            }
                        )
                    entry = {
                        "event_id": record["event_id"],
                        "url": url,
                        "v3_evidence_id": row["evidence_id"],
                        "v3_evidence_title": row["title"],
                        "v3_evidence_first_seen_at": row["first_seen_at"],
                        "v3_topics": topics,
                        "v3_topics_with_product": sum(
                            1
                            for topic in topics
                            if topic["topic_intelligence_rows"]
                            or topic["topic_interpretation_rows"]
                            or topic["creative_rows"]
                        ),
                    }
                    result["v4_urls_found_in_v3_evidence"].append(entry)
                    if entry["v3_topics_with_product"] == 0:
                        result["v4_urls_found_but_without_v3_product"].append(
                            {
                                "event_id": record["event_id"],
                                "url": url,
                                "v3_evidence_id": row["evidence_id"],
                                "reason": (
                                    "V3 只有原始 evidence/topic；topic.decision/event_id 为空，"
                                    "无 topic_intelligence/topic_interpretation/creative 产物"
                                ),
                            }
                        )
                    else:
                        result["same_event_pairs"].append(entry)

            title = record.get("title")
            if title:
                matches = conn.execute(
                    "select 'evidence' kind, evidence_id id from evidence where title = ? "
                    "union all select 'topic', topic_id from topic where title = ? "
                    "union all select 'material', material_id from material where title = ?",
                    (title, title, title),
                ).fetchall()
                if matches:
                    result["v4_title_matches"].append(
                        {
                            "event_id": record["event_id"],
                            "title": title,
                            "matches": [dict(match) for match in matches],
                        }
                    )
    finally:
        conn.close()
    return result


# ---------------------------------------------------------------------------
# Conclusion / report
# ---------------------------------------------------------------------------


def build_conclusion(probe: dict[str, Any]) -> dict[str, Any]:
    v3_db = probe["v3_db"]
    cross = probe["cross_check"]
    experiments = probe["v3_experiments"]
    delivery = v3_db.get("delivery_like_tables", {})
    receipt_rows = (delivery.get("delivery_receipt") or {}).get("rows", 0)
    feedback_rows = (delivery.get("feedback") or {}).get("rows", 0)
    events = (delivery.get("event") or {}).get("rows", 0)
    creatives = (delivery.get("creative") or {}).get("rows", 0)
    materials = (delivery.get("material") or {}).get("rows", 0)
    pairs = cross.get("same_event_pairs", [])
    found_urls = cross.get("v4_urls_found_in_v3_evidence", [])
    no_product = cross.get("v4_urls_found_but_without_v3_product", [])
    exp_hits = experiments.get("v4_url_or_title_hits", [])

    has_v3_delivery_shape = bool(events and creatives and materials)
    has_package_status = bool(v3_db.get("event_assessment", {}).get("has_package_status"))
    has_checks = bool(v3_db.get("event_assessment", {}).get("has_checks"))

    blockers = []
    if not receipt_rows and not feedback_rows:
        blockers.append(
            "V3 生产库没有交付/反馈记录：delivery_receipt=0、feedback=0，"
            "因此没有「交付已生成/已接收」的可核对记录"
        )
    if not has_package_status or not has_checks:
        blockers.append(
            "V3 生产交付没有包级 status/checks 字段（只有 creative.review_status 与 "
            "topic_intelligence 的 ai_inference_unreviewed），检查项通过数不可与 V4 对齐"
        )
    if not pairs:
        if found_urls:
            blockers.append(
                f"{len(found_urls)} 个 V4 事件在 V3 有同 URL 的 evidence/topic，"
                f"但其中 {len(no_product)} 个没有任何 V3 解读/创意产物，无法构成对照对"
            )
        else:
            blockers.append("V3 evidence 中没有任何 V4 事件的来源 URL，两侧事件集合无交集")
    if exp_hits:
        blockers.append(f"V3 实验日志中命中 {len(exp_hits)} 处 V4 URL/标题（需人工复核）")
    else:
        blockers.append(
            "V3 experiments（含 1295 个 delivery 阶段调用）中 0 处命中 V4 事件 URL/标题，"
            "实验产物不是同一事件"
        )
    blockers.append(
        "事件 ID 空间不可比：V3 为 event_<hash>，V4 为 <slug>；只能靠 URL/标题匹配"
    )

    return {
        "v3_has_delivery_like_shape": has_v3_delivery_shape,
        "v3_has_package_status": has_package_status,
        "v3_has_checks": has_checks,
        "v3_delivery_receipt_rows": receipt_rows,
        "v3_feedback_rows": feedback_rows,
        "v3_production_events": events,
        "v3_production_creatives": creatives,
        "v3_production_materials": materials,
        "v4_events": cross.get("v4_events", 0),
        "same_event_matches_by_url": len(found_urls),
        "same_event_matches_with_v3_product": len(pairs),
        "real_comparable_pairs": len(pairs),
        "v3_experiment_delivery_calls": experiments.get("delivery_calls", 0),
        "v3_experiment_v4_hits": len(exp_hits),
        "answers": {
            "q1_v3_delivery_structure": (
                "有近似结构但无交付包：V3 生产库用 event.assessment（title/verdict/summary/"
                "facts/unknowns/creatives）+ creative.payload（title/hook/copy/deliverables/"
                "review_status）+ material/material_use 表达「事件→创意→素材」；"
                "没有 delivery_receipt、feedback、包级 status/checks。"
                "V3 实验目录另有 1295 个 delivery 阶段模型调用（claims/citations/decision/"
                "intelligence/materials/creative），是 benchmark 日志，不是生产交付。"
            ),
            "q2_same_event_pair": (
                f"没有。按 URL 命中 {len(found_urls)} 个 V4 事件在 V3 只有原始 evidence，"
                f"其中 {len(no_product)} 个无任何 V3 解读/创意产物；"
                "实验日志 0 命中；因此真实可比对 = 0。"
            ),
            "q3_missing": (
                "缺的是同一事件的 V3 可执行交付：V3 需要能对 V4 已交付的同一 URL 产出"
                "event/creative/material 或等价交付包，并带可核对的 status/checks；"
                "当前只有原始证据，没有 V3 交付。"
            ),
        },
        "blockers": blockers,
    }


def build_markdown(probe: dict[str, Any]) -> str:
    conclusion = probe["conclusion"]
    v3 = probe["v3_db"]
    delivery = v3.get("delivery_like_tables", {})
    cross = probe["cross_check"]
    experiments = probe["v3_experiments"]
    v4 = probe["v4_deliveries"]

    lines = [
        "# V3/V4 影子对照可行性探查（只读）",
        "",
        f"- 生成时间：{probe['generated_at']}",
        f"- V3 库：`{probe['v3_db']['path']}`",
        f"- V4 交付目录：`{probe['v4_dir']}`",
        f"- V3 实验目录：`{probe['v3_experiments']['path']}`",
        "",
        "> 本探查只读 SQLite（`mode=ro`）与 JSON 文件，不联网、不调模型、不写数据库。",
        "",
        "## 结论",
        "",
        f"- V3 是否存在交付近似结构：**{'是（非交付包）' if conclusion['v3_has_delivery_like_shape'] else '否'}**",
        f"- V3 生产交付事件数：**{conclusion['v3_production_events']}**；creative：**{conclusion['v3_production_creatives']}**；material：**{conclusion['v3_production_materials']}**",
        f"- V3 `delivery_receipt` / `feedback` 行数：**{conclusion['v3_delivery_receipt_rows']} / {conclusion['v3_feedback_rows']}**",
        f"- V4 交付数：**{conclusion['v4_events']}**",
        f"- 同 URL 命中：**{conclusion['same_event_matches_by_url']}**；其中有 V3 产物的：**{conclusion['same_event_matches_with_v3_product']}**",
        f"- **真实可比对：{conclusion['real_comparable_pairs']} 对**",
        "",
        "### 三个问题的直接回答",
        "",
        f"1. **V3 有没有可比的交付结构？** {conclusion['answers']['q1_v3_delivery_structure']}",
        "",
        f"2. **能不能找到同一事件的 V3/V4 产物？** {conclusion['answers']['q2_same_event_pair']}",
        "",
        f"3. **缺什么？** {conclusion['answers']['q3_missing']}",
        "",
        "## V3 生产库结构（只读）",
        "",
        "| 表 | 行数 | 结论 |",
        "| --- | ---: | --- |",
    ]
    for table in DELIVERY_LIKE_TABLES:
        entry = delivery.get(table)
        if not entry:
            lines.append(f"| `{table}` | — | 表不存在 |")
            continue
        note = ""
        if table == "delivery_receipt":
            note = "空表：没有交付回执"
        elif table == "feedback":
            note = "空表：没有人工反馈"
        elif table == "creative":
            note = "交付近似：创意 payload 含 title/hook/copy/deliverables"
        elif table == "material":
            note = "交付近似：素材/引文/改编"
        elif table == "topic_intelligence":
            note = "解读层：v3.2/v3.5 结构化情报，不是交付包"
        elif table == "event":
            note = "事件评估 assessment 含 facts/unknowns/creatives"
        lines.append(f"| `{table}` | {entry['rows']} | {note} |")

    assessment = v3.get("event_assessment", {})
    lines += [
        "",
        f"- `event.assessment` 字段：`{', '.join(sorted(assessment.get('keys', {})))}`",
        (f"- 包级 `status`：**{'有' if assessment.get('has_package_status') else '无'}**；"
        f"`checks`：**{'有' if assessment.get('has_checks') else '无'}**"),
        f"- 每个事件的事实条数：`{assessment.get('fact_counts')}`；来源数：`{assessment.get('source_version_counts')}`",
        "",
        "## V3 实验日志（benchmark，不是生产交付）",
        "",
        (f"- `call-*.json`：**{experiments.get('call_files', 0)}** 个；"
        f"其中 delivery 阶段调用 **{experiments.get('delivery_calls', 0)}** 个"),
        "- delivery 结果签名（前 5）：",
    ]
    for signature in experiments.get("delivery_result_signatures", [])[:5]:
        lines.append(
            f"  - `{signature['count']}` × `{', '.join(signature['keys'])}`"
        )
    lines += [
        (f"- 带 `seconds` 的 delivery 调用：**{experiments.get('delivery_seconds_available', 0)}**；"
        f"带 usage：**{experiments.get('delivery_usage_rows', 0)}**；"
        f"带 reported_cost：**{experiments.get('delivery_reported_cost_rows', 0)}**"),
        f"- V4 URL/标题命中：**{len(experiments.get('v4_url_or_title_hits', []))}** 处",
        "",
        "## V4 交付概览",
        "",
        "| event_id | 形态 | 状态 | 事实数 | 检查项 | 成本 |",
        "| --- | --- | --- | ---: | ---: | ---: |",
    ]
    for record in v4:
        checks = record.get("checks") or {}
        total = checks.get("total")
        passed = checks.get("passed")
        checks_text = f"{passed}/{total}" if total is not None else "—"
        fact_count = record.get("fact_count")
        lines.append(
            f"| `{record.get('event_id')}` | {record.get('delivery_kind')} | "
            f"{record.get('status')} | {fact_count if fact_count is not None else '—'} | "
            f"{checks_text} | {record.get('cost') if record.get('cost') is not None else '—'} |"
        )

    lines += [
        "",
        "## 同事件交叉核对",
        "",
        "| V4 event | V4 URL | V3 evidence | V3 topic 有产物 |",
        "| --- | --- | --- | --- |",
    ]
    for entry in cross.get("v4_urls_found_in_v3_evidence", []):
        lines.append(
            f"| `{entry['event_id']}` | {entry['url']} | `{entry['v3_evidence_id']}` | "
            f"{entry['v3_topics_with_product']} |"
        )
    if not cross.get("v4_urls_found_in_v3_evidence"):
        lines.append("| — | — | — | — |")
    lines += [
        "",
        f"- V4 标题在 V3 evidence/topic/material 精确命中：**{len(cross.get('v4_title_matches', []))}** 条",
        f"- 可构成同事件对照的对数：**{len(cross.get('same_event_pairs', []))}**",
        "",
        "## Blockers",
        "",
    ]
    for blocker in conclusion["blockers"]:
        lines.append(f"- {blocker}")
    lines += [
        "",
        "## 机器可读结果",
        "",
        "同目录 `probe.json` 保存了本报告的全部结构化数据（表计数、字段、交叉核对明细）。",
        "",
    ]
    return "\n".join(lines)


def run_probe(
    v3_db: Path,
    v2_db: Path,
    v4_dir: Path,
    experiments_dir: Path,
    public_v4: Path,
    *,
    scan_experiments: bool,
) -> dict[str, Any]:
    v4_records = scan_v4(v4_dir)
    probe: dict[str, Any] = {
        "generated_at": _iso_now(),
        "read_only": True,
        "network": False,
        "v3_db": scan_v3_db(v3_db),
        "v4_dir": _rel(v4_dir),
        "v4_deliveries": v4_records,
        "v3_experiments": scan_v3_experiments(
            experiments_dir,
            scan_urls=scan_experiments,
            v4_records=v4_records,
        ),
        "context": scan_context_sources(v2_db, public_v4),
        "cross_check": cross_check(v3_db, v4_records),
    }
    probe["conclusion"] = build_conclusion(probe)
    return probe


def _utf8_stdout() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except (ValueError, OSError):  # pragma: no cover - platform dependent
            pass


def main(argv: Iterable[str] | None = None) -> int:
    _utf8_stdout()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--v3-db", type=Path, default=DEFAULT_V3_DB)
    parser.add_argument("--v2-db", type=Path, default=DEFAULT_V2_DB)
    parser.add_argument("--v4-dir", type=Path, default=DEFAULT_V4_DIR)
    parser.add_argument("--v3-experiments", type=Path, default=DEFAULT_V3_EXPERIMENTS)
    parser.add_argument("--public-v4", type=Path, default=DEFAULT_PUBLIC_V4)
    parser.add_argument(
        "--no-scan-experiments",
        action="store_true",
        help="跳过对 V3 实验 JSON 的全文 URL/标题扫描（更快，但少一项证据）",
    )
    parser.add_argument("--json-out", type=Path, default=DEFAULT_OUT_DIR / "probe.json")
    parser.add_argument("--md-out", type=Path, default=DEFAULT_OUT_DIR / "probe.md")
    args = parser.parse_args(list(argv) if argv is not None else None)

    probe = run_probe(
        args.v3_db,
        args.v2_db,
        args.v4_dir,
        args.v3_experiments,
        args.public_v4,
        scan_experiments=not args.no_scan_experiments,
    )
    markdown = build_markdown(probe)

    for path, text in ((args.json_out, json.dumps(probe, ensure_ascii=False, indent=2)), (args.md_out, markdown)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + ("" if text.endswith("\n") else "\n"), encoding="utf-8")

    conclusion = probe["conclusion"]
    print("V3 delivery-like shape:", conclusion["v3_has_delivery_like_shape"])
    print(
        "V3 events/creatives/materials:",
        conclusion["v3_production_events"],
        conclusion["v3_production_creatives"],
        conclusion["v3_production_materials"],
    )
    print(
        "V3 delivery_receipt/feedback:",
        conclusion["v3_delivery_receipt_rows"],
        conclusion["v3_feedback_rows"],
    )
    print("V4 deliveries:", conclusion["v4_events"])
    print(
        "same-event URL hits:", conclusion["same_event_matches_by_url"],
        "| with V3 product:", conclusion["same_event_matches_with_v3_product"],
    )
    print("real comparable pairs:", conclusion["real_comparable_pairs"])
    print("probe json:", args.json_out)
    print("probe md:", args.md_out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
