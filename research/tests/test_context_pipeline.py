"""research.context_pipeline 测试：上下文包、事件引擎接线与坏输入边界。

全部用例离线、确定性：不联网、不调用模型；事件包全部写在临时目录里，
不碰仓库内的真实 `data/` 产物。
"""
from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path
from typing import Any

from research.context_pipeline import (DEFAULT_BUDGET_CHARS, SCHEMA,
                                       ContextPipelineError,
                                       build_context_bundle, enrich_event)
from research.event_engine import SCHEMA as ENGINE_SCHEMA

ROOT = Path(__file__).resolve().parents[2]

DEFAULT_URL = 'https://ak.hypergryph.com/news/0799'
DEFAULT_TITLE = '《明日方舟》制作组通讯#70期'
DEFAULT_BODY = (
    '《明日方舟》制作组通讯#70期\n\n'
    '◆《明日方舟》2026「感谢庆典」前瞻特别直播节目将于10月24日19:30进行。\n\n'
    '奖励内容：合成玉*200、聚酸酯组*5。')
QUESTION = DEFAULT_TITLE
ID_LINE_RE = re.compile(r'^- \[([^\]]+)\] ', re.MULTILINE)

DEFAULT_FACTS = (
    {'text': '◆《明日方舟》2026「感谢庆典」前瞻特别直播节目将于10月24日19:30进行。',
     'quote': '◆《明日方舟》2026「感谢庆典」前瞻特别直播节目将于10月24日19:30进行。'},
    {'text': '发放时间：10月17日17:00（邮件领取有效期：7日）',
     'quote': '发放时间：10月17日17:00（邮件领取有效期：7日）'},
    {'text': '奖励内容：合成玉*200、聚酸酯组*5',
     'quote': '奖励内容：合成玉*200、聚酸酯组*5'},
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')


def _final_payload(facts: Any = None, *, title: str = DEFAULT_TITLE) -> dict[str, Any]:
    return {
        'schema': 'research-event-pack-v0.1',
        'generator': 'test',
        'parsed': {
            'headline': title,
            'facts': list(DEFAULT_FACTS if facts is None else facts),
            'unknowns': ['是否存在争议或风险信号？'],
        },
    }


def _evidence_payload(name: str, *, event_id: str | None = None,
                      url: str = DEFAULT_URL, title: str = DEFAULT_TITLE,
                      body: str = DEFAULT_BODY, published: str = '') -> dict[str, Any]:
    return {
        'event': {'event_id': event_id or name, 'url': url, 'title': title,
                  'published_at': published, 'source': 'test'},
        'article': {'title': title, 'body': body, 'url': url},
    }


def write_pack(root: Path, name: str = 'ark_a', *, facts: Any = None,
               url: str = DEFAULT_URL, title: str = DEFAULT_TITLE,
               body: str = DEFAULT_BODY, published: str = '',
               event_id: str | None = None, evidence_text: str | None = None,
               final_text: str | None = None, omit_evidence: bool = False,
               omit_final: bool = False) -> Path:
    """写一个最小事件包：``<root>/<name>/{evidence,final}.json``。"""
    pack = root / name
    pack.mkdir(parents=True, exist_ok=True)
    if not omit_final:
        text = final_text if final_text is not None else json.dumps(
            _final_payload(facts, title=title), ensure_ascii=False)
        _write(pack / 'final.json', text)
    if not omit_evidence:
        text = evidence_text if evidence_text is not None else json.dumps(
            _evidence_payload(name, event_id=event_id, url=url, title=title,
                              body=body, published=published), ensure_ascii=False)
        _write(pack / 'evidence.json', text)
    return pack


class TempCase(unittest.TestCase):
    """每个用例一个临时根目录，退出时清理。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)


class ContextBundleTests(TempCase):
    def test_selects_facts_and_renders_source_label(self) -> None:
        pack = write_pack(self.root)
        bundle = build_context_bundle(pack, QUESTION)
        self.assertEqual(bundle['schema'], SCHEMA)
        self.assertEqual(bundle['retained_items'], 3)
        self.assertEqual(bundle['items_total'], 3)
        self.assertEqual(bundle['dropped'], [])
        self.assertEqual(bundle['budget'], DEFAULT_BUDGET_CHARS)
        lines = bundle['text'].splitlines()
        self.assertEqual(len(lines), 3)
        for line in lines:
            self.assertTrue(line.startswith('- ['), line)
            self.assertIn('（来源：ak.hypergryph.com）', line)

    def test_used_ids_match_rendered_lines(self) -> None:
        bundle = build_context_bundle(write_pack(self.root), QUESTION)
        self.assertEqual(ID_LINE_RE.findall(bundle['text']), bundle['used_ids'])
        self.assertEqual(len(bundle['used_ids']), bundle['retained_items'])
        self.assertEqual(bundle['used_chars'], len(bundle['text']))

    def test_budget_caps_selection_and_reports_drop_reasons(self) -> None:
        facts = [{'text': f'第{i}条事实：◆《明日方舟》感谢庆典相关活动与后续版本计划说明。',
                  'quote': f'第{i}条事实：◆《明日方舟》感谢庆典相关活动与后续版本计划说明。'}
                 for i in range(1, 13)]
        pack = write_pack(self.root, facts=facts)
        bundle = build_context_bundle(pack, QUESTION, budget_chars=250)
        self.assertLessEqual(bundle['used_chars'], 250)
        self.assertLessEqual(bundle['text_chars'], 250)
        self.assertGreaterEqual(bundle['retained_items'], 1)
        self.assertLess(bundle['retained_items'], bundle['items_total'])
        self.assertIn('budget_reached', set(bundle['dropped_reasons']))
        self.assertTrue(all(item['item_id'] for item in bundle['dropped']))
        # 预算 0 允许：空选择，不报错、不伪造条目。
        empty = build_context_bundle(pack, QUESTION, budget_chars=0)
        self.assertEqual(empty['text'], '')
        self.assertEqual(empty['used_ids'], [])

    def test_empty_pack_returns_empty_selection(self) -> None:
        pack = write_pack(self.root, facts=[])
        bundle = build_context_bundle(pack, QUESTION)
        self.assertEqual(bundle['text'], '')
        self.assertEqual(bundle['used_ids'], [])
        self.assertEqual(bundle['dropped'], [])
        self.assertEqual(bundle['items_total'], 0)
        self.assertEqual(bundle['retained_items'], 0)
        self.assertTrue(any('没有候选条目' in note for note in bundle['notes']))

    def test_missing_final_json_raises(self) -> None:
        pack = write_pack(self.root, omit_final=True)
        with self.assertRaises(ContextPipelineError):
            build_context_bundle(pack, QUESTION)

    def test_corrupt_evidence_keeps_facts_without_inventing_source(self) -> None:
        pack = write_pack(self.root, evidence_text='{"event": ')
        bundle = build_context_bundle(pack, QUESTION)
        self.assertEqual(bundle['retained_items'], 3)
        info = bundle['packs'][0]
        self.assertEqual(info['source'], pack.name)  # 回落到目录名，不猜 host
        self.assertEqual(info['date'], '')
        self.assertEqual(info['url'], '')
        self.assertTrue(any('evidence.json 不可用' in note for note in bundle['notes']))

    def test_rejects_invalid_question_and_budget(self) -> None:
        pack = write_pack(self.root)
        for question in ('', '   ', 123, None):
            with self.assertRaises(ContextPipelineError):
                build_context_bundle(pack, question)  # type: ignore[arg-type]
        for budget in ('1200', 1.5, True, -1, 10 ** 9):
            with self.assertRaises(ContextPipelineError):
                build_context_bundle(pack, QUESTION, budget_chars=budget)  # type: ignore[arg-type]

    def test_duplicate_quote_does_not_double_items(self) -> None:
        same = write_pack(self.root, 'same')
        bundle = build_context_bundle(same, QUESTION)
        self.assertEqual(bundle['items_total'], 3)
        self.assertTrue(any('重复' in note for note in bundle['notes']))

        longer = [{'text': fact['text'], 'quote': fact['text'] + '（页面原句补充）'}
                  for fact in DEFAULT_FACTS]
        other = write_pack(self.root, 'longer', facts=longer)
        bundle2 = build_context_bundle(other, QUESTION, budget_chars=5000)
        self.assertEqual(bundle2['items_total'], 6)
        self.assertGreaterEqual(bundle2['retained_items'], 3)

    def test_bundle_is_idempotent(self) -> None:
        pack = write_pack(self.root)
        first = build_context_bundle(pack, QUESTION)
        second = build_context_bundle(pack, QUESTION)
        self.assertEqual(json.dumps(first, ensure_ascii=False, sort_keys=True),
                         json.dumps(second, ensure_ascii=False, sort_keys=True))

    def test_output_schema_and_types(self) -> None:
        bundle = build_context_bundle(write_pack(self.root), QUESTION)
        required = ('text', 'used_ids', 'budget', 'dropped')
        for key in required:
            self.assertIn(key, bundle)
        self.assertIsInstance(bundle['text'], str)
        self.assertIsInstance(bundle['used_ids'], list)
        self.assertTrue(all(isinstance(item, str) for item in bundle['used_ids']))
        self.assertIsInstance(bundle['budget'], int)
        self.assertIsInstance(bundle['dropped'], list)
        self.assertEqual(bundle['schema'], SCHEMA)
        self.assertEqual(bundle['question'], QUESTION)
        self.assertEqual(bundle['event_ids'], ['ark_a'])
        self.assertEqual(bundle['packs'][0]['facts_total'], 3)


class EventEngineTests(TempCase):
    def test_single_observation_still_runs_engine(self) -> None:
        pack = write_pack(self.root)
        out = self.root / 'out' / 'event-engine.json'
        summary = enrich_event(pack, out)
        self.assertTrue(out.is_file())
        payload = json.loads(out.read_text(encoding='utf-8'))
        self.assertEqual(payload['schema'], ENGINE_SCHEMA)
        self.assertEqual(set(payload), {'schema', 'thresholds', 'coverage', 'observations',
                                        'groups', 'relations', 'conflicts', 'uncertain',
                                        'notes', 'limitations'})
        self.assertEqual(summary['observation_count'], 1)
        self.assertEqual(summary['group_count'], 1)
        self.assertEqual(summary['relation_counts'],
                         {'same_event': 0, 'related': 0, 'unrelated': 0})
        self.assertEqual(summary['conflict_count'], 0)
        self.assertEqual(summary['groups'][0]['size'], 1)
        self.assertEqual(payload['coverage']['pair_count'], 0)

    def test_two_packs_group_as_same_event(self) -> None:
        packs = self.root / 'pack'
        write_pack(packs, 'ark_a', published='2026-10-20T10:00:00+08:00',
                   title='《明日方舟》制作组通讯#70期')
        write_pack(packs, 'ark_b', published='2026-10-20T12:00:00+08:00',
                   title='《明日方舟》制作组通讯#70期：前瞻直播')
        out = self.root / 'engine.json'
        summary = enrich_event(packs, out)
        self.assertEqual(summary['observation_count'], 2)
        self.assertEqual(summary['group_count'], 1)
        self.assertEqual(summary['relation_counts']['same_event'], 1)
        self.assertEqual(summary['groups'][0]['observation_ids'], ['ark_a', 'ark_b'])
        self.assertEqual(summary['groups'][0]['shared_games'], ['明日方舟'])
        payload = json.loads(out.read_text(encoding='utf-8'))
        self.assertEqual(payload['coverage']['group_count'], 1)

    def test_pack_without_body_raises_and_writes_nothing(self) -> None:
        pack = write_pack(self.root, body='')
        out = self.root / 'engine.json'
        with self.assertRaises(ContextPipelineError):
            enrich_event(pack, out)
        self.assertFalse(out.exists())

    def test_illegal_published_at_raises(self) -> None:
        pack = write_pack(self.root, published='2026年10月17日')
        with self.assertRaises(ContextPipelineError):
            enrich_event(pack, self.root / 'engine.json')

    def test_engine_output_is_idempotent(self) -> None:
        pack = write_pack(self.root)
        out = self.root / 'engine.json'
        enrich_event(pack, out)
        first = out.read_bytes()
        enrich_event(pack, out)
        self.assertEqual(first, out.read_bytes())


class ParentDirTests(TempCase):
    def test_parent_dir_skips_broken_child_with_note(self) -> None:
        packs = self.root / 'pack'
        write_pack(packs, 'good')
        write_pack(packs, 'bad', final_text='{不是 JSON')
        bundle = build_context_bundle(packs, QUESTION)
        self.assertEqual(len(bundle['packs']), 1)
        self.assertEqual(bundle['event_ids'], ['good'])
        self.assertEqual(bundle['retained_items'], 3)
        self.assertTrue(any('跳过事件包' in note for note in bundle['notes']))

    def test_engine_uses_evidence_so_broken_final_still_counts(self) -> None:
        # 输入契约不同：上下文包读 final.json，事件引擎只读 evidence.json。
        packs = self.root / 'pack'
        write_pack(packs, 'good')
        write_pack(packs, 'bad', final_text='{不是 JSON')
        summary = enrich_event(packs, self.root / 'engine.json')
        self.assertEqual(summary['observation_count'], 2)
        self.assertEqual(summary['group_count'], 1)
        self.assertEqual(summary['warnings'],
                         ['没有发布时间：时效分取中性值（不臆造日期）'])

    def test_parent_dir_without_any_pack_raises(self) -> None:
        empty = self.root / 'nothing'
        empty.mkdir()
        with self.assertRaises(ContextPipelineError):
            build_context_bundle(empty, QUESTION)
        with self.assertRaises(ContextPipelineError):
            enrich_event(empty, self.root / 'engine.json')


class E2EWiringTests(TempCase):
    """``scripts/v4_e2e_run.py`` 的接线：失败只记 warning，不阻断交付。"""

    def setUp(self) -> None:
        super().setUp()
        from scripts.v4_e2e_run import _attach_context

        self.attach = _attach_context

    def test_skipped_when_research_failed(self) -> None:
        payload = self.attach(self.root, 'ev', QUESTION, 1200, False)
        self.assertEqual(payload['status'], 'skipped')
        self.assertTrue(payload['warnings'])
        self.assertIsNone(payload['context_bundle'])

    def test_skipped_when_pack_missing(self) -> None:
        payload = self.attach(self.root, 'ev', QUESTION, 1200, True)
        self.assertEqual(payload['status'], 'skipped')
        self.assertTrue(any('没有事件包目录' in item for item in payload['warnings']))
        self.assertFalse((self.root / 'ev').exists())

    def test_broken_final_only_warns_for_bundle(self) -> None:
        event_dir = self.root / 'ev'
        write_pack(event_dir / 'pack', 'ark_a', final_text='{坏 JSON')
        payload = self.attach(self.root, 'ev', QUESTION, 1200, True)
        self.assertEqual(payload['status'], 'partial')
        self.assertIsNone(payload['context_bundle'])
        self.assertTrue(any('上下文包失败' in item for item in payload['warnings']))
        self.assertFalse((event_dir / 'context-bundle.json').exists())
        # 事件引擎只读 evidence：观察仍可用，产物照常写出。
        self.assertIsNotNone(payload['event_engine'])
        self.assertTrue((event_dir / 'event-engine.json').is_file())
        self.assertEqual(payload['engine']['observations'], 1)

    def test_ok_writes_both_artifacts(self) -> None:
        event_dir = self.root / 'ev'
        write_pack(event_dir / 'pack', 'ark_a')
        payload = self.attach(self.root, 'ev', QUESTION, 1200, True)
        self.assertEqual(payload['status'], 'ok')
        bundle_path = Path(payload['context_bundle'])
        engine_path = Path(payload['event_engine'])
        self.assertEqual(bundle_path.parent, event_dir)
        self.assertEqual(engine_path.parent, event_dir)
        bundle = json.loads(bundle_path.read_text(encoding='utf-8'))
        engine = json.loads(engine_path.read_text(encoding='utf-8'))
        self.assertEqual(bundle['schema'], SCHEMA)
        self.assertEqual(engine['schema'], ENGINE_SCHEMA)
        self.assertEqual(payload['bundle']['retained_items'], 3)
        self.assertEqual(payload['engine']['groups'], 1)
        self.assertEqual(payload['engine']['observations'], 1)


if __name__ == '__main__':
    raise SystemExit(unittest.main())
