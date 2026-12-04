#!/usr/bin/env python3
"""Minimal, offline V3 <-> V4 shadow comparison.

The tool takes one V3 record and one V4 record (JSON file, a dict read from the
V3 SQLite database, or an already-normalized dict), normalizes each into a
common shape, and emits ``compare.json`` + ``report.md``.

Design rules
------------
* Missing data is ``None``, never ``0``.  Every field that cannot be compared is
  listed in ``incomparable`` with a concrete reason.
* ``status`` vocabularies are not silently unified: raw values are shown and
  the field is marked incomparable.
* ``--fixture`` uses synthetic data embedded in this module and labels every
  artifact as ``演示，不是真实对照``.  A real run that fails the same-event check
  never claims to be a shadow comparison.

Usage::

    python scripts/v3_v4_shadow_compare.py --v3 path/to/v3.json --v4 path/to/v4.json
    python scripts/v3_v4_shadow_compare.py --v3-db data/v3/agent.sqlite3 \\
        --v3-event event_<hash> --v4 data/v4/deliveries/<event>/delivery.json
    python scripts/v3_v4_shadow_compare.py --fixture

No network, no model calls, no database writes.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import unicodedata
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA = "v3-v4-shadow-compare-v0.1"
NORMALIZED_SCHEMA = "v3-v4-shadow-record-v0.1"
FIXTURE_LABEL = "演示，不是真实对照"
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = ROOT / "docs_local" / "evaluations" / "v4.13-shadow-20261204"

METRIC_FIELDS = (
    "title",
    "source_url",
    "fact_count",
    "quote_support_count",
    "source_count",
    "status",
    "checks_passed",
    "cost",
    "latency",
)

STATUS_REVIEW_STATE = {
    "needs_review": "pending_human_review",
    "unreviewed": "pending_human_review",
    "draft": "draft",
    "approved": "approved",
    "rejected": "rejected",
}


class UsageError(ValueError):
    """Raised for invalid CLI combinations or unreadable inputs."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _utf8_stdout() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except (ValueError, OSError):  # pragma: no cover - platform dependent
            pass


def _seconds_between(start: Any, end: Any) -> float | None:
    start_text = _clean_text(start)
    end_text = _clean_text(end)
    if not start_text or not end_text:
        return None
    try:
        start_dt = datetime.fromisoformat(start_text)
        end_dt = datetime.fromisoformat(end_text)
    except ValueError:
        return None
    seconds = (end_dt - start_dt).total_seconds()
    return seconds if seconds >= 0 else None


def _now() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="seconds")


def _clean_text(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    value = value.strip()
    return value or None


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _json_obj(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _json_list(value: Any) -> list[Any] | None:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return parsed if isinstance(parsed, list) else None
    return None


def normalize_url(value: Any) -> str | None:
    """Normalize a URL for same-event matching (drop query/fragment/尾斜杠)."""
    text = _clean_text(value)
    if not text:
        return None
    return text.split("#", 1)[0].split("?", 1)[0].rstrip("/").lower()


def normalize_title(value: Any) -> str | None:
    """Normalize a title for same-event matching (NFKC, casefold, no punctuation)."""
    text = _clean_text(value)
    if not text:
        return None
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"[\s\u3000]+", "", text)
    text = re.sub(r"[·•:：,，.。!！?？;；\-—–_/\\|()（）\[\]【】{}<>《》\"'“”‘’`~+*=]+", "", text)
    return text or None


def load_json(path: Path) -> Any:
    if not path.is_file():
        raise UsageError(f"输入文件不存在：{path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise UsageError(f"无法解析 JSON：{path}（{exc}）") from exc


# ---------------------------------------------------------------------------
# Shape detection
# ---------------------------------------------------------------------------


def detect_shape(record: Any) -> str:
    if not isinstance(record, dict):
        raise UsageError("记录必须是 JSON 对象（dict）")
    if record.get("normalized_schema") == NORMALIZED_SCHEMA:
        version = record.get("version")
        if version not in {"v3", "v4"}:
            raise UsageError("标准化记录缺少 version=v3/v4")
        return f"{version}_normalized"
    if record.get("schema") == "v4-delivery-v0.1" or (
        "event" in record
        and "checks" in record
        and "status" in record
        and ("growth_creative" in record or "delivery_kind" in record or "material" in record)
    ):
        return "v4_delivery"
    response = record.get("response")
    if isinstance(response, dict):
        result = response.get("result")
        if isinstance(result, dict) and (
            "claims" in result or "intelligence" in result or "headline" in result
        ):
            return "v3_experiment_delivery"
    if "assessment" in record:
        return "v3_event_bundle"
    raise UsageError(
        "无法识别的记录形态：需要 V4 delivery.json、V3 生产事件包（含 assessment）、"
        "V3 实验 delivery 调用（含 response.result）或标准化记录"
    )


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------


def _empty_record(version: str) -> dict[str, Any]:
    return {
        "normalized_schema": NORMALIZED_SCHEMA,
        "version": version,
        "shape": None,
        "source_path": None,
        "fixture": False,
        "event": {
            "event_id": None,
            "title": None,
            "url": None,
            "url_basis": None,
            "source": None,
            "published_at": None,
        },
        "intelligence": {
            "headline": None,
            "one_line": None,
            "summary": None,
            "why_taptap": None,
        },
        "facts": None,
        "status": {"raw": None, "field": None, "review_state": None, "note": None},
        "checks": {"passed": None, "total": None, "detail": None, "flag": None, "field": None},
        "cost": {"value": None, "tokens": None, "note": None},
        "latency": {"seconds": None, "note": None},
        "sources": {"urls": [], "count": None, "basis": None},
        "deliverables": {"count": None, "kinds": []},
        "gaps": [],
    }


def _add_gap(record: dict[str, Any], field: str, reason: str) -> None:
    record["gaps"].append({"field": field, "reason": reason})


def _normalize_v4(record: dict[str, Any]) -> dict[str, Any]:
    out = _empty_record("v4")
    out["shape"] = "v4_delivery"
    out["fixture"] = bool(record.get("_fixture"))

    event = record.get("event") if isinstance(record.get("event"), dict) else {}
    for key in ("event_id", "title", "url", "source", "published_at"):
        out["event"][key] = _clean_text(event.get(key))
    out["event"]["url_basis"] = "event.url" if out["event"]["url"] else None
    if not out["event"]["url"]:
        _add_gap(out, "source_url", "V4 记录缺少 event.url")

    intelligence = record.get("intelligence")
    if isinstance(intelligence, dict) and intelligence:
        out["intelligence"]["headline"] = _clean_text(intelligence.get("headline"))
        out["intelligence"]["one_line"] = _clean_text(intelligence.get("one_line"))
        out["intelligence"]["summary"] = _clean_text(intelligence.get("summary"))
        out["intelligence"]["why_taptap"] = _clean_text(intelligence.get("why_taptap"))
        if "facts" in intelligence:
            raw_facts = intelligence.get("facts")
            if isinstance(raw_facts, list):
                out["facts"] = [
                    {
                        "text": _clean_text(fact.get("text")) if isinstance(fact, dict) else None,
                        "quote": _clean_text(fact.get("quote")) if isinstance(fact, dict) else None,
                    }
                    for fact in raw_facts
                ]
            else:
                _add_gap(out, "fact_count", "V4 intelligence.facts 不是列表，事实条数不可用")
        else:
            _add_gap(out, "fact_count", "V4 intelligence 缺少 facts 字段")
    else:
        _add_gap(
            out,
            "fact_count",
            "V4 记录没有 intelligence 段（signal_card 等交付形态不带情报/事实）",
        )

    status = _clean_text(record.get("status"))
    review = record.get("review") if isinstance(record.get("review"), dict) else {}
    out["status"] = {
        "raw": status,
        "field": "status",
        "review_state": STATUS_REVIEW_STATE.get(status or ""),
        "note": f"review.status={_clean_text(review.get('status')) or '—'}",
    }
    if not status:
        _add_gap(out, "status", "V4 记录缺少 status 字段")

    checks = record.get("checks") if isinstance(record.get("checks"), dict) else None
    if checks is not None:
        detail = checks.get("checks") if isinstance(checks.get("checks"), dict) else None
        passed = sum(1 for value in detail.values() if value is True) if detail is not None else None
        total = len(detail) if detail is not None else None
        out["checks"] = {
            "passed": passed,
            "total": total,
            "detail": detail,
            "flag": checks.get("passed"),
            "field": "checks.checks",
        }
        if detail is None:
            _add_gap(out, "checks_passed", "V4 checks 没有逐项布尔明细，只能看到 passed 标志")
    else:
        _add_gap(out, "checks_passed", "V4 记录缺少 checks 字段")

    growth = record.get("growth_creative") if isinstance(record.get("growth_creative"), dict) else None
    if growth is not None:
        usage = growth.get("usage") if isinstance(growth.get("usage"), dict) else {}
        cost = _number(usage.get("cost"))
        total_tokens = _number(usage.get("total_tokens"))
        out["cost"] = {
            "value": cost,
            "tokens": int(total_tokens) if total_tokens is not None else None,
            "note": (
                f"growth_creative.usage.cost；total_tokens={int(total_tokens)}"
                if cost is not None and total_tokens is not None
                else "growth_creative.usage 缺少 cost"
                if cost is None
                else "growth_creative.usage.cost"
            ),
        }
        if cost is None:
            _add_gap(out, "cost", "V4 growth_creative.usage 没有 cost 字段")
    else:
        out["cost"] = {"value": None, "tokens": None, "note": "V4 记录没有 growth_creative/usage 段"}
        _add_gap(out, "cost", "V4 记录没有 growth_creative/usage 段")

    out["latency"] = {"seconds": None, "note": "V4 delivery.json 不记录生成延迟"}
    _add_gap(out, "latency", "V4 delivery.json 不记录延迟（无 seconds/latency 字段）")

    urls: list[str] = []
    evidence = record.get("evidence") if isinstance(record.get("evidence"), dict) else {}
    signal_card = record.get("signal_card") if isinstance(record.get("signal_card"), dict) else {}
    for candidate in (event.get("url"), evidence.get("source_url"), signal_card.get("source_url")):
        normalized = normalize_url(candidate)
        if normalized and normalized not in urls:
            urls.append(normalized)
    out["sources"] = {
        "urls": urls,
        "count": len(urls) if urls else None,
        "basis": "event.url + evidence.source_url + signal_card.source_url（去重）",
    }
    if not urls:
        _add_gap(out, "source_count", "V4 记录没有可用的来源 URL")

    material = record.get("material")
    creative = record.get("growth_creative")
    if isinstance(material, dict):
        out["deliverables"] = {
            "count": 1,
            "kinds": [_clean_text(material.get("channel")) or "material"],
        }
    elif isinstance(creative, dict):
        out["deliverables"] = {
            "count": 1,
            "kinds": ["growth_creative"],
        }
    else:
        _add_gap(out, "deliverables", "V4 记录没有 material/growth_creative 段")
    return out


def _normalize_v3_bundle(record: dict[str, Any]) -> dict[str, Any]:
    out = _empty_record("v3")
    out["shape"] = "v3_event_bundle"
    out["fixture"] = bool(record.get("_fixture"))

    assessment = _json_obj(record.get("assessment"))
    out["event"] = {
        "event_id": _clean_text(record.get("event_id") or assessment.get("event_id")),
        "title": _clean_text(record.get("title") or assessment.get("title")),
        "url": _clean_text(record.get("url") or assessment.get("url")),
        "url_basis": _clean_text(record.get("url_basis")),
        "source": _clean_text(record.get("source") or assessment.get("source")),
        "published_at": _clean_text(record.get("published_at") or assessment.get("published_at")),
    }
    if out["event"]["url"] and not out["event"]["url_basis"]:
        out["event"]["url_basis"] = "record.url"
    if not out["event"]["url"]:
        _add_gap(
            out,
            "source_url",
            "V3 事件包没有 URL（event 表本身无 URL 列；需 --v3-db 用 evidence URL 代理，"
            "或在输入里显式提供 url）",
        )
    out["intelligence"] = {
        "headline": None,
        "one_line": None,
        "summary": _clean_text(assessment.get("summary")),
        "why_taptap": None,
    }

    if "facts" in assessment:
        raw_facts = assessment.get("facts")
        if isinstance(raw_facts, list):
            out["facts"] = [
                {
                    "text": _clean_text(fact.get("text")) if isinstance(fact, dict) else None,
                    "quote": _clean_text(fact.get("quote")) if isinstance(fact, dict) else None,
                    "evidence_id": _clean_text(fact.get("evidence_id"))
                    if isinstance(fact, dict)
                    else None,
                }
                for fact in raw_facts
            ]
        else:
            _add_gap(out, "fact_count", "V3 assessment.facts 不是列表，事实条数不可用")
    else:
        _add_gap(out, "fact_count", "V3 assessment 缺少 facts 字段")

    creative_raw = record.get("creative")
    if isinstance(creative_raw, list):
        creative = _json_obj(creative_raw[-1]) if creative_raw else {}
    else:
        creative = _json_obj(creative_raw)
    creative = creative or None
    review_status = _clean_text((creative or {}).get("review_status"))
    verdict = _clean_text(assessment.get("verdict"))
    out["status"] = {
        "raw": review_status or None,
        "field": "creative.review_status" if review_status else None,
        "review_state": STATUS_REVIEW_STATE.get(review_status or ""),
        "note": (
            f"assessment.verdict={verdict or '—'}（事件相关性判定，不是交付状态）"
            if verdict
            else "无 verdict"
        ),
    }
    if not review_status:
        _add_gap(out, "status", "V3 生产记录没有交付级 status；creative.review_status 缺失")

    out["checks"] = {"passed": None, "total": None, "detail": None, "flag": None, "field": None}
    _add_gap(out, "checks_passed", "V3 生产包没有 checks 字段（V3 交付契约不做自动检查项）")

    run_usage = record.get("run_usage") if isinstance(record.get("run_usage"), dict) else {}
    token_total = 0.0
    for usage in run_usage.values():
        if isinstance(usage, dict):
            tokens = _number(usage.get("total_tokens"))
            if tokens is not None:
                token_total += tokens
    out["cost"] = {
        "value": None,
        "tokens": int(token_total) if token_total else None,
        "note": (
            f"V3 生产库不记录金额成本；run.usage 合计 total_tokens={int(token_total)}"
            if token_total
            else "V3 生产库不记录金额成本；事件包里没有 run.usage token 用量"
        ),
    }
    _add_gap(out, "cost", "V3 生产库不记录金额成本（run.usage 只有 token 用量）")

    latency_seconds = _number(record.get("latency_seconds"))
    out["latency"] = {
        "seconds": latency_seconds,
        "note": "V3 creative run 墙钟时长（run.created_at → finished_at），覆盖整条 run，不是单次模型调用",
    }
    if latency_seconds is None:
        _add_gap(out, "latency", "V3 事件包没有可用的 run 起止时间")

    evidence_urls = record.get("evidence_urls")
    if isinstance(evidence_urls, list):
        urls: list[str] = []
        for candidate in evidence_urls:
            normalized = normalize_url(candidate)
            if normalized and normalized not in urls:
                urls.append(normalized)
        out["sources"] = {
            "urls": urls,
            "count": len(urls) if urls else None,
            "basis": "evidence_urls（由 evidence.evidence_id → evidence.url 解析）",
        }
        if not urls:
            _add_gap(out, "source_count", "V3 evidence_urls 为空，来源 URL 不可用")
        elif "evidence_urls" in record and not all(
            _clean_text(item) for item in evidence_urls
        ):
            _add_gap(out, "source_count", "V3 evidence_urls 含空值，来源数只能作为下限")
    else:
        evidence_ids = assessment.get("evidence_ids")
        out["sources"] = {
            "urls": [],
            "count": None,
            "basis": "evidence_ids_only（JSON 输入没有解析后的 URL）",
        }
        if isinstance(evidence_ids, list) and evidence_ids:
            _add_gap(
                out,
                "source_count",
                f"V3 记录只有 {len(evidence_ids)} 个 evidence_id，没有来源 URL；"
                "需经 --v3-db 从 evidence 表解析",
            )
        else:
            _add_gap(out, "source_count", "V3 记录既无 evidence_urls 也无 evidence_ids")

    deliverables = (creative or {}).get("deliverables")
    if isinstance(deliverables, list):
        out["deliverables"] = {
            "count": len(deliverables),
            "kinds": [
                _clean_text(item.get("kind")) or "unknown"
                for item in deliverables
                if isinstance(item, dict)
            ],
        }
    else:
        materials = record.get("materials")
        if isinstance(materials, list):
            out["deliverables"] = {
                "count": len(materials),
                "kinds": [
                    _clean_text(item.get("kind")) or "unknown"
                    for item in materials
                    if isinstance(item, dict)
                ],
            }
        else:
            _add_gap(out, "deliverables", "V3 记录没有 creative.deliverables 或 materials")
    return out


def _normalize_v3_experiment(record: dict[str, Any]) -> dict[str, Any]:
    out = _empty_record("v3")
    out["shape"] = "v3_experiment_delivery"
    out["fixture"] = bool(record.get("_fixture"))

    response = record.get("response") if isinstance(record.get("response"), dict) else {}
    result = response.get("result") if isinstance(response.get("result"), dict) else {}
    out["event"] = {
        "event_id": _clean_text(record.get("case_id") or record.get("event_id")),
        "title": _clean_text(record.get("title") or result.get("headline")),
        "url": _clean_text(record.get("url")),
        "url_basis": "record.url" if _clean_text(record.get("url")) else None,
        "source": "V3 实验 delivery 调用（benchmark，不是生产交付）",
        "published_at": _clean_text(record.get("as_of")),
    }
    intelligence_lines = result.get("intelligence")
    if isinstance(intelligence_lines, list):
        summary = "\n".join(
            line for line in (_clean_text(item) for item in intelligence_lines) if line
        )
    else:
        summary = None
    out["intelligence"] = {
        "headline": _clean_text(result.get("headline")),
        "one_line": _clean_text(result.get("one_line")),
        "summary": summary,
        "why_taptap": None,
    }

    claims = result.get("claims")
    if isinstance(claims, list):
        facts = []
        for claim in claims:
            if not isinstance(claim, dict):
                continue
            quotes: list[str] = []
            urls: list[str] = []
            citations = claim.get("citations")
            if isinstance(citations, list):
                for citation in citations:
                    if not isinstance(citation, dict):
                        continue
                    quote = _clean_text(citation.get("quote"))
                    url = normalize_url(citation.get("url"))
                    if quote:
                        quotes.append(quote)
                    if url and url not in urls:
                        urls.append(url)
            facts.append(
                {
                    "text": _clean_text(claim.get("text")),
                    "quote": quotes[0] if quotes else None,
                    "citation_urls": urls,
                }
            )
        out["facts"] = facts
    else:
        _add_gap(out, "fact_count", "V3 实验 delivery 结果缺少 claims 字段")

    decision = _clean_text(result.get("decision"))
    out["status"] = {
        "raw": decision,
        "field": "decision",
        "review_state": None,
        "note": f"decision_reason={_clean_text(result.get('decision_reason')) or '—'}",
    }
    if not decision:
        _add_gap(out, "status", "V3 实验 delivery 缺少 decision 字段")

    out["checks"] = {"passed": None, "total": None, "detail": None, "flag": None, "field": None}
    _add_gap(out, "checks_passed", "V3 实验 delivery 没有 checks 字段")

    reported_cost = _number(response.get("reported_cost"))
    cost_status = _clean_text(response.get("cost_status"))
    usage = response.get("usage") if isinstance(response.get("usage"), dict) else {}
    tokens = _number(usage.get("total_tokens"))
    out["cost"] = {
        "value": reported_cost,
        "tokens": int(tokens) if tokens is not None else None,
        "note": (
            f"response.reported_cost；cost_status={cost_status or '—'}；"
            f"total_tokens={int(tokens) if tokens is not None else '—'}"
            + (
                "（reported_cost=0 可能表示免费额度/未计费，不等同真实零成本）"
                if reported_cost == 0
                else ""
            )
        ),
    }
    if reported_cost is None:
        _add_gap(
            out,
            "cost",
            f"V3 实验调用未报告金额（cost_status={cost_status or 'unknown'}），只有 token 用量",
        )

    seconds = _number(record.get("seconds"))
    if seconds is None:
        seconds = _number(response.get("seconds"))
    out["latency"] = {
        "seconds": seconds,
        "note": "V3 实验调用墙钟时间（单次调用，不覆盖整条流水线）",
    }
    if seconds is None:
        _add_gap(out, "latency", "V3 实验调用没有 seconds 字段")

    urls: list[str] = []
    if out["facts"]:
        for fact in out["facts"]:
            for url in fact.get("citation_urls") or []:
                if url not in urls:
                    urls.append(url)
    out["sources"] = {
        "urls": urls,
        "count": len(urls) if urls else None,
        "basis": "claims[].citations[].url（去重）",
    }
    if not urls:
        _add_gap(out, "source_count", "V3 实验 delivery 的 citations 里没有可用 URL")

    materials = result.get("materials")
    if isinstance(materials, list):
        out["deliverables"] = {"count": len(materials), "kinds": ["material"]}
    else:
        _add_gap(out, "deliverables", "V3 实验 delivery 缺少 materials 字段")
    return out


def normalize_v3(record: dict[str, Any], *, source_path: str | None = None) -> dict[str, Any]:
    shape = detect_shape(record)
    if shape == "v3_normalized":
        normalized = dict(record)
        normalized["source_path"] = source_path
        return normalized
    if shape not in {"v3_event_bundle", "v3_experiment_delivery"}:
        raise UsageError(f"这不是 V3 记录（检测为 {shape}）")

    if shape == "v3_event_bundle":
        normalized = _normalize_v3_bundle(record)
    else:
        normalized = _normalize_v3_experiment(record)
    normalized["source_path"] = source_path
    return normalized


def normalize_v4(record: dict[str, Any], *, source_path: str | None = None) -> dict[str, Any]:
    shape = detect_shape(record)
    if shape == "v4_normalized":
        normalized = dict(record)
        normalized["source_path"] = source_path
        return normalized
    if shape != "v4_delivery":
        raise UsageError(f"这不是 V4 delivery 记录（检测为 {shape}）")
    normalized = _normalize_v4(record)
    normalized["source_path"] = source_path
    return normalized


# ---------------------------------------------------------------------------
# V3 SQLite loader (read-only)
# ---------------------------------------------------------------------------


def _connect_ro(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise UsageError(f"V3 数据库不存在：{path}")
    uri = path.resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def load_v3_event_bundle(db_path: Path, event_id: str) -> dict[str, Any]:
    """Read one V3 event + its latest creative + materials, resolving source URLs.

    The connection is opened with ``mode=ro``; this function never writes.
    """
    conn = _connect_ro(Path(db_path))
    try:
        row = conn.execute(
            "select event_id, title, created_at, verdict, assessment from event where event_id = ?",
            (event_id,),
        ).fetchone()
        if row is None:
            raise UsageError(f"V3 event 不存在：{event_id}")
        assessment = _json_obj(row["assessment"])

        creative_rows = conn.execute(
            "select creative_id, run_id, payload, created_at from creative "
            "where event_id = ? order by created_at",
            (event_id,),
        ).fetchall()
        creative = _json_obj(creative_rows[-1]["payload"]) if creative_rows else None
        if creative is not None:
            creative = dict(creative)
            creative["creative_id"] = creative_rows[-1]["creative_id"]

        run_ids = sorted({row["run_id"] for row in creative_rows if row["run_id"]})
        run_usage: dict[str, Any] = {}
        run_durations: list[float] = []
        for run_id in run_ids:
            run_row = conn.execute(
                "select usage, created_at, finished_at from run where run_id = ?",
                (run_id,),
            ).fetchone()
            if run_row is None:
                continue
            run_usage[run_id] = _json_obj(run_row["usage"])
            duration = _seconds_between(run_row["created_at"], run_row["finished_at"])
            if duration is not None:
                run_durations.append(duration)

        material_rows = conn.execute(
            "select material_id, kind, origin, title, rights_status from material "
            "where event_id = ? order by material_id",
            (event_id,),
        ).fetchall()
        materials = [dict(material) for material in material_rows]

        evidence_ids = [
            evidence_id
            for evidence_id in (assessment.get("evidence_ids") or [])
            if isinstance(evidence_id, str) and evidence_id
        ]
        evidence_urls: list[str] = []
        if evidence_ids:
            placeholders = ",".join("?" for _ in evidence_ids)
            for evidence_row in conn.execute(
                f"select url from evidence where evidence_id in ({placeholders})",
                evidence_ids,
            ):
                if evidence_row["url"]:
                    evidence_urls.append(evidence_row["url"])
    finally:
        conn.close()

    return {
        "event_id": row["event_id"],
        "title": row["title"],
        "url": evidence_urls[0] if evidence_urls else None,
        "url_basis": "first_evidence_url" if evidence_urls else None,
        "published_at": row["created_at"],
        "verdict": row["verdict"],
        "assessment": assessment,
        "creative": creative,
        "materials": materials,
        "evidence_urls": evidence_urls,
        "run_usage": run_usage,
        "latency_seconds": max(run_durations) if run_durations else None,
        "_source": f"sqlite://{Path(db_path).as_posix()}#{event_id}",
        "_creative_count": len(creative_rows),
    }


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------


def _both_not_none(left: Any, right: Any) -> bool:
    return left is not None and right is not None


def _numeric_delta(left: float | None, right: float | None) -> float | None:
    if left is None or right is None:
        return None
    return right - left


def _same_event(v3: dict[str, Any], v4: dict[str, Any]) -> dict[str, Any]:
    v3_url = normalize_url(v3["event"]["url"])
    v4_url = normalize_url(v4["event"]["url"])
    v3_title = normalize_title(v3["event"]["title"])
    v4_title = normalize_title(v4["event"]["title"])
    by_url = bool(v3_url and v4_url and v3_url == v4_url)
    by_title = bool(v3_title and v4_title and v3_title == v4_title)
    matched = by_url or by_title
    if matched:
        note = "按 " + "、".join(
            name for name, flag in (("URL", by_url), ("标题", by_title)) if flag
        ) + " 命中同一事件"
    elif v3_url and v4_url:
        note = "URL 与标题均不一致，不能确认是同一事件"
    else:
        note = "至少一侧缺少 URL/标题，无法确认是同一事件"
    return {
        "matched": matched,
        "by_url": by_url,
        "by_title": by_title,
        "v3_url": v3["event"]["url"],
        "v4_url": v4["event"]["url"],
        "v3_title": v3["event"]["title"],
        "v4_title": v4["event"]["title"],
        "note": note,
    }


def _metric(
    label: str,
    v3_value: Any,
    v4_value: Any,
    *,
    comparable: bool,
    delta: float | None = None,
    equal: bool | None = None,
    note: str | None = None,
    display_v3: str | None = None,
    display_v4: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "label": label,
        "v3": v3_value,
        "v4": v4_value,
        "comparable": bool(comparable),
        "delta": delta,
        "equal": equal,
        "note": note,
    }
    if display_v3 is not None:
        entry["display_v3"] = display_v3
    if display_v4 is not None:
        entry["display_v4"] = display_v4
    entry.update(extra)
    return entry


def _checks_display(record: dict[str, Any]) -> str | None:
    checks = record["checks"]
    if checks.get("passed") is None or checks.get("total") is None:
        return None
    return f"{checks['passed']}/{checks['total']}"


def _quote_support_count(facts: list[dict[str, Any]] | None) -> int | None:
    if facts is None:
        return None
    return sum(1 for fact in facts if fact.get("quote"))


def compare_records(
    v3_raw: dict[str, Any],
    v4_raw: dict[str, Any],
    *,
    mode: str,
    v3_source: str | None = None,
    v4_source: str | None = None,
) -> dict[str, Any]:
    """Normalize both records, compute comparable metrics, list gaps."""
    if mode not in {"real", "fixture"}:
        raise UsageError(f"未知模式：{mode}")

    v3 = normalize_v3(v3_raw, source_path=v3_source)
    v4 = normalize_v4(v4_raw, source_path=v4_source)
    fixture_inputs = bool(v3.get("fixture") or v4.get("fixture"))
    effective_mode = "fixture_demo" if (mode == "fixture" or fixture_inputs) else "real"
    same_event = _same_event(v3, v4)

    v3_facts = v3["facts"]
    v4_facts = v4["facts"]
    v3_quote_support = _quote_support_count(v3_facts)
    v4_quote_support = _quote_support_count(v4_facts)
    v3_sources = v3["sources"]["count"]
    v4_sources = v4["sources"]["count"]
    v3_checks = _checks_display(v3)
    v4_checks = _checks_display(v4)

    metrics: dict[str, dict[str, Any]] = {}
    metrics["title"] = _metric(
        "标题",
        v3["event"]["title"],
        v4["event"]["title"],
        comparable=bool(v3["event"]["title"] and v4["event"]["title"]),
        equal=(
            normalize_title(v3["event"]["title"]) == normalize_title(v4["event"]["title"])
            if v3["event"]["title"] and v4["event"]["title"]
            else None
        ),
        note="仅作展示与事件匹配辅助；V3/V4 标题措辞不要求一致",
    )
    metrics["source_url"] = _metric(
        "来源 URL",
        v3["event"]["url"],
        v4["event"]["url"],
        comparable=bool(v3["event"]["url"] and v4["event"]["url"]),
        equal=(
            normalize_url(v3["event"]["url"]) == normalize_url(v4["event"]["url"])
            if v3["event"]["url"] and v4["event"]["url"]
            else None
        ),
        note=(
            "规范化后比较（去 query/fragment/尾斜杠，host 大小写不敏感）；"
            f"V3 URL 口径={v3['event'].get('url_basis') or '—'}，"
            f"V4 URL 口径={v4['event'].get('url_basis') or '—'}"
        ),
    )
    metrics["fact_count"] = _metric(
        "事实条数",
        len(v3_facts) if v3_facts is not None else None,
        len(v4_facts) if v4_facts is not None else None,
        comparable=_both_not_none(v3_facts, v4_facts),
        delta=(
            _numeric_delta(len(v3_facts), len(v4_facts))
            if v3_facts is not None and v4_facts is not None
            else None
        ),
        note=(
            "V3: assessment.facts；V4: intelligence.facts"
            if v3["shape"] == "v3_event_bundle"
            else "V3: 实验 delivery 的 claims；V4: intelligence.facts"
        )
        + "；缺失记 null，不记 0",
    )
    metrics["quote_support_count"] = _metric(
        "引文支持数",
        v3_quote_support,
        v4_quote_support,
        comparable=_both_not_none(v3_quote_support, v4_quote_support),
        delta=_numeric_delta(v3_quote_support, v4_quote_support),
        note="逐条事实/claim 中 quote 非空的数量；两侧口径一致（不直接采用 V4 自带 quote_supported）",
        v3_total=len(v3_facts) if v3_facts is not None else None,
        v4_total=len(v4_facts) if v4_facts is not None else None,
    )
    metrics["source_count"] = _metric(
        "来源数",
        v3_sources,
        v4_sources,
        comparable=_both_not_none(v3_sources, v4_sources),
        delta=_numeric_delta(v3_sources, v4_sources),
        note=f"V3 口径：{v3['sources']['basis']}；V4 口径：{v4['sources']['basis']}",
    )
    metrics["status"] = _metric(
        "状态",
        v3["status"]["raw"],
        v4["status"]["raw"],
        comparable=False,
        equal=None,
        note=(
            f"两侧状态词表不同：V3={v3['status']['field'] or '—'}"
            f"({v3['status']['raw'] or '缺失'})，"
            f"V4=status({v4['status']['raw'] or '缺失'})。"
            "V3 review_status 与 V4 needs_review/draft 不等价，不能判相等"
        ),
        v3_review_state=v3["status"]["review_state"],
        v4_review_state=v4["status"]["review_state"],
    )
    metrics["checks_passed"] = _metric(
        "检查项通过数",
        v3["checks"]["passed"],
        v4["checks"]["passed"],
        comparable=_both_not_none(v3["checks"]["passed"], v4["checks"]["passed"]),
        delta=_numeric_delta(v3["checks"]["passed"], v4["checks"]["passed"]),
        note="V3 无自动检查项；V4 为 checks.checks 中 true 的条数",
        display_v3=v3_checks,
        display_v4=v4_checks,
        v3_total=v3["checks"]["total"],
        v4_total=v4["checks"]["total"],
    )
    metrics["cost"] = _metric(
        "成本",
        v3["cost"]["value"],
        v4["cost"]["value"],
        comparable=_both_not_none(v3["cost"]["value"], v4["cost"]["value"]),
        delta=_numeric_delta(v3["cost"]["value"], v4["cost"]["value"]),
        note=f"V3：{v3['cost']['note']}；V4：{v4['cost']['note']}",
        v3_tokens=v3["cost"].get("tokens"),
        v4_tokens=v4["cost"].get("tokens"),
    )
    metrics["latency"] = _metric(
        "延迟（秒）",
        v3["latency"]["seconds"],
        v4["latency"]["seconds"],
        comparable=_both_not_none(v3["latency"]["seconds"], v4["latency"]["seconds"]),
        delta=_numeric_delta(v3["latency"]["seconds"], v4["latency"]["seconds"]),
        note=f"V3：{v3['latency']['note']}；V4：{v4['latency']['note']}",
    )

    # ------------------------------------------------------------------
    # Incomparable list: every gap, plus semantic (status) differences.
    # ------------------------------------------------------------------
    incomparable: list[dict[str, Any]] = []
    seen_fields: set[str] = set()

    def add_incomparable(field: str, reason: str, *, kind: str = "field_gap") -> None:
        if field in seen_fields:
            return
        seen_fields.add(field)
        entry: dict[str, Any] = {
            "field": field,
            "label": metrics[field]["label"] if field in metrics else field,
            "v3": metrics[field]["v3"] if field in metrics else None,
            "v4": metrics[field]["v4"] if field in metrics else None,
            "reason": reason,
            "kind": kind,
            "blocking": kind == "event_mismatch",
        }
        if field in metrics:
            for side in ("v3", "v4"):
                display_key = f"display_{side}"
                if display_key in metrics[field]:
                    entry[display_key] = metrics[field][display_key]
        incomparable.append(entry)

    if not same_event["matched"]:
        add_incomparable(
            "same_event",
            f"{same_event['note']}；字段级结果不能作为影子对照结论",
            kind="event_mismatch",
        )

    for field in METRIC_FIELDS:
        if field == "status":
            continue
        if not metrics[field]["comparable"]:
            reasons = [
                gap["reason"]
                for gap in (v3["gaps"] + v4["gaps"])
                if gap["field"] == field
            ]
            if not reasons:
                reasons = [f"两侧至少一侧缺少 {field} 可比数据"]
            add_incomparable(field, "；".join(dict.fromkeys(reasons)))
    if not metrics["status"]["comparable"]:
        add_incomparable("status", metrics["status"]["note"], kind="semantics")

    comparable_count = sum(1 for metric in metrics.values() if metric["comparable"])
    blocking_issues = [item["reason"] for item in incomparable if item["blocking"]]

    if effective_mode == "fixture_demo":
        mode_label = FIXTURE_LABEL
        claim = "仅完成工具链演示，不能宣称影子运行完成"
    elif same_event["matched"]:
        mode_label = "真实对照（字段级）"
        claim = "可宣称同一事件的字段级对照；不代表业务效果或质量结论"
    else:
        mode_label = "真实记录，但事件不一致"
        claim = "不能宣称影子对照完成（事件未对齐）"

    return {
        "schema": SCHEMA,
        "generated_at": _now(),
        "mode": effective_mode,
        "mode_label": mode_label,
        "claim_allowed": claim,
        "same_event": same_event,
        "inputs": {
            "v3": {"source": v3.get("source_path"), "shape": v3["shape"]},
            "v4": {"source": v4.get("source_path"), "shape": v4["shape"]},
        },
        "normalized": {"v3": v3, "v4": v4},
        "metrics": metrics,
        "incomparable": incomparable,
        "summary": {
            "metrics_total": len(metrics),
            "metrics_comparable": comparable_count,
            "metrics_incomparable": len(metrics) - comparable_count,
            "incomparable_fields": [item["field"] for item in incomparable],
            "blocking_issues": blocking_issues,
            "claim_allowed": claim,
        },
    }


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def _display(entry: dict[str, Any], side: str) -> str:
    key = f"display_{side}"
    if key in entry:
        return str(entry[key])
    value = entry[side]
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return f"{value:.4g}"
    text = str(value)
    return text.replace("|", "\\|").replace("\n", " ")


def _display_delta(entry: dict[str, Any]) -> str:
    delta = entry.get("delta")
    if delta is None:
        return "—"
    if isinstance(delta, float) and delta.is_integer():
        delta = int(delta)
    return f"{delta:+g}" if delta else "0"


def _banner(result: dict[str, Any]) -> list[str]:
    if result["mode"] == "fixture_demo":
        return [
            f"> ⚠️ **{FIXTURE_LABEL}（fixture）**",
            ("> 本报告使用仓库内合成数据（`https://example.invalid/...`）验证工具链路，"
            "**不代表任何真实 V3/V4 产物对比结论，也不能宣称影子运行完成**。"),
            "",
        ]
    if result["same_event"]["matched"]:
        return [
            "> ✅ **真实对照（字段级）**",
            f"> {result['same_event']['note']}；结论仅覆盖字段可比性，不代表业务效果。",
            "",
        ]
    return [
        "> ⚠️ **不是有效影子对照**",
        (f"> {result['same_event']['note']}；本报告只展示字段级归一化结果，"
        "**不能作为影子对照结论**。"),
        "",
    ]


def render_report(result: dict[str, Any]) -> str:
    lines = [
        "# V3/V4 影子对照报告",
        "",
        f"- 生成时间：{result['generated_at']}",
        f"- 模式：**{result['mode_label']}**（`{result['mode']}`）",
        f"- 结论口径：{result['claim_allowed']}",
        "",
    ]
    lines.extend(_banner(result))
    lines += [
        "## 输入",
        "",
        (f"- V3：`{result['inputs']['v3']['source'] or '（未提供路径）'}`"
        f"（shape=`{result['inputs']['v3']['shape']}`）"),
        (f"- V4：`{result['inputs']['v4']['source'] or '（未提供路径）'}`"
        f"（shape=`{result['inputs']['v4']['shape']}`）"),
        "",
        "## 同一事件判定",
        "",
        (f"- 命中：**{'是' if result['same_event']['matched'] else '否'}**"
        f"（URL：{'是' if result['same_event']['by_url'] else '否'}，"
        f"标题：{'是' if result['same_event']['by_title'] else '否'}）"),
        f"- V3 标题：{result['same_event']['v3_title'] or '—'}",
        f"- V4 标题：{result['same_event']['v4_title'] or '—'}",
        f"- V3 URL：{result['same_event']['v3_url'] or '—'}",
        f"- V4 URL：{result['same_event']['v4_url'] or '—'}",
        f"- 说明：{result['same_event']['note']}",
        "",
        "## 指标对照",
        "",
        "| 指标 | V3 | V4 | 可比 | 差值（V4−V3） | 说明 |",
        "| --- | --- | --- | :---: | ---: | --- |",
    ]
    for field in METRIC_FIELDS:
        entry = result["metrics"][field]
        lines.append(
            f"| {entry['label']} | {_display(entry, 'v3')} | {_display(entry, 'v4')} | "
            f"{'是' if entry['comparable'] else '否'} | {_display_delta(entry)} | "
            f"{entry['note'] or '—'} |"
        )

    lines += [
        "",
        "## 不可比项（显式列出，缺失不当 0）",
        "",
        "| 字段 | V3 | V4 | 类型 | 原因 |",
        "| --- | --- | --- | --- | --- |",
    ]
    if result["incomparable"]:
        for item in result["incomparable"]:
            lines.append(
                f"| `{item['field']}` | {_display(item, 'v3')} | {_display(item, 'v4')} | "
                f"{item['kind']} | {item['reason']} |"
            )
    else:
        lines.append("| — | — | — | — | 无 |")

    summary = result["summary"]
    lines += [
        "",
        "## 小结",
        "",
        (f"- 可比指标：**{summary['metrics_comparable']} / {summary['metrics_total']}**；"
        f"不可比 **{summary['metrics_incomparable']}** 项"),
        f"- 不可比字段：{', '.join(f'`{field}`' for field in summary['incomparable_fields']) or '无'}",
    ]
    if summary["blocking_issues"]:
        lines.append("- 阻断项：")
        for issue in summary["blocking_issues"]:
            lines.append(f"  - {issue}")
    lines += [
        "",
        ("> 说明：事实条数/引文支持数/来源数只反映**结构数量**，不代表事实正确性、"
        "来源质量或创意质量；状态与检查项在 V3/V4 之间口径不同，不能直接判等。"),
        "",
        "## 复现",
        "",
        "```bash",
        "python scripts/v3_v4_shadow_compare.py --v3 <v3.json> --v4 <v4.json>",
        "# 或从 V3 库读取（只读）",
        "python scripts/v3_v4_shadow_compare.py --v3-db data/v3/agent.sqlite3 \\",
        "    --v3-event event_<hash> --v4 data/v4/deliveries/<event>/delivery.json",
        "# fixture 演示",
        "python scripts/v3_v4_shadow_compare.py --fixture",
        "```",
        "",
    ]
    return "\n".join(lines)


def write_outputs(result: dict[str, Any], out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    compare_path = out_dir / "compare.json"
    report_path = out_dir / "report.md"
    compare_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    report_path.write_text(render_report(result) + "\n", encoding="utf-8")
    return compare_path, report_path


# ---------------------------------------------------------------------------
# Synthetic fixtures (clearly fake, for tool-chain demonstration only)
# ---------------------------------------------------------------------------

FIXTURE_EVENT_ID = "fixture_event_001"
FIXTURE_TITLE = "【合成 fixture】示例游戏新版本前瞻"
FIXTURE_URL = "https://example.invalid/fixture/event-001"

FIXTURE_V3 = {
    "_fixture": True,
    "_fixture_label": FIXTURE_LABEL,
    "event_id": FIXTURE_EVENT_ID,
    "title": FIXTURE_TITLE,
    "url": FIXTURE_URL,
    "published_at": "2026-12-01T10:00:00+08:00",
    "assessment": {
        "title": FIXTURE_TITLE,
        "verdict": "related",
        "summary": "合成 fixture：仅用于演示 V3 生产事件包的归一化，不是真实数据。",
        "facts": [
            {"evidence_id": "evidence_fixture_1", "quote": "示例引文一：版本将于 12 月上线。"},
            {"evidence_id": "evidence_fixture_2", "quote": "示例引文二：新增两张地图。"},
            {"evidence_id": "evidence_fixture_3", "quote": ""},
        ],
        "unknowns": ["合成 fixture 的 unknowns 占位。"],
        "evidence_ids": [
            "evidence_fixture_1",
            "evidence_fixture_2",
            "evidence_fixture_3",
        ],
    },
    "creative": {
        "title": "【合成 fixture】示例创意草案",
        "hook": "合成 hook",
        "copy": "合成文案，不对应任何真实游戏或事件。",
        "review_status": "unreviewed",
        "readiness": "unreviewed_draft",
        "deliverables": [
            {"kind": "copy", "title": "合成传播文案"},
            {"kind": "script", "title": "合成短视频脚本"},
            {"kind": "visual_brief", "title": "合成视觉说明"},
            {"kind": "production_checklist", "title": "合成执行清单"},
        ],
    },
    "materials": [
        {"kind": "copy", "origin": "original", "title": "合成传播文案"},
        {"kind": "script", "origin": "original", "title": "合成短视频脚本"},
        {"kind": "visual_brief", "origin": "original", "title": "合成视觉说明"},
        {"kind": "production_checklist", "origin": "original", "title": "合成执行清单"},
    ],
    "evidence_urls": [
        "https://example.invalid/fixture/source-a",
        "https://example.invalid/fixture/source-b",
    ],
}

FIXTURE_V4 = {
    "_fixture": True,
    "_fixture_label": FIXTURE_LABEL,
    "schema": "v4-delivery-v0.1",
    "event": {
        "event_id": FIXTURE_EVENT_ID,
        "title": FIXTURE_TITLE,
        "url": FIXTURE_URL,
        "source": "合成 fixture 来源（example.invalid）",
        "published_at": "2026-12-01T10:00:00+08:00",
    },
    "intelligence": {
        "headline": "合成 fixture 标题",
        "one_line": "合成 fixture 一句话",
        "summary": "合成 fixture：仅用于演示 V4 交付的归一化，不是真实数据。",
        "why_taptap": "合成 fixture 占位。",
        "facts": [
            {"text": "合成事实一", "quote": "示例引文一：版本将于 12 月上线。"},
            {"text": "合成事实二", "quote": "示例引文二：新增两张地图。"},
            {"text": "合成事实三", "quote": "示例引文三：活动持续两周。"},
            {"text": "合成事实四", "quote": "示例引文四：新增一名角色。"},
        ],
        "unknowns": ["合成 fixture 的 unknowns 占位。"],
        "watch_next": ["合成 fixture 的后续观察占位。"],
    },
    "material": {
        "title": "合成 fixture 素材",
        "channel": "社区动态",
        "draft": "合成 fixture 素材草案。",
        "usage_boundary": "仅用于工具演示。",
    },
    "growth_creative": {
        "title": "合成 fixture 增长创意",
        "hook": "合成 hook",
        "copy_draft": "合成文案，不对应任何真实游戏或事件。",
        "status": "draft_needs_operational_confirmation",
        "usage": {"prompt_tokens": 400, "completion_tokens": 800, "total_tokens": 1200, "cost": 0.0},
    },
    "checks": {
        "checks": {
            "intelligence": True,
            "material": True,
            "growth_creative": True,
            "facts_have_quotes": True,
            "quote_support": True,
            "unknowns_present": True,
            "creative_has_boundary": True,
            "human_review": False,
        },
        "passed": False,
        "quote_supported": 4,
        "quote_total": 4,
    },
    "evidence": {
        "source_url": FIXTURE_URL,
        "article_title": FIXTURE_TITLE,
        "fetched_at": "2026-12-01T10:05:00+08:00",
    },
    "review": {
        "status": "needs_review",
        "reviewer": None,
        "reviewed_at": None,
        "note": "合成 fixture。",
    },
    "status": "needs_review",
    "note": "合成 fixture，仅用于工具演示，不是真实对照。",
}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="V3/V4 影子对照（只读、离线）：输出 compare.json + report.md"
    )
    parser.add_argument("--v3", type=Path, help="V3 记录 JSON（生产事件包或实验 delivery 调用）")
    parser.add_argument("--v4", type=Path, help="V4 delivery.json")
    parser.add_argument("--v3-db", type=Path, help="V3 SQLite（只读）；需配合 --v3-event")
    parser.add_argument("--v3-event", help="V3 event_id（配合 --v3-db 从库里读取）")
    parser.add_argument(
        "--fixture",
        action="store_true",
        help=f"使用仓库内合成 fixture 演示（标注「{FIXTURE_LABEL}」）",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"输出目录（默认 {DEFAULT_OUT_DIR}）",
    )
    return parser


def run(
    v3_record: dict[str, Any],
    v4_record: dict[str, Any],
    *,
    mode: str,
    v3_source: str | None,
    v4_source: str | None,
    out_dir: Path,
) -> dict[str, Any]:
    result = compare_records(
        v3_record,
        v4_record,
        mode=mode,
        v3_source=v3_source,
        v4_source=v4_source,
    )
    write_outputs(result, out_dir)
    return result


def main(argv: Iterable[str] | None = None) -> int:
    _utf8_stdout()
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        if args.fixture:
            if args.v3 or args.v4 or args.v3_db or args.v3_event:
                raise UsageError("--fixture 不能与 --v3/--v4/--v3-db/--v3-event 同时使用")
            v3_record, v4_record = FIXTURE_V3, FIXTURE_V4
            mode = "fixture"
            v3_source, v4_source = "builtin:fixture:v3", "builtin:fixture:v4"
        else:
            if not args.v4:
                raise UsageError("缺少 --v4 delivery.json")
            if args.v3:
                if args.v3_db or args.v3_event:
                    raise UsageError("--v3 与 --v3-db/--v3-event 只能二选一")
                v3_record = load_json(args.v3)
                v3_source = str(args.v3)
            elif args.v3_db and args.v3_event:
                v3_record = load_v3_event_bundle(args.v3_db, args.v3_event)
                v3_source = f"{args.v3_db}#{args.v3_event}"
            else:
                raise UsageError(
                    "需要 --v3 <json> + --v4 <json>，或 --v3-db <sqlite> --v3-event <id> + --v4 <json>"
                )
            v4_record = load_json(args.v4)
            v4_source = str(args.v4)
            mode = "real"

        result = run(
            v3_record,
            v4_record,
            mode=mode,
            v3_source=v3_source,
            v4_source=v4_source,
            out_dir=args.out_dir,
        )
    except UsageError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except sqlite3.Error as exc:
        print(f"error: 读取 V3 数据库失败：{exc}", file=sys.stderr)
        return 2

    same_event = result["same_event"]
    print(f"mode: {result['mode']}（{result['mode_label']}）")
    print(
        "same event:",
        "yes" if same_event["matched"] else "no",
        f"(url={same_event['by_url']}, title={same_event['by_title']})",
    )
    print(
        "metrics comparable:",
        f"{result['summary']['metrics_comparable']}/{result['summary']['metrics_total']}",
    )
    print("incomparable:", ", ".join(result["summary"]["incomparable_fields"]) or "none")
    print("claim:", result["claim_allowed"])
    print("out:", args.out_dir)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
