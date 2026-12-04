"""Offline tests for the V3/V4 shadow comparison tool.

Run with::

    python -m unittest scripts.tests.test_v3_v4_shadow_compare

The tests never touch the network, models or a writable application database.
The only SQLite file used is a temporary fixture created inside the test.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts import v3_v4_shadow_compare as mod

# ---------------------------------------------------------------------------
# Builders (synthetic, no real event data)
# ---------------------------------------------------------------------------


def v4_record(**overrides):
    record = {
        "schema": "v4-delivery-v0.1",
        "event": {
            "event_id": "evt_synthetic",
            "title": "合成事件标题",
            "url": "https://example.test/event/1",
            "source": "合成来源",
            "published_at": "2026-12-01T10:00:00+08:00",
        },
        "intelligence": {
            "headline": "合成标题",
            "one_line": "合成一句话",
            "summary": "合成摘要",
            "why_taptap": "合成判断",
            "facts": [
                {"text": "事实一", "quote": "引文一"},
                {"text": "事实二", "quote": "引文二"},
            ],
            "unknowns": [],
            "watch_next": [],
        },
        "material": {
            "title": "合成素材",
            "channel": "社区动态",
            "draft": "合成素材草案",
            "usage_boundary": "仅用于测试",
        },
        "growth_creative": {
            "title": "合成创意",
            "hook": "合成 hook",
            "copy_draft": "合成文案",
            "status": "draft_needs_operational_confirmation",
            "usage": {"total_tokens": 100, "cost": 0.0},
        },
        "checks": {
            "checks": {"a": True, "b": True},
            "passed": True,
            "quote_supported": 2,
            "quote_total": 2,
        },
        "evidence": {"source_url": "https://example.test/event/1"},
        "review": {"status": "needs_review"},
        "status": "needs_review",
    }
    record.update(copy.deepcopy(overrides))
    return record


def v3_bundle(**overrides):
    record = {
        "event_id": "event_synthetic",
        "title": "合成事件标题",
        "url": "https://example.test/event/1",
        "published_at": "2026-12-01T10:00:00+08:00",
        "assessment": {
            "title": "合成事件标题",
            "verdict": "related",
            "summary": "合成摘要",
            "facts": [
                {"evidence_id": "e1", "quote": "引文一"},
                {"evidence_id": "e2", "quote": "引文二"},
                {"evidence_id": "e3", "quote": ""},
            ],
            "unknowns": ["合成未知"],
            "evidence_ids": ["e1", "e2", "e3"],
        },
        "creative": {
            "title": "合成创意",
            "hook": "合成 hook",
            "copy": "合成文案",
            "review_status": "unreviewed",
            "readiness": "unreviewed_draft",
            "deliverables": [
                {"kind": "copy", "title": "文案"},
                {"kind": "script", "title": "脚本"},
            ],
        },
        "materials": [
            {"kind": "copy", "origin": "original", "title": "文案"},
            {"kind": "script", "origin": "original", "title": "脚本"},
        ],
        "evidence_urls": [
            "https://example.test/source/a",
            "https://example.test/source/b",
        ],
    }
    record.update(copy.deepcopy(overrides))
    return record


def v3_experiment_call():
    return {
        "status": "returned",
        "seconds": 12.5,
        "response": {
            "model": "profile/test",
            "seconds": 12.4,
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
            "reported_cost": None,
            "cost_status": "provider_billed_not_reported",
            "result": {
                "headline": "合成实验标题",
                "one_line": "合成一句话",
                "intelligence": ["事件：合成事件", "背景：合成背景"],
                "claims": [
                    {
                        "text": "合成主张一",
                        "citations": [
                            {"url": "https://example.test/news/1", "quote": "引文一"},
                            {"url": "https://example.test/news/2", "quote": "引文二"},
                        ],
                    },
                    {
                        "text": "合成主张二",
                        "citations": [{"url": "https://example.test/news/1", "quote": ""}],
                    },
                ],
                "unknowns": ["合成未知"],
                "decision": "watch",
                "decision_reason": "合成理由",
                "materials": ["素材一", "素材二"],
                "creative": None,
            },
        },
    }


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------


class NormalizationTests(unittest.TestCase):
    def test_v4_signal_card_without_intelligence_is_null_not_zero(self):
        record = v4_record(
            delivery_kind="signal_card",
            intelligence=None,
            material=None,
            growth_creative=None,
            evidence={"source_url": "https://example.test/event/1"},
        )
        normalized = mod.normalize_v4(record)
        self.assertIsNone(normalized["facts"])
        self.assertIn(
            "fact_count", [gap["field"] for gap in normalized["gaps"]]
        )

    def test_v4_empty_facts_list_is_zero(self):
        record = v4_record(intelligence={"facts": [], "headline": "H"})
        normalized = mod.normalize_v4(record)
        self.assertEqual(normalized["facts"], [])

    def test_v4_missing_facts_key_is_null(self):
        record = v4_record(intelligence={"headline": "H"})
        normalized = mod.normalize_v4(record)
        self.assertIsNone(normalized["facts"])

    def test_v3_bundle_normalization(self):
        normalized = mod.normalize_v3(v3_bundle())
        self.assertEqual(normalized["shape"], "v3_event_bundle")
        self.assertEqual(len(normalized["facts"]), 3)
        self.assertEqual(normalized["sources"]["count"], 2)
        self.assertEqual(normalized["status"]["raw"], "unreviewed")
        self.assertEqual(normalized["deliverables"]["count"], 2)
        self.assertIsNone(normalized["checks"]["passed"])
        self.assertIsNone(normalized["cost"]["value"])
        self.assertIsNone(normalized["latency"]["seconds"])

    def test_v3_experiment_delivery_normalization(self):
        normalized = mod.normalize_v3(v3_experiment_call())
        self.assertEqual(normalized["shape"], "v3_experiment_delivery")
        self.assertEqual(len(normalized["facts"]), 2)
        self.assertEqual(normalized["facts"][0]["quote"], "引文一")
        self.assertEqual(normalized["sources"]["count"], 2)
        self.assertEqual(normalized["status"]["raw"], "watch")
        self.assertEqual(normalized["latency"]["seconds"], 12.5)
        self.assertIsNone(normalized["cost"]["value"])
        self.assertTrue(any("cost" in gap["reason"] for gap in normalized["gaps"]))

    def test_url_normalization(self):
        self.assertEqual(
            mod.normalize_url("https://Example.Test/Path/?utm=1#frag"),
            "https://example.test/path",
        )
        self.assertIsNone(mod.normalize_url("   "))

    def test_title_normalization(self):
        left = mod.normalize_title("【更新】游戏：新版本！")
        right = mod.normalize_title("更新 游戏 新版本")
        self.assertEqual(left, right)

    def test_unknown_shape_raises(self):
        with self.assertRaises(mod.UsageError):
            mod.normalize_v3({"foo": "bar"})


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------


class ComparisonTests(unittest.TestCase):
    def test_comparable_counts_and_delta(self):
        result = mod.compare_records(v3_bundle(), v4_record(), mode="real")
        metrics = result["metrics"]
        self.assertTrue(metrics["fact_count"]["comparable"])
        self.assertEqual(metrics["fact_count"]["delta"], -1)
        self.assertEqual(metrics["quote_support_count"]["v3"], 2)
        self.assertEqual(metrics["quote_support_count"]["v4"], 2)
        self.assertEqual(metrics["source_count"]["v3"], 2)
        self.assertEqual(metrics["source_count"]["v4"], 1)
        self.assertEqual(metrics["source_count"]["delta"], -1)
        self.assertTrue(result["same_event"]["matched"])

    def test_missing_intelligence_is_incomparable_not_zero(self):
        record = v4_record(intelligence=None)
        result = mod.compare_records(v3_bundle(), record, mode="real")
        metric = result["metrics"]["fact_count"]
        self.assertFalse(metric["comparable"])
        self.assertIsNone(metric["v4"])
        fields = [item["field"] for item in result["incomparable"]]
        self.assertIn("fact_count", fields)

    def test_status_is_never_declared_equal(self):
        result = mod.compare_records(v3_bundle(), v4_record(), mode="real")
        status = result["metrics"]["status"]
        self.assertFalse(status["comparable"])
        self.assertIsNone(status["equal"])
        status_gap = [item for item in result["incomparable"] if item["field"] == "status"]
        self.assertEqual(len(status_gap), 1)
        self.assertEqual(status_gap[0]["kind"], "semantics")

    def test_checks_cost_latency_are_listed(self):
        result = mod.compare_records(v3_bundle(), v4_record(), mode="real")
        fields = {item["field"] for item in result["incomparable"]}
        self.assertTrue({"checks_passed", "cost", "latency"}.issubset(fields))
        reasons = {item["field"]: item["reason"] for item in result["incomparable"]}
        self.assertIn("V3 生产包没有 checks", reasons["checks_passed"])
        self.assertIn("V3 生产库不记录金额成本", reasons["cost"])
        self.assertIn("V4 delivery.json 不记录延迟", reasons["latency"])

    def test_event_mismatch_is_blocking(self):
        other = v4_record(
            event={
                "event_id": "evt_other",
                "title": "另一个事件",
                "url": "https://example.test/event/2",
                "source": "s",
                "published_at": "2026-12-01T10:00:00+08:00",
            }
        )
        result = mod.compare_records(v3_bundle(), other, mode="real")
        self.assertFalse(result["same_event"]["matched"])
        self.assertTrue(result["summary"]["blocking_issues"])
        self.assertIn("不能宣称", result["claim_allowed"])
        gaps = {item["field"]: item for item in result["incomparable"]}
        self.assertIn("same_event", gaps)
        self.assertTrue(gaps["same_event"]["blocking"])

    def test_same_event_by_url_when_titles_differ(self):
        other = v4_record(
            event={
                "event_id": "evt_other",
                "title": "完全不同的标题",
                "url": "https://example.test/event/1/?utm_source=x",
                "source": "s",
                "published_at": "2026-12-01T10:00:00+08:00",
            }
        )
        result = mod.compare_records(v3_bundle(), other, mode="real")
        self.assertTrue(result["same_event"]["matched"])
        self.assertTrue(result["same_event"]["by_url"])
        self.assertFalse(result["same_event"]["by_title"])

    def test_fixture_mode_is_labeled_as_demo(self):
        result = mod.compare_records(mod.FIXTURE_V3, mod.FIXTURE_V4, mode="fixture")
        self.assertEqual(result["mode"], "fixture_demo")
        self.assertEqual(result["mode_label"], mod.FIXTURE_LABEL)
        self.assertIn("不能宣称影子运行完成", result["claim_allowed"])
        self.assertTrue(result["same_event"]["matched"])

    def test_fixture_payload_forces_demo_mode_even_in_real_mode(self):
        result = mod.compare_records(mod.FIXTURE_V3, mod.FIXTURE_V4, mode="real")
        self.assertEqual(result["mode"], "fixture_demo")
        self.assertEqual(result["mode_label"], mod.FIXTURE_LABEL)

    def test_report_marks_fixture_as_not_real(self):
        result = mod.compare_records(mod.FIXTURE_V3, mod.FIXTURE_V4, mode="fixture")
        report = mod.render_report(result)
        self.assertIn(mod.FIXTURE_LABEL, report)
        self.assertIn("不代表任何真实 V3/V4 产物对比结论", report)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class CliTests(unittest.TestCase):
    def _write(self, directory: Path, name: str, payload) -> Path:
        path = directory / name
        path.write_text(
            payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False),
            encoding="utf-8",
        )
        return path

    def _run(self, argv):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = mod.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_fixture_cli_writes_both_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            out_dir = Path(directory) / "out"
            code, stdout, _ = self._run(["--fixture", "--out-dir", str(out_dir)])
            self.assertEqual(code, 0)
            compare_path = out_dir / "compare.json"
            report_path = out_dir / "report.md"
            self.assertTrue(compare_path.is_file())
            self.assertTrue(report_path.is_file())
            result = json.loads(compare_path.read_text(encoding="utf-8"))
            self.assertEqual(result["mode"], "fixture_demo")
            self.assertEqual(result["mode_label"], mod.FIXTURE_LABEL)
            report = report_path.read_text(encoding="utf-8")
            self.assertIn("演示，不是真实对照", report)
            self.assertIn("fixture_demo", stdout)

    def test_missing_v4_returns_2(self):
        with tempfile.TemporaryDirectory() as directory:
            v3_path = self._write(Path(directory), "v3.json", v3_bundle())
            code, _, stderr = self._run(["--v3", str(v3_path)])
        self.assertEqual(code, 2)
        self.assertIn("--v4", stderr)

    def test_missing_file_returns_2(self):
        code, _, stderr = self._run(
            ["--v3", "does-not-exist.json", "--v4", "also-missing.json"]
        )
        self.assertEqual(code, 2)
        self.assertIn("不存在", stderr)

    def test_invalid_json_returns_2(self):
        with tempfile.TemporaryDirectory() as directory:
            bad = self._write(Path(directory), "bad.json", "{not json")
            good = self._write(Path(directory), "v4.json", v4_record())
            code, _, stderr = self._run(["--v3", str(bad), "--v4", str(good)])
        self.assertEqual(code, 2)
        self.assertIn("无法解析 JSON", stderr)

    def test_unrecognized_shape_returns_2(self):
        with tempfile.TemporaryDirectory() as directory:
            unknown = self._write(Path(directory), "v3.json", {"foo": 1})
            good = self._write(Path(directory), "v4.json", v4_record())
            code, _, stderr = self._run(["--v3", str(unknown), "--v4", str(good)])
        self.assertEqual(code, 2)
        self.assertIn("无法识别", stderr)

    def test_conflicting_fixture_args_returns_2(self):
        with tempfile.TemporaryDirectory() as directory:
            good = self._write(Path(directory), "v4.json", v4_record())
            code, _, stderr = self._run(["--fixture", "--v4", str(good)])
        self.assertEqual(code, 2)
        self.assertIn("--fixture", stderr)


# ---------------------------------------------------------------------------
# V3 SQLite loader
# ---------------------------------------------------------------------------


class V3SqliteLoaderTests(unittest.TestCase):
    def _build_db(self, path: Path) -> None:
        conn = sqlite3.connect(path)
        try:
            conn.executescript(
                """
                create table event(
                    event_id text primary key, title text, created_at text,
                    updated_at text, verdict text, assessment text
                );
                create table creative(
                    creative_id text primary key, event_id text, run_id text,
                    created_at text, payload text
                );
                create table material(
                    material_id text primary key, kind text, origin text, title text,
                    content text, tags text, evidence_ids text, source_versions text,
                    rights_status text, created_at text, run_id text, event_id text,
                    creative_id text, evidence_review text
                );
                create table evidence(
                    evidence_id text primary key, platform text, external_id text,
                    kind text, title text, body text, url text, published_at text,
                    first_seen_at text, last_seen_at text, context text,
                    source_path text
                );
                create table run(
                    run_id text primary key, task text, status text, created_at text,
                    finished_at text, model text, result text, error text, usage text
                );
                """
            )
            assessment = {
                "title": "合成事件",
                "verdict": "related",
                "summary": "合成摘要",
                "facts": [{"evidence_id": "e1", "quote": "引文一"}],
                "unknowns": ["未知"],
                "evidence_ids": ["e1", "e2"],
            }
            conn.execute(
                "insert into event values (?,?,?,?,?,?)",
                (
                    "event_test",
                    "合成事件",
                    "2026-12-01T10:00:00+00:00",
                    "2026-12-01T10:00:00+00:00",
                    "related",
                    json.dumps(assessment, ensure_ascii=False),
                ),
            )
            conn.execute(
                "insert into creative values (?,?,?,?,?)",
                (
                    "creative_test",
                    "event_test",
                    "run_test",
                    "2026-12-01T10:01:00+00:00",
                    json.dumps(
                        {
                            "title": "合成创意",
                            "review_status": "unreviewed",
                            "deliverables": [{"kind": "copy", "title": "文案"}],
                        },
                        ensure_ascii=False,
                    ),
                ),
            )
            conn.execute(
                "insert into material values (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "material_test",
                    "copy",
                    "original",
                    "文案",
                    "内容",
                    "[]",
                    '["e1"]',
                    "{}",
                    "原创",
                    "2026-12-01T10:01:00+00:00",
                    "run_test",
                    "event_test",
                    "creative_test",
                    None,
                ),
            )
            conn.execute(
                "insert into run values (?,?,?,?,?,?,?,?,?)",
                (
                    "run_test",
                    "synthetic",
                    "completed",
                    "2026-12-01T10:00:30+00:00",
                    "2026-12-01T10:02:00+00:00",
                    "test-model",
                    None,
                    None,
                    json.dumps({"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}),
                ),
            )
            for evidence_id, url in (
                ("e1", "https://example.test/source/a"),
                ("e2", "https://example.test/source/b"),
            ):
                conn.execute(
                    "insert into evidence values (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        evidence_id,
                        "test",
                        None,
                        "post",
                        "来源",
                        "正文",
                        url,
                        "2026-12-01T09:00:00+08:00",
                        "2026-12-01T09:30:00+08:00",
                        "2026-12-01T09:30:00+08:00",
                        None,
                        "test.json",
                    ),
                )
            conn.commit()
        finally:
            conn.close()

    def test_load_bundle_reads_urls_and_keeps_file_unchanged(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "v3.sqlite3"
            self._build_db(db_path)
            before = hashlib.sha256(db_path.read_bytes()).hexdigest()

            bundle = mod.load_v3_event_bundle(db_path, "event_test")
            normalized = mod.normalize_v3(bundle)

            after = hashlib.sha256(db_path.read_bytes()).hexdigest()
            self.assertEqual(before, after)
            self.assertEqual(bundle["url"], "https://example.test/source/a")
            self.assertEqual(bundle["url_basis"], "first_evidence_url")
            self.assertEqual(bundle["latency_seconds"], 90.0)
            self.assertIn("run_test", bundle["run_usage"])
            self.assertEqual(normalized["sources"]["count"], 2)
            self.assertEqual(len(normalized["facts"]), 1)
            self.assertEqual(normalized["status"]["raw"], "unreviewed")
            self.assertEqual(normalized["deliverables"]["count"], 1)
            self.assertEqual(normalized["cost"]["tokens"], 120)
            self.assertEqual(normalized["latency"]["seconds"], 90.0)

    def test_missing_event_raises_usage_error(self):
        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "v3.sqlite3"
            self._build_db(db_path)
            with self.assertRaises(mod.UsageError):
                mod.load_v3_event_bundle(db_path, "event_missing")


if __name__ == "__main__":
    unittest.main()
