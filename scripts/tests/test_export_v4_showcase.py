"""``scripts/export_v4_showcase.py`` 的离线测试。

运行::

    python -m unittest scripts.tests.test_export_v4_showcase

测试只读本地临时目录与仓库内已提交文件，不联网、不调用模型、不写工作区。
"""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path

from scripts import export_v4_showcase as mod

REAL_ROOT = Path(__file__).resolve().parents[2]


def write_text(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def write_json(root: Path, rel: str, data: object) -> Path:
    return write_text(root, rel, json.dumps(data, ensure_ascii=False, indent=2))


def touch_module_evidence(root: Path) -> None:
    for module in mod.MODULES:
        for rel, _label in module['evidence']:
            write_text(root, rel, '{}')


def release_evidence(**overrides: object) -> dict[str, object]:
    evidence: dict[str, object] = {
        'schema': 'v4-release-evidence-v0.1',
        'generated_at': '2026-12-04T13:35:00+08:00',
        'tests': {
            'green': True,
            'ci_ref': 'test-ref',
            'suites': {'knowledge': 1, 'scripts': 1, 'research': 1},
        },
        'shadow': {
            'pairs_total': 25,
            'matched_total': 25,
            'production_history_pairs': 6,
            'benchmark_pairs': 19,
            'v3_same_input_rerun': False,
        },
        'review': {'human_reviewed_deliveries': 0, 'reviewer': None},
        'production': {'default': 'V3', 'auto_publish': False},
        'rollback': {'documented': True, 'doc': 'docs/x.md#rollback'},
        'cost_latency': {'v4_cost_measured': True, 'v4_latency_measured': True},
        'data': {'raw_content_in_repo': False, 'internal_data': False},
    }
    evidence.update(overrides)
    return evidence


@unittest.skipUnless(
    (REAL_ROOT / 'docs_local' / 'evaluations').is_dir()
    and (REAL_ROOT / 'data' / 'v4').is_dir(),
    '真实评测/研究产物在本地 docs_local 与 data/v4；CI 干净检出时跳过',
)
class RealRepositoryTests(unittest.TestCase):
    """对真实仓库文件生成的 schema 做快速校验，不写入工作区。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.showcase = mod.build_showcase(REAL_ROOT, generated_at='2026-12-04T00:00:00+08:00')

    def test_validate_showcase_passes(self) -> None:
        self.assertEqual(mod.validate_showcase(self.showcase), [])

    def test_top_level_sections(self) -> None:
        for key in ('schema', 'generated_at', 'title', 'source', 'summary', 'modules',
                    'knowledge', 'deliveries', 'evaluations', 'release_gate',
                    'boundaries', 'gaps', 'sources'):
            self.assertIn(key, self.showcase)
        self.assertEqual(self.showcase['schema'], mod.SCHEMA)
        self.assertEqual(self.showcase['generated_at'], '2026-12-04T00:00:00+08:00')
        json.dumps(self.showcase, ensure_ascii=False)

    def test_exactly_twelve_modules_with_unique_ids(self) -> None:
        modules = self.showcase['modules']
        self.assertEqual(len(modules), 12)
        ids = [item['id'] for item in modules]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn('architecture-contract', ids)
        self.assertIn('production-migration', ids)

    def test_module_status_vocabulary_and_labels(self) -> None:
        for item in self.showcase['modules']:
            self.assertIn(item['status'], mod.STATUS_LABELS)
            self.assertEqual(item['status_label'], mod.STATUS_LABELS[item['status']])
            self.assertIsInstance(item['progress'], (int, type(None)))
            if item['progress'] is not None:
                self.assertGreaterEqual(item['progress'], 0)
                self.assertLessEqual(item['progress'], 100)

    def test_architecture_module_evidence_exists(self) -> None:
        module = next(item for item in self.showcase['modules']
                      if item['id'] == 'architecture-contract')
        self.assertEqual(module['evidence_present'], module['evidence_total'])
        self.assertEqual(module['status'], 'implemented')
        self.assertTrue(all(entry['exists'] for entry in module['evidence']))

    def test_knowledge_seed_counts(self) -> None:
        knowledge = self.showcase['knowledge']
        self.assertTrue(knowledge['available'])
        self.assertEqual(knowledge['units']['total'], 51)
        self.assertEqual(knowledge['cases']['total'], 4)
        self.assertEqual(knowledge['needs']['total'], 10)
        self.assertEqual(knowledge['packages_total'], 12)
        self.assertEqual(knowledge['packages_covered'], 12)
        self.assertEqual(sum(item['count'] for item in knowledge['packages']), 51)
        self.assertEqual(knowledge['needs']['prevalence_claims'], 0)

    def test_delivery_and_research_counts(self) -> None:
        public = self.showcase['deliveries']['public_index']
        self.assertIsNotNone(public)
        self.assertEqual(public['total'], 14)
        self.assertEqual(public['needs_review'], 14)
        self.assertEqual(public['checks_passed'], 14)
        research = self.showcase['deliveries']['research']
        self.assertIsNotNone(research)
        self.assertEqual(research['total'], 15)
        self.assertEqual(research['summary']['facts_verified'], 94)

    def test_evaluation_summaries(self) -> None:
        abcd = self.showcase['evaluations']['abcd']
        self.assertIsNotNone(abcd)
        self.assertEqual(abcd['rows'], 80)
        self.assertEqual([arm['id'] for arm in abcd['arms']], ['A', 'B', 'C', 'D'])
        shadow = self.showcase['evaluations']['shadow']
        self.assertIsNotNone(shadow)
        self.assertEqual(shadow['pairs_total'], 25)
        self.assertEqual(shadow['matched_total'], 25)
        self.assertEqual([group['id'] for group in shadow['groups']],
                         ['production_history', 'benchmark'])
        adaptive = self.showcase['evaluations']['adaptive']
        self.assertIsNotNone(adaptive)
        self.assertEqual(len(adaptive['proposals']), 3)
        self.assertEqual([item['proposal_id'] for item in adaptive['proposals']],
                         ['TAP-ADAPT-001', 'TAP-ADAPT-002', 'TAP-ADAPT-003'])

    def test_release_gate_eight_items(self) -> None:
        gate = self.showcase['release_gate']
        self.assertIsNotNone(gate)
        self.assertEqual(gate['total'], 8)
        self.assertEqual([item['gate_id'] for item in gate['gates']],
                         [f'G{index}' for index in range(1, 9)])
        self.assertEqual(gate['passed'], 7)
        self.assertEqual(gate['waived'], 1)
        self.assertEqual(gate['blocking_gates'], [])
        self.assertTrue(gate['ready_for_release'])

    def test_boundaries_are_explicit_and_not_realtime(self) -> None:
        boundaries = self.showcase['boundaries']
        self.assertFalse(boundaries['is_realtime'])
        self.assertEqual(boundaries['production_default'], 'V3')
        self.assertFalse(boundaries['auto_publish'])
        self.assertEqual(boundaries['human_reviewed_deliveries'], 0)
        text = '\n'.join(boundaries['statements'])
        self.assertIn('不是线上实时运行状态', text)
        self.assertIn('自动检查通过不等于人工审核通过', text)
        self.assertTrue(boundaries['v3_same_input_rerun'])

    def test_validate_rejects_broken_payload(self) -> None:
        broken = json.loads(json.dumps(self.showcase, ensure_ascii=False))
        broken['modules'] = broken['modules'][:11]
        broken['release_gate']['passed'] = 99
        errors = mod.validate_showcase(broken)
        self.assertTrue(any('12' in error for error in errors))
        self.assertTrue(any('passed' in error for error in errors))


class EmptyRootTests(unittest.TestCase):
    """缺失文件时必须写 null / 0，并在 gaps 里列出，而不是崩溃或补造。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_empty_root_builds_valid_payload(self) -> None:
        data = mod.build_showcase(self.root, generated_at='2026-12-04T00:00:00+08:00')
        self.assertEqual(mod.validate_showcase(data), [])
        self.assertEqual(len(data['modules']), 12)
        self.assertTrue(all(item['status'] == 'gap' for item in data['modules']))
        self.assertFalse(data['knowledge']['available'])
        self.assertEqual(data['knowledge']['units']['total'], 0)
        self.assertIsNone(data['deliveries']['public_index'])
        self.assertIsNone(data['deliveries']['research'])
        self.assertIsNone(data['evaluations']['abcd'])
        self.assertIsNone(data['evaluations']['shadow'])
        self.assertIsNone(data['evaluations']['adaptive'])
        self.assertIsNone(data['release_gate'])

    def test_empty_root_records_missing_inputs_in_gaps(self) -> None:
        data = mod.build_showcase(self.root)
        paths = {gap['path'] for gap in data['gaps']}
        self.assertIn('release/evidence.json', paths)
        self.assertIn('spatial/public/v4-deliveries/index.json', paths)
        self.assertIn('business_knowledge/seeds/taptap-v4.05.1.jsonl', paths)
        self.assertIn('docs_local/evaluations/v4.10-abcd20-20261204/summary.json', paths)
        self.assertIn('docs/V4-里程碑复核.md', paths)
        for gap in data['gaps']:
            self.assertEqual(set(gap), {'area', 'kind', 'path', 'detail'})

    def test_malformed_seed_is_tolerated(self) -> None:
        write_text(
            self.root,
            'business_knowledge/seeds/taptap-v4.05.1.jsonl',
            '{"knowledge_id": "TAP-X", "kb": "KB01", "schema": "s"}\n'
            '{broken json\n'
            '[]\n',
        )
        data = mod.build_showcase(self.root)
        self.assertTrue(data['knowledge']['available'])
        self.assertEqual(data['knowledge']['units']['total'], 1)
        files = {item['path']: item for item in data['knowledge']['files']}
        meta = files['business_knowledge/seeds/taptap-v4.05.1.jsonl']
        self.assertEqual(meta['records'], 1)
        self.assertEqual(meta['parse_errors'], 2)
        self.assertTrue(any(gap['kind'] == 'invalid_jsonl' for gap in data['gaps']))

    def test_malformed_json_inputs_are_gaps(self) -> None:
        write_text(self.root, 'spatial/public/v4-deliveries/index.json', '{broken')
        write_text(self.root, 'release/evidence.json', 'not json')
        data = mod.build_showcase(self.root)
        self.assertIsNone(data['deliveries']['public_index'])
        self.assertIsNone(data['release_gate'])
        kinds = {(gap['path'], gap['kind']) for gap in data['gaps']}
        self.assertIn(('spatial/public/v4-deliveries/index.json', 'invalid_json'), kinds)
        self.assertIn(('release/evidence.json', 'invalid_json'), kinds)


class AggregateTests(unittest.TestCase):
    """用合成 fixture 验证聚合口径（不依赖 docs_local 是否在本机存在）。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _write_abcd(self) -> None:
        write_json(self.root, 'docs_local/evaluations/v4.10-abcd20-20261204/summary.json', {
            'schema': 'v4.10-knowledge-abcd-v0.1',
            'at': '2026-12-04T12:12:42+08:00',
            'model': 'deepseek-flash',
            'clues': {'available': 20, 'used': 20, 'synthetic_used': 16},
            'rows': 80,
            'repeats': 1,
            'arms': {
                'A': {'n': 20, 'valid_json_rate': 0.95, 'stage_match_rate': 0.947,
                      'constraints_rate': 0.95, 'avg_mechanism_terms': 4.7,
                      'knowledge_refs_total': 0, 'avg_chars': 950.5},
                'B': {'n': 20, 'valid_json_rate': 1.0, 'stage_match_rate': 0.9,
                      'constraints_rate': 1.0, 'avg_mechanism_terms': 8.65,
                      'knowledge_refs_total': 0, 'avg_chars': 1074.6},
                'C': {'n': 20, 'valid_json_rate': 1.0, 'stage_match_rate': 0.9,
                      'constraints_rate': 1.0, 'avg_mechanism_terms': 8.15,
                      'knowledge_refs_total': 82, 'avg_chars': 1095.7},
                'D': {'n': 20, 'valid_json_rate': 1.0, 'stage_match_rate': 0.95,
                      'constraints_rate': 1.0, 'avg_mechanism_terms': 8.2,
                      'knowledge_refs_total': 76, 'avg_chars': 1115.3},
            },
            'contexts': {'A': {'label': 'A 无知识'}, 'B': {'label': 'B 普通文档 RAG 近似'}},
            'cost': {'total_yuan': 1.2921, 'assumption': '估算'},
            'usage': {'total_tokens': 211108},
            'note': '单次运行；非统计显著。',
        })

    def _write_shadow_group(self, rel: str, total: int, avg_v3: float, avg_v4: float,
                            zero: int, more: int) -> None:
        write_json(self.root, rel, {
            'schema': 'research-shadow-batch-v0.1',
            'generated_at': '2026-12-04T13:11:21+08:00',
            'summary': {
                'total': total,
                'comparable_fact_rows': total,
                'avg_facts_v3': avg_v3,
                'avg_facts_v4': avg_v4,
                'v4_zero_fact_rows': zero,
                'v4_more_facts_rows': more,
                'avg_latency_v3_s': 100.0,
            },
            'rows': [],
            'note': '字段级描述统计。',
        })

    def _write_adaptive(self) -> None:
        write_json(self.root, 'docs_local/evaluations/v4.12-adaptive-20261204/proposals.json', {
            'schema': 'research-adaptive-proposal-v0.1',
            'generated_at': '2026-12-04T12:42:40+08:00',
            'failures': {'counts': {'invalid_json': 1, 'stage_mismatch': 6}},
            'proposals': [
                {'proposal_id': 'TAP-ADAPT-001', 'kind': 'stage_context',
                 'target': 'stage:long_term', 'rationale': 'r1',
                 'expected_metric': 'stage_match_rate', 'status': 'proposed',
                 'guardrails': ['requires_human_approval'], 'evidence': [{}, {}, {}, {}]},
                {'proposal_id': 'TAP-ADAPT-002', 'kind': 'stage_context',
                 'target': 'stage:unknown', 'rationale': 'r2',
                 'expected_metric': 'stage_match_rate', 'status': 'proposed',
                 'guardrails': [], 'evidence': [{}, {}]},
                {'proposal_id': 'TAP-ADAPT-003', 'kind': 'json_contract',
                 'target': 'output:json', 'rationale': 'r3',
                 'expected_metric': 'valid_json_rate', 'status': 'proposed',
                 'guardrails': [], 'evidence': [{}]},
            ],
            'guardrails': {'auto_apply': False, 'requires_human_approval': True},
        })

    def test_abcd_summary_is_parsed(self) -> None:
        self._write_abcd()
        data = mod.build_showcase(self.root)
        abcd = data['evaluations']['abcd']
        self.assertIsNotNone(abcd)
        self.assertEqual(abcd['rows'], 80)
        self.assertEqual(abcd['model'], 'deepseek-flash')
        self.assertEqual(abcd['arms'][0]['label'], 'A 无知识')
        self.assertEqual(abcd['arms'][2]['knowledge_refs_total'], 82)
        self.assertEqual(abcd['cost']['total_yuan'], 1.2921)
        self.assertEqual(data['summary']['evaluations']['abcd_rows'], 80)

    def test_shadow_groups_aggregate_to_totals(self) -> None:
        self._write_shadow_group(
            'docs_local/evaluations/v4.13-shadow6-20261204/summary.json', 6, 2.83, 1.17, 2, 0)
        self._write_shadow_group(
            'docs_local/evaluations/v4.13-bench-20261204/summary.json', 19, 5.26, 6.53, 0, 12)
        data = mod.build_showcase(self.root)
        shadow = data['evaluations']['shadow']
        self.assertIsNotNone(shadow)
        self.assertEqual(shadow['pairs_total'], 25)
        self.assertEqual(shadow['matched_total'], 25)
        self.assertEqual(len(shadow['groups']), 2)
        self.assertEqual(shadow['groups'][1]['avg_facts_v4'], 6.53)
        self.assertIsNone(shadow['v3_same_input_rerun'])
        self.assertIn('不是质量结论', shadow['note'])

    def test_shadow_uses_release_evidence_when_details_missing(self) -> None:
        write_json(self.root, 'release/evidence.json', release_evidence())
        data = mod.build_showcase(self.root)
        shadow = data['evaluations']['shadow']
        self.assertIsNotNone(shadow)
        self.assertEqual(shadow['pairs_total'], 25)
        self.assertEqual(shadow['matched_total'], 25)
        self.assertFalse(shadow['details_available'])
        self.assertEqual(shadow['groups'], [])
        self.assertTrue(any(gap['area'] == 'evaluations.shadow' for gap in data['gaps']))

    def test_adaptive_proposals_are_parsed(self) -> None:
        self._write_adaptive()
        data = mod.build_showcase(self.root)
        adaptive = data['evaluations']['adaptive']
        self.assertIsNotNone(adaptive)
        self.assertEqual(len(adaptive['proposals']), 3)
        self.assertEqual(adaptive['proposals'][0]['proposal_id'], 'TAP-ADAPT-001')
        self.assertEqual(adaptive['proposals'][0]['evidence_count'], 4)
        self.assertFalse(adaptive['guardrails']['auto_apply'])

    def test_progress_table_controls_module_status(self) -> None:
        touch_module_evidence(self.root)
        write_text(
            self.root,
            'docs/V4-里程碑复核.md',
            '## 综合完成度估计\n\n'
            '| 模块 | 估计 |\n'
            '| --- | --- |\n'
            '| 架构与契约 | 85% |\n'
            '| Acquisition Harness | 40% |\n'
            '| 研究循环 | 5% |\n'
            '| 共享前端（不在表内） | — |\n',
        )
        data = mod.build_showcase(self.root)
        modules = {item['id']: item for item in data['modules']}
        self.assertEqual(modules['architecture-contract']['progress'], 85)
        self.assertEqual(modules['architecture-contract']['status'], 'implemented')
        self.assertEqual(modules['acquisition-harness']['status'], 'partial')
        self.assertEqual(modules['research-loop']['status'], 'gap')
        self.assertEqual(modules['research-loop']['progress'], 5)
        # 不在进度表里的共享前端沿用声明状态；官方参考库已有自采来源，标记为部分。
        self.assertIsNone(modules['shared-frontend']['progress'])
        self.assertEqual(modules['shared-frontend']['status'], 'implemented')
        self.assertEqual(modules['official-reference-library']['status'], 'partial')


class ReleaseGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_eight_gates_from_evidence(self) -> None:
        write_json(self.root, 'release/evidence.json', release_evidence())
        data = mod.build_showcase(self.root)
        gate = data['release_gate']
        self.assertIsNotNone(gate)
        self.assertEqual(gate['total'], 8)
        self.assertEqual(gate['passed'], 6)
        self.assertEqual(gate['failed'], 2)
        self.assertEqual(gate['blocking_gates'], ['G3', 'G4'])
        self.assertFalse(gate['ready_for_release'])
        self.assertEqual(gate['source'], 'release.gate.evaluate')
        self.assertEqual(data['boundaries']['production_default'], 'V3')
        self.assertFalse(data['boundaries']['is_realtime'])

    def test_invalid_evidence_is_null_and_gap(self) -> None:
        write_json(self.root, 'release/evidence.json', {'schema': 'wrong'})
        data = mod.build_showcase(self.root)
        self.assertIsNone(data['release_gate'])
        self.assertTrue(any(gap['area'] == 'release_gate' and gap['kind'] == 'invalid_evidence'
                            for gap in data['gaps']))
        self.assertIsNone(data['boundaries']['production_default'])

    def test_missing_evidence_is_null_and_gap(self) -> None:
        data = mod.build_showcase(self.root)
        self.assertIsNone(data['release_gate'])
        self.assertTrue(any(gap['path'] == 'release/evidence.json' for gap in data['gaps']))
        text = '\n'.join(data['boundaries']['statements'])
        self.assertIn('本页不推断', text)


class ExportHelpersTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_generated_at_is_injectable(self) -> None:
        data = mod.build_showcase(self.root, generated_at='2026-12-04T13:00:00+08:00')
        self.assertEqual(data['generated_at'], '2026-12-04T13:00:00+08:00')

    def test_write_is_idempotent_and_compare_ignores_generated_at(self) -> None:
        first = mod.build_showcase(self.root, generated_at='2026-12-04T13:00:00+08:00')
        out = self.root / 'spatial/public/v4-showcase.json'
        self.assertTrue(mod.write_showcase(first, out))
        self.assertFalse(mod.write_showcase(first, out))
        loaded = json.loads(out.read_text(encoding='utf-8'))
        second = mod.build_showcase(self.root, generated_at='2026-12-05T09:00:00+08:00')
        self.assertEqual(mod.compare_showcase(loaded, second), [])
        second['modules'][0]['status'] = 'partial'
        self.assertTrue(mod.compare_showcase(loaded, second))

    def test_main_check_does_not_write(self) -> None:
        out = self.root / 'out.json'
        with contextlib.redirect_stdout(io.StringIO()) as stdout, \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            code = mod.main(['--root', str(self.root), '--out', str(out), '--check'])
        self.assertEqual(code, 1)
        self.assertFalse(out.exists())
        self.assertIn('缺少', stderr.getvalue())
        self.assertEqual(stdout.getvalue(), '')

    def test_main_writes_then_check_passes(self) -> None:
        out = self.root / 'spatial/public/v4-showcase.json'
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mod.main(['--root', str(self.root), '--out', str(out)]), 0)
        self.assertTrue(out.exists())
        loaded = json.loads(out.read_text(encoding='utf-8'))
        self.assertEqual(mod.validate_showcase(loaded), [])
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(mod.main(['--root', str(self.root), '--out', str(out), '--check']), 0)

    def test_main_check_detects_stale_file(self) -> None:
        out = self.root / 'out.json'
        mod.write_showcase(mod.build_showcase(self.root), out)
        loaded = json.loads(out.read_text(encoding='utf-8'))
        loaded['modules'][0]['status'] = 'partial'
        loaded['modules'][0]['status_label'] = mod.STATUS_LABELS['partial']
        out.write_text(json.dumps(loaded, ensure_ascii=False), encoding='utf-8')
        with contextlib.redirect_stderr(io.StringIO()) as stderr, \
                contextlib.redirect_stdout(io.StringIO()):
            code = mod.main(['--root', str(self.root), '--out', str(out), '--check'])
        self.assertEqual(code, 1)
        self.assertIn('已过期', stderr.getvalue())


if __name__ == '__main__':
    unittest.main()
