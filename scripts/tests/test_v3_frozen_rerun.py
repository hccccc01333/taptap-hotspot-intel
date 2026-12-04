"""Offline tests for the V3 frozen-input rerun entry point.

Run with::

    python -m unittest scripts.tests.test_v3_frozen_rerun

No network, no real model and no production V3 database is touched.  The only
SQLite files are temporary fixtures created inside the test.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from scripts import v3_frozen_rerun as mod

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def valid_event(**overrides):
    event = {
        "event_id": "event_frozen_01",
        "title": "测试冻结事件：某游戏版本更新",
        "url": "https://example.test/news/1",
        "published_at": "2026-12-01T10:00:00+08:00",
        "collected_at": "2026-12-02T10:00:00+08:00",
        "as_of": "2026-12-02T10:00:00+08:00",
        "body": (
            "某游戏于12月1日发布版本更新，新增角色与活动。"
            "官方公告称活动持续两周，并同步开放新的剧情关卡与限时招募。"
        ),
        "context": "测试游戏",
    }
    event.update(overrides)
    return event


def write_manifest(directory: Path, events, **extra) -> Path:
    payload = {
        "schema": "v3-frozen-manifest-v0.1",
        "frozen_at": "2026-12-04T10:00:00+08:00",
        "events": events,
    }
    payload.update(extra)
    path = directory / "frozen-events.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


class FakeModel:
    """Deterministic model that satisfies the V3 task schemas."""

    model = "fake-v3"
    transport = "fake"
    supports_tasks = True
    compact_tasks = True
    supports_main_agent = True
    last_session = None

    def __init__(self, *, fail_stage: str | None = None):
        self.calls: list[str] = []
        self.fail_stage = fail_stage

    def _response(self, result):
        return {
            "model": self.model,
            "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
            "transport": self.transport,
            "seconds": 0.01,
            "result": result,
        }

    def run_task(self, stage, packet, schema, system, *, timeout_seconds=180):
        self.calls.append(stage)
        if self.fail_stage == stage:
            raise RuntimeError("模拟模型失败：" + stage)
        if stage == "main_plan":
            return self._response(
                {
                    "decisions": [
                        {
                            "ref": index,
                            "route": "game_direct",
                            "action": "delegate_research",
                            "research_goal": "game_change",
                            "reason": "冻结线索包含可核实的游戏版本变化。",
                            "questions": ["核实来源主体与事件时间。"],
                            "query": candidate["title"][:80],
                        }
                        for index, candidate in enumerate(packet["candidates"])
                    ]
                }
            )
        if stage == "interpretation":
            quote = packet["quote_candidates"][0]
            return self._response(
                {
                    "status": "ready",
                    "headline": "冻结事件测试解读",
                    "one_line": quote["quote"],
                    "background": [],
                    "core": [{"text": quote["quote"], "basis_refs": [0]}],
                    "timeline": [],
                    "views": [],
                    "controversies": [],
                    "unknowns": [],
                    "risk_assessment": {
                        "polarity": "neutral",
                        "level": "low",
                        "reason": "测试中性低风险。",
                        "basis_refs": [0],
                    },
                    "discussion_review": [],
                    "recency": {
                        "kind": "unknown",
                        "date_iso": "",
                        "time_text": "",
                        "basis_refs": [],
                        "reason": "测试日期未知。",
                    },
                    "source_matches": [],
                }
            )
        if stage == "intelligence":
            quote = packet["quote_candidates"][0]
            return self._response(
                {
                    "summary": quote["quote"],
                    "fact_refs": [0],
                    "emotions": [],
                    "needs": [],
                    "spread_mechanics": [],
                    "content_forms": [],
                    "reusable_angles": [],
                    "unknowns": [],
                    "source_asset_refs": [],
                    "patterns": [],
                    "opportunity": {
                        "decision": "opportunity",
                        "reason": "测试机会判断。",
                        "audience_need": "测试受众需求。",
                        "taptap_bridge": "测试承接动作。",
                        "growth_goal": "测试增长目标。",
                        "hypothesis": "测试假设。",
                        "validation_plan": "测试验证计划。",
                        "prerequisites": [],
                    },
                    "game_signals": [],
                    "research_questions": [],
                    "output_assessments": {
                        "intelligence": "测试保存情报。",
                        "materials": "测试不保存素材。",
                    },
                    "risk_assessment": {
                        "polarity": "neutral",
                        "level": "low",
                        "reason": "测试中性低风险。",
                        "basis_refs": [0],
                    },
                }
            )
        if stage == "creative_plan":
            return self._response(
                {
                    "title": "冻结事件测试创意",
                    "audience": "测试受众",
                    "growth_goal": "测试增长目标",
                    "hook": "测试钩子",
                    "distribution": "测试站外入口",
                    "placement": "测试站内承接",
                    "user_action": "测试用户动作",
                    "timing": "测试时机",
                    "resources": "测试资源",
                    "measurement": "测试记录口径",
                    "journey": ["入口一", "入口二"],
                    "steps": ["步骤一", "步骤二"],
                    "risks": [],
                    "reuse_material_refs": [],
                    "reuse_source_asset_refs": [],
                    "category": "community_participation",
                    "platform": "mobile",
                }
            )
        if stage == "creative_production":
            return self._response(
                {
                    "copy": "这是一段用于测试的冻结事件创意文案，长度足够。",
                    "script": (
                        "0:00-0:03 测试画面开始，屏幕上出现冻结事件标题。"
                        "0:03-0:06 测试旁白介绍来源与核心信息。"
                        "0:06-0:10 测试结尾展示用户动作与站内承接提示。"
                    ),
                    "rights_notes": "测试使用边界。",
                }
            )
        raise AssertionError("unexpected stage " + stage)


class WatchModel(FakeModel):
    """Fake business main that saves intelligence but chooses watch."""

    def run_task(self, stage, packet, schema, system, *, timeout_seconds=180):
        response = super().run_task(
            stage, packet, schema, system, timeout_seconds=timeout_seconds
        )
        if stage == "intelligence":
            response["result"]["opportunity"] = {
                **response["result"]["opportunity"],
                "decision": "watch",
                "reason": "测试观察：缺少官方确认。",
            }
        return response


class PlanWatchModel(FakeModel):
    """Fake main plan that explicitly chooses watch/none before research."""

    def run_task(self, stage, packet, schema, system, *, timeout_seconds=180):
        if stage == "main_plan":
            return {
                "model": self.model,
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
                "transport": self.transport,
                "seconds": 0.01,
                "result": {
                    "decisions": [
                        {
                            "ref": index,
                            "route": "game_direct",
                            "action": "watch",
                            "research_goal": "none",
                            "reason": "测试判定：单条玩家分享不值得研究。",
                            "questions": [],
                            "query": "",
                        }
                        for index, _ in enumerate(packet["candidates"])
                    ]
                },
            }
        return super().run_task(
            stage, packet, schema, system, timeout_seconds=timeout_seconds
        )


class FailCreativeModel(FakeModel):
    """Fake model that leaves a deferred creative work item."""

    def __init__(self):
        super().__init__(fail_stage="creative_plan")


class FailIntelligenceModel(FakeModel):
    """Fake model that leaves a deferred intelligence work item."""

    def __init__(self):
        super().__init__(fail_stage="intelligence")


def fake_factory(**_kwargs):
    model = FakeModel()
    return lambda store: model


# ---------------------------------------------------------------------------
# Manifest validation
# ---------------------------------------------------------------------------


class ManifestTests(unittest.TestCase):
    def test_valid_manifest_is_normalized(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(Path(tmp), [valid_event()])
            manifest = mod.load_manifest(path)
        self.assertEqual(len(manifest["events"]), 1)
        event = manifest["events"][0]
        self.assertEqual(event["event_id"], "event_frozen_01")
        self.assertEqual(event["as_of"], "2026-12-02T02:00:00+00:00")
        self.assertEqual(event["collected_at"], "2026-12-02T02:00:00+00:00")

    def test_rejects_empty_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(Path(tmp), [])
            with self.assertRaises(mod.ManifestError):
                mod.load_manifest(path)

    def test_rejects_duplicate_event_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(Path(tmp), [valid_event(), valid_event()])
            with self.assertRaises(mod.ManifestError):
                mod.load_manifest(path)

    def test_rejects_non_http_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(Path(tmp), [valid_event(url="file:///C:/secret")])
            with self.assertRaises(mod.ManifestError):
                mod.load_manifest(path)

    def test_rejects_unsafe_event_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(Path(tmp), [valid_event(event_id="../escape")])
            with self.assertRaises(mod.ManifestError):
                mod.load_manifest(path)

    def test_rejects_bad_timestamp_and_body(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(Path(tmp), [valid_event(published_at="not-a-date")])
            with self.assertRaises(mod.ManifestError):
                mod.load_manifest(path)
            path = write_manifest(Path(tmp), [valid_event(body=123)])
            with self.assertRaises(mod.ManifestError):
                mod.load_manifest(path)

    def test_select_events_rejects_unknown_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = write_manifest(Path(tmp), [valid_event()])
            manifest = mod.load_manifest(path)
            with self.assertRaises(mod.ManifestError):
                mod.select_events(manifest, ["event_missing"])


# ---------------------------------------------------------------------------
# Store isolation and preparation
# ---------------------------------------------------------------------------


class StorePreparationTests(unittest.TestCase):
    def _production(self, tmp: Path) -> Path:
        production = tmp / "data" / "v3" / "agent.sqlite3"
        production.parent.mkdir(parents=True)
        production.write_bytes(b"production-marker")
        return production

    def test_temp_store_contains_evidence_topic_and_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            production = self._production(root)
            manifest = mod.load_manifest(write_manifest(root, [valid_event()]))
            prepared = mod.prepare_store(
                root / "out" / "v3.sqlite3",
                manifest["events"],
                production_db=production,
            )
            self.assertEqual(len(prepared.events), 1)
            conn = sqlite3.connect(prepared.temp_db)
            conn.row_factory = sqlite3.Row
            try:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0], 1)
                topic = conn.execute("SELECT * FROM topic").fetchone()
                self.assertEqual(topic["eligible"], 1)
                self.assertIn("channel_presence", topic["signals"])
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM topic_member").fetchone()[0], 1)
                work = conn.execute("SELECT stage,status FROM work_item").fetchone()
                self.assertEqual((work["stage"], work["status"]), ("intelligence", "pending"))
            finally:
                conn.close()
            self.assertNotEqual(prepared.temp_db.resolve(), production.resolve())

    def test_refuses_production_db_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            production = self._production(Path(tmp))
            with self.assertRaises(mod.UnsafePathError):
                mod.assert_safe_store_path(production, production_db=production)
            with self.assertRaises(mod.UnsafePathError):
                mod.assert_safe_store_path(production.parent / "other.sqlite3", production_db=production)
            with self.assertRaises(mod.UnsafePathError):
                mod.assert_safe_output_dir(production.parent / "out", production_db=production)

    def test_prepare_only_does_not_call_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            production = self._production(root)
            manifest = write_manifest(root, [valid_event()])
            called = []
            payload = mod.run(
                manifest,
                root / "out",
                production_db=production,
                prepare_only=True,
                model_factory=lambda store: called.append(store),
            )
            self.assertEqual(payload["summary"]["partial"], 1)
            self.assertEqual(payload["summary"]["model_calls"], 0)
            self.assertEqual(called, [])
            self.assertFalse((root / "out" / "event_frozen_01" / "v3.json").exists())

    def test_production_database_is_byte_identical_after_fake_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            production = self._production(root)
            before = hashlib.sha256(production.read_bytes()).hexdigest()
            manifest = write_manifest(root, [valid_event()])
            payload = mod.run(
                manifest,
                root / "out",
                production_db=production,
                model_factory=fake_factory(),
                model_name="fake-v3",
            )
            after = hashlib.sha256(production.read_bytes()).hexdigest()
            self.assertEqual(before, after)
            self.assertTrue(payload["production_db"]["untouched"])
            self.assertFalse(payload["production_db"]["opened"])


# ---------------------------------------------------------------------------
# Output shape, failure, idempotency
# ---------------------------------------------------------------------------


class RunTests(unittest.TestCase):
    def _run(self, root: Path, *, model_factory=None, model_name="fake-v3"):
        production = root / "data" / "v3" / "agent.sqlite3"
        production.parent.mkdir(parents=True, exist_ok=True)
        production.write_bytes(b"production-marker")
        manifest = write_manifest(root, [valid_event()])
        return mod.run(
            manifest,
            root / "out",
            production_db=production,
            model_factory=model_factory or fake_factory(),
            model_name=model_name,
        )

    def test_fake_run_produces_event_creative_material(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = self._run(root)
            self.assertEqual(payload["summary"]["completed"], 1)
            v3_path = root / "out" / "event_frozen_01" / "v3.json"
            record = json.loads(v3_path.read_text(encoding="utf-8"))
            self.assertEqual(record["delivery_status"], "completed")
            self.assertIsNotNone(record["event"])
            self.assertIsNotNone(record["assessment"])
            self.assertIsNotNone(record["creative"])
            self.assertGreaterEqual(len(record["material"]), 2)
            self.assertEqual({m["kind"] for m in record["material"]}, {"copy", "script"})
            self.assertEqual(record["event_id"], record["event"]["event_id"])
            self.assertIn("evidence_urls", record)
            self.assertEqual(record["model_calls"], 5)
            self.assertGreater(record["estimated_cost_cny"], 0)

    def test_run_json_records_calls_cost_and_duration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._run(root)
            run_json = json.loads((root / "out" / "run.json").read_text(encoding="utf-8"))
            self.assertEqual(run_json["summary"]["model_calls"], 5)
            self.assertEqual(run_json["summary"]["completed"], 1)
            self.assertEqual(run_json["summary"]["usage"]["total_tokens"], 750)
            self.assertGreater(run_json["summary"]["estimated_cost_cny"], 0)
            self.assertGreaterEqual(run_json["summary"]["duration_seconds"], 0)
            self.assertIsNone(run_json["failure_reason"])

    def test_shadow_compare_accepts_v3_record(self):
        from scripts import v3_v4_shadow_compare as compare

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._run(root)
            record = json.loads(
                (root / "out" / "event_frozen_01" / "v3.json").read_text(encoding="utf-8")
            )
            self.assertEqual(compare.detect_shape(record), "v3_event_bundle")
            normalized = compare.normalize_v3(record)
            self.assertEqual(normalized["shape"], "v3_event_bundle")
            self.assertTrue(normalized["event"]["event_id"].startswith("event_"))
            self.assertEqual(record["input"]["event_id"], "event_frozen_01")
            self.assertTrue(normalized["event"]["url"])
            self.assertEqual(normalized["deliverables"]["count"], 2)

    def test_model_unavailable_writes_failure_not_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            production = root / "data" / "v3" / "agent.sqlite3"
            production.parent.mkdir(parents=True)
            production.write_bytes(b"production-marker")
            manifest = write_manifest(root, [valid_event()])

            def unavailable(store):
                raise mod.ModelUnavailable("未配置测试凭证")

            payload = mod.run(
                manifest,
                root / "out",
                production_db=production,
                model_factory=unavailable,
                model_name="deepseek-flash",
            )
            self.assertEqual(payload["summary"]["failed"], 1)
            record = json.loads(
                (root / "out" / "event_frozen_01" / "v3.json").read_text(encoding="utf-8")
            )
            self.assertEqual(record["delivery_status"], "failed")
            self.assertIsNone(record["event"])
            self.assertIsNone(record["creative"])
            self.assertEqual(record["material"], [])
            self.assertIn("未配置测试凭证", record["error"])
            self.assertIn("未配置测试凭证", payload["failure_reason"])

    def test_model_failure_preserves_error_and_does_not_fake_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model = FakeModel(fail_stage="main_plan")
            payload = self._run(root, model_factory=lambda store: model)
            self.assertEqual(payload["summary"]["failed"], 1)
            record = json.loads(
                (root / "out" / "event_frozen_01" / "v3.json").read_text(encoding="utf-8")
            )
            self.assertEqual(record["delivery_status"], "failed")
            self.assertIsNone(record["event"])
            self.assertIsNone(record["creative"])
            self.assertIn("模拟模型失败", record["error"])
            self.assertEqual(model.calls, ["main_plan"])

    def test_watch_outcome_is_partial_and_not_a_fake_delivery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model = WatchModel()
            payload = self._run(root, model_factory=lambda store: model)
            self.assertEqual(payload["summary"]["partial"], 1)
            self.assertEqual(payload["summary"]["failed"], 0)
            record = json.loads(
                (root / "out" / "event_frozen_01" / "v3.json").read_text(encoding="utf-8")
            )
            self.assertEqual(record["delivery_status"], "partial")
            self.assertIsNone(record["event"])
            self.assertIsNone(record["creative"])
            self.assertEqual(record["material"], [])
            self.assertEqual(
                record["intelligence"]["opportunity"]["decision"], "watch"
            )
            self.assertIn("watch", record["reason"])

    def test_main_plan_watch_is_blocked_not_a_pipeline_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = self._run(root, model_factory=lambda store: PlanWatchModel())
            self.assertEqual(payload["summary"]["blocked"], 1)
            self.assertEqual(payload["summary"]["failed"], 0)
            self.assertEqual(payload["summary"]["model_calls"], 1)
            record = json.loads(
                (root / "out" / "event_frozen_01" / "v3.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(record["delivery_status"], "blocked")
            self.assertTrue(record["blocked_by_business_decision"])
            self.assertIsNone(record["event"])
            self.assertIsNone(record["creative"])
            self.assertEqual(record["material"], [])
            self.assertIn("watch", record["reason"])
            self.assertEqual(record["main_decision"][0]["action"], "watch")

    def test_continue_blocked_by_watch_makes_no_model_call(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            model = WatchModel()
            first = self._run(root, model_factory=lambda store: model)
            self.assertEqual(first["summary"]["partial"], 1)
            prepared = mod.prepared_from_output(root / "out", valid_event())
            v3_path = root / "out" / "event_frozen_01" / "v3.json"
            before = v3_path.read_bytes()

            def must_not_call(store):
                raise AssertionError("watch 阻塞时不应调用模型")

            result = mod.continue_delivery(
                prepared,
                root / "out",
                model_factory=must_not_call,
                model_name="fake-v3",
            )
            self.assertEqual(result.status, "blocked_by_business_decision")
            self.assertTrue(result.blocked)
            self.assertEqual(result.calls, 0)
            self.assertEqual(result.usage, {})
            self.assertEqual(v3_path.read_bytes(), before)
            continue_json = json.loads(
                (root / "out" / "event_frozen_01" / "continue.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(continue_json["status"], "blocked_by_business_decision")
            self.assertEqual(continue_json["opportunity_decision"], "watch")

    def test_continue_completes_deferred_creative(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = self._run(
                root, model_factory=lambda store: FailCreativeModel()
            )
            self.assertEqual(first["summary"]["failed"], 1)
            prepared = mod.prepared_from_output(root / "out", valid_event())
            result = mod.continue_delivery(
                prepared,
                root / "out",
                model_factory=lambda store: FakeModel(),
                model_name="fake-v3",
            )
            self.assertEqual(result.status, "completed")
            self.assertEqual(result.calls, 2)
            self.assertGreater(result.cost_cny, 0)
            record = json.loads(
                (root / "out" / "event_frozen_01" / "v3.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(record["delivery_status"], "completed")
            self.assertIsNotNone(record["event"])
            self.assertIsNotNone(record["creative"])
            self.assertGreaterEqual(len(record["material"]), 2)
            self.assertEqual(record["continuation"]["model_calls"], 2)
            continue_json = json.loads(
                (root / "out" / "event_frozen_01" / "continue.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(continue_json["status"], "completed")
            self.assertEqual(continue_json["model_calls"], 2)
            self.assertEqual(continue_json["usage"]["total_tokens"], 300)

    def test_continue_completes_deferred_intelligence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = self._run(
                root, model_factory=lambda store: FailIntelligenceModel()
            )
            self.assertEqual(first["summary"]["failed"], 1)
            prepared = mod.prepared_from_output(root / "out", valid_event())
            result = mod.continue_delivery(
                prepared,
                root / "out",
                model_factory=lambda store: FakeModel(),
                model_name="fake-v3",
                reasoning_effort="none",
            )
            self.assertEqual(result.status, "completed")
            self.assertEqual(result.calls, 3)
            record = json.loads(
                (root / "out" / "event_frozen_01" / "v3.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(record["delivery_status"], "completed")
            self.assertIsNotNone(record["event"])
            self.assertIsNotNone(record["creative"])
            self.assertGreaterEqual(len(record["material"]), 2)

    def test_repeated_run_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = self._run(root)
            v3_path = root / "out" / "event_frozen_01" / "v3.json"
            first_bytes = v3_path.read_bytes()

            def must_not_call(store):
                raise AssertionError("重复运行不应调用模型")

            temp_db = root / "out" / "event_frozen_01" / "tmp" / "v3-agent.sqlite3"
            temp_bytes = temp_db.read_bytes()
            second = self._run(root, model_factory=must_not_call)
            self.assertEqual(second["summary"]["skipped"], 1)
            self.assertEqual(second["summary"]["model_calls"], 0)
            self.assertEqual(v3_path.read_bytes(), first_bytes)
            self.assertEqual(temp_db.read_bytes(), temp_bytes)
            self.assertEqual(first["summary"]["completed"], 1)

    def test_run_json_continuation_upgrades_event_and_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            run_json = root / "run.json"
            run_json.write_text(
                json.dumps(
                    {
                        "schema": "v3-frozen-rerun-run-v0.1",
                        "budget_yuan": 1.05,
                        "events": [
                            {
                                "event_id": "event_frozen_01",
                                "status": "partial",
                                "model_calls": 3,
                                "usage": {"total_tokens": 100},
                                "estimated_cost_cny": 0.01,
                                "duration_seconds": 10.0,
                            }
                        ],
                        "summary": {},
                    }
                ),
                encoding="utf-8",
            )
            result = mod.ContinueResult(
                event_id="event_frozen_01",
                status="completed",
                v3_path=root / "v3.json",
                run_id="run_1",
                calls=2,
                usage={"total_tokens": 50},
                cost_cny=0.02,
                duration_seconds=5.0,
            )
            mod.update_run_json_continuation(root, result, model_name="fake-v3")
            data = json.loads(run_json.read_text(encoding="utf-8"))
            self.assertEqual(data["events"][0]["status"], "completed")
            self.assertEqual(data["events"][0]["model_calls"], 5)
            self.assertAlmostEqual(data["events"][0]["estimated_cost_cny"], 0.03)
            self.assertEqual(data["summary"]["completed"], 1)
            self.assertEqual(data["summary"]["partial"], 0)
            self.assertEqual(data["summary"]["model_calls"], 5)
            self.assertAlmostEqual(data["summary"]["estimated_cost_cny"], 0.03)

    def test_cost_estimate_distinguishes_free_and_paid_models(self):
        usage = {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000}
        self.assertEqual(mod.estimate_cost_cny(usage, "deepseek-flash"), 10.0)
        self.assertEqual(mod.estimate_cost_cny(usage, "opencode/ling-3.1-flash-free"), 0.0)

    def test_export_replay_is_read_only_and_labelled_not_rerun(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            production = root / "agent.sqlite3"
            conn = sqlite3.connect(production)
            conn.executescript(
                """
                CREATE TABLE event(event_id TEXT PRIMARY KEY,title TEXT,created_at TEXT,updated_at TEXT,verdict TEXT,assessment TEXT);
                CREATE TABLE creative(creative_id TEXT PRIMARY KEY,event_id TEXT,run_id TEXT,created_at TEXT,payload TEXT);
                CREATE TABLE material(material_id TEXT PRIMARY KEY,kind TEXT,origin TEXT,title TEXT,content TEXT,tags TEXT,evidence_ids TEXT,source_versions TEXT,rights_status TEXT,created_at TEXT,run_id TEXT,event_id TEXT,creative_id TEXT,evidence_review TEXT);
                CREATE TABLE evidence(evidence_id TEXT PRIMARY KEY,url TEXT);
                CREATE TABLE run(run_id TEXT PRIMARY KEY,created_at TEXT,finished_at TEXT,model TEXT,usage TEXT);
                CREATE TABLE step(run_id TEXT,kind TEXT);
                """
            )
            assessment = {
                "event_id": "event_replay",
                "title": "历史 V3 事件",
                "verdict": "related",
                "evidence_ids": ["evidence_1"],
                "facts": [],
            }
            conn.execute(
                "INSERT INTO event VALUES(?,?,?,?,?,?)",
                ("event_replay", "历史 V3 事件", "2026-10-08T07:00:00+00:00",
                 "2026-10-08T07:00:00+00:00", "related", json.dumps(assessment, ensure_ascii=False)),
            )
            conn.execute("INSERT INTO evidence VALUES(?,?)", ("evidence_1", "https://example.test/1"))
            conn.execute(
                "INSERT INTO creative VALUES(?,?,?,?,?)",
                ("creative_1", "event_replay", "run_1", "2026-10-08T07:01:00+00:00",
                 json.dumps({"title": "历史创意", "review_status": "unreviewed"}, ensure_ascii=False)),
            )
            conn.execute(
                "INSERT INTO material VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("material_1", "copy", "original", "历史素材", "历史文案", "[]",
                 '["evidence_1"]', "{}", "待核查", "2026-10-08T07:01:00+00:00",
                 "run_1", "event_replay", "creative_1", None),
            )
            conn.execute(
                "INSERT INTO run VALUES(?,?,?,?,?)",
                ("run_1", "2026-10-08T07:00:30+00:00", "2026-10-08T07:01:30+00:00",
                 "deepseek-flash", '{"prompt_tokens": 100, "completion_tokens": 20}'),
            )
            conn.execute("INSERT INTO step VALUES(?,?)", ("run_1", "model_task"))
            conn.commit()
            before = hashlib.sha256(production.read_bytes()).hexdigest()
            conn.close()

            target = root / "out" / "replay" / "event_replay" / "v3.json"
            record = mod.export_replay(production, "event_replay", target)
            after = hashlib.sha256(production.read_bytes()).hexdigest()

            self.assertEqual(before, after)
            self.assertEqual(record["delivery_status"], "replay_only")
            self.assertFalse(record["replay"]["is_rerun"])
            self.assertEqual(record["event"]["event_id"], "event_replay")
            self.assertIsNotNone(record["creative"])
            self.assertEqual(len(record["material"]), 1)
            self.assertEqual(record["url"], "https://example.test/1")
            self.assertEqual(record["model_calls"], 1)
            self.assertTrue(target.is_file())


if __name__ == "__main__":
    unittest.main()
