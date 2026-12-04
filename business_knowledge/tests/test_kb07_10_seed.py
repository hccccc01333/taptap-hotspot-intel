"""V4.25 KB07–KB10 新 seed 的契约、绑定与「不复制原文」检查（不联网、不调模型）。"""
from __future__ import annotations

import hashlib
import json
import re
import unittest
from pathlib import Path

from business_knowledge.schema import (
    KB_IDS,
    OFFICIAL_SOURCE_TYPES,
    STAGES,
    KnowledgeUnit,
    validate_units,
)
from business_knowledge.store import load_units, parse_units
from scripts import collect_v4_knowledge_v2 as collector

ROOT = Path(__file__).resolve().parents[2]
SEED = ROOT / 'business_knowledge' / 'seeds' / 'taptap-v4.05.6-kb07-10.jsonl'
OLD_SEED = ROOT / 'business_knowledge' / 'seeds' / 'taptap-v4.05.1.jsonl'
COLLECTION = (ROOT / 'docs_local' / 'evaluations' / 'v4.25-kb07-10-20261204'
              / 'collection.json')
EVIDENCE_DIR = COLLECTION.parent / 'raw'

TARGET_KBS = ('KB07', 'KB08', 'KB09', 'KB10')
PREFIX_BY_KB = {'KB07': 'TAP-SPREAD', 'KB08': 'TAP-GROW',
                'KB09': 'TAP-PLAYER', 'KB10': 'TAP-CAT'}
DIGEST_RE = re.compile(r'^[0-9a-f]{64}$')


def load_seed_units() -> tuple[KnowledgeUnit, ...]:
    if not SEED.is_file():
        raise unittest.SkipTest(f'新 seed 不存在：{SEED}')
    return load_units(SEED)


def load_collection() -> dict:
    if not COLLECTION.is_file():
        raise unittest.SkipTest(f'采集审计不存在：{COLLECTION}')
    return json.loads(COLLECTION.read_text(encoding='utf-8'))


class KB07To10SeedTests(unittest.TestCase):
    """新 seed 的硬约束；docs_local 证据缺失时相关用例显式跳过而不是假装通过。"""

    def test_seed_parses_and_has_enough_units(self):
        units = load_seed_units()
        self.assertGreaterEqual(len(units), 12)
        self.assertLessEqual(len(units), 20)
        self.assertTrue(all(isinstance(unit, KnowledgeUnit) for unit in units))
        counts = validate_units(units)
        self.assertEqual(counts['total'], len(units))

    def test_ids_are_unique_and_follow_prefix_rule(self):
        units = load_seed_units()
        ids = [unit.knowledge_id for unit in units]
        self.assertEqual(len(ids), len(set(ids)))
        for unit in units:
            self.assertRegex(unit.knowledge_id,
                             r'^TAP-[A-Z]{2,6}-\d{3}$')
            self.assertTrue(
                unit.knowledge_id.startswith(PREFIX_BY_KB[unit.kb] + '-'),
                f'{unit.knowledge_id} 前缀与 {unit.kb} 不符')

    def test_kb_coverage_is_three_to_five_each(self):
        units = load_seed_units()
        counts = validate_units(units)['by_kb']
        self.assertEqual(set(counts), set(TARGET_KBS))
        for kb in TARGET_KBS:
            with self.subTest(kb=kb):
                self.assertGreaterEqual(counts[kb], 3)
                self.assertLessEqual(counts[kb], 5)

    def test_all_units_are_official_and_source_supported(self):
        for unit in load_seed_units():
            with self.subTest(knowledge_id=unit.knowledge_id):
                self.assertIn(unit.source_type, OFFICIAL_SOURCE_TYPES)
                self.assertEqual(unit.evidence_status, 'source_supported')
                self.assertIn('https://', unit.source_ref)
                self.assertIn(unit.source_url, unit.source_ref)

    def test_source_urls_are_canonical_official_https(self):
        for unit in load_seed_units():
            with self.subTest(knowledge_id=unit.knowledge_id):
                self.assertEqual(collector.normalize_url(unit.source_url),
                                 unit.source_url)
                self.assertEqual(unit.source_url, unit.source_url.strip())
                self.assertNotIn('?', unit.source_url)
                self.assertNotIn('#', unit.source_url)

    def test_digest_is_sha256_and_bound_to_url(self):
        units = load_seed_units()
        by_url: dict[str, str] = {}
        for unit in units:
            self.assertRegex(unit.source_digest, DIGEST_RE)
            digest = by_url.setdefault(unit.source_url, unit.source_digest)
            self.assertEqual(digest, unit.source_digest,
                             f'{unit.source_url} 被绑定到不同的正文摘要')
        # 摘要数不应少于来源 URL 数（同一页可支撑多条，但不能串页）。
        self.assertGreaterEqual(len(set(by_url.values())), len(by_url))

    def test_text_fields_stay_within_contract_limits(self):
        for unit in load_seed_units():
            with self.subTest(knowledge_id=unit.knowledge_id):
                self.assertTrue(unit.mechanism.strip())
                self.assertLessEqual(len(unit.mechanism), 400)
                self.assertGreaterEqual(len(unit.constraints), 1)
                self.assertLessEqual(len(unit.constraints), 10)
                for item in unit.constraints:
                    self.assertTrue(item.strip())
                    self.assertLessEqual(len(item), 200)
                self.assertLessEqual(len(unit.topic), 80)
                self.assertLessEqual(len(unit.domain), 40)
                self.assertLessEqual(len(unit.business_goal), 160)
                self.assertLessEqual(len(unit.notes), 300)
                self.assertTrue(unit.topic.strip())
                self.assertTrue(unit.notes.strip(), '每条都应有来源/口径说明')

    def test_applicable_stage_is_valid_and_kb10_is_platform_level(self):
        for unit in load_seed_units():
            with self.subTest(knowledge_id=unit.knowledge_id):
                self.assertTrue(unit.applicable_stage)
                for stage in unit.applicable_stage:
                    self.assertIn(stage, STAGES)
                if 'unknown' in unit.applicable_stage:
                    self.assertEqual(unit.applicable_stage, ('unknown',))
                if unit.kb == 'KB10':
                    self.assertEqual(unit.applicable_stage, ('unknown',))

    def test_topics_are_unique_across_new_units(self):
        units = load_seed_units()
        topics = [unit.topic for unit in units]
        self.assertEqual(len(topics), len(set(topics)))
        for unit in units:
            self.assertNotIn('\n', unit.topic)

    def test_fields_contain_no_line_breaks_or_url_noise(self):
        for unit in load_seed_units():
            for field in ('domain', 'topic', 'business_goal', 'mechanism', 'notes'):
                value = getattr(unit, field)
                with self.subTest(knowledge_id=unit.knowledge_id, field=field):
                    self.assertNotIn('\n', value)
                    self.assertNotIn('\r', value)
                    self.assertNotIn('http', value,
                                     'URL 只应出现在 source_url/source_ref')
            for item in unit.constraints:
                self.assertNotIn('http', item)

    def test_units_do_not_share_long_boilerplate(self):
        units = load_seed_units()
        texts = [' '.join([unit.mechanism, *unit.constraints]) for unit in units]
        for left in range(len(texts)):
            for right in range(left + 1, len(texts)):
                shared = collector.longest_shared_run(texts[left], texts[right])
                self.assertLess(shared, 40,
                                f'{units[left].knowledge_id} 与 '
                                f'{units[right].knowledge_id} 复用长段文本（{shared} 字）')

    def test_blueprints_cover_seed_one_to_one(self):
        units = load_seed_units()
        seed_ids = [unit.knowledge_id for unit in units]
        blueprint_ids = [item['knowledge_id'] for item in collector.BLUEPRINTS]
        self.assertEqual(len(blueprint_ids), len(set(blueprint_ids)))
        self.assertEqual(sorted(seed_ids), sorted(blueprint_ids))
        for blueprint in collector.BLUEPRINTS:
            self.assertIn(blueprint['source_key'], collector.SOURCE_BY_KEY)
            self.assertTrue(blueprint['anchors'], '蓝图必须带事实锚点')
            for anchor in blueprint['anchors']:
                self.assertLessEqual(len(anchor), collector.MAX_ANCHOR_CHARS)

    def test_collector_refuses_old_seed_and_bad_urls(self):
        with self.assertRaises(ValueError):
            collector._check_seed_path(OLD_SEED)
        for bad in ('http://developer.taptap.cn/docs/x/',
                    'https://developer.taptap.cn/docs/x/?a=1',
                    'https://developer.taptap.cn/docs/x/#part',
                    'https://tpp315.com/docs/x/',
                    'https://user:pw@www.taptap.cn/moment/1'):
            with self.subTest(url=bad), self.assertRaises(ValueError):
                collector.normalize_url(bad)
        self.assertEqual(
            collector.normalize_url('https://www.taptap.cn/moment/616667162962038759'),
            'https://www.taptap.cn/moment/616667162962038759')

    def test_longest_shared_run_helper_behaves(self):
        body = '玩家关注的内容会进入关注流，入口红点可以提升使用率。'
        self.assertEqual(collector.longest_shared_run(body, body), len(body))
        self.assertLessEqual(
            collector.longest_shared_run('入口上的红点提示能拉高使用率', body), 5)
        self.assertEqual(
            collector.longest_shared_run('入口红 点', '入口红点'), 4)

    def test_build_units_skips_unfetched_source(self):
        blueprints = [dict(collector.BLUEPRINTS[0])]
        units, audit = collector.build_units({}, blueprints=blueprints,
                                             sources=collector.SOURCES)
        self.assertEqual(units, [])
        self.assertEqual(audit[0]['skipped'], '来源未成功抓取')

    def test_old_seed_is_untouched(self):
        old = load_units(OLD_SEED)
        self.assertEqual(len(old), 32)
        self.assertEqual(validate_units(old)['total'], 32)
        self.assertEqual(set(validate_units(old)['by_kb']) & set(TARGET_KBS), set())
        new_ids = {unit.knowledge_id for unit in load_seed_units()}
        self.assertEqual(new_ids & {unit.knowledge_id for unit in old}, set())
        # 旧文件不得被追加：行数必须仍是 32 行。
        lines = [line for line in OLD_SEED.read_text(encoding='utf-8').splitlines()
                 if line.strip()]
        self.assertEqual(len(lines), 32)

    # ---------------------------------------------------------------- 证据绑定
    def test_seed_digest_matches_collected_bodies(self):
        if not COLLECTION.is_file() or not EVIDENCE_DIR.is_dir():
            self.skipTest('缺少 docs_local 采集证据，跳过正文摘要绑定检查')
        collection = load_collection()
        recorded = {item['url']: item['text_sha256'] for item in collection['sources']
                    if item.get('status') == 'ok'}
        bodies: dict[str, str] = {}
        for path in EVIDENCE_DIR.glob('*.json'):
            record = json.loads(path.read_text(encoding='utf-8'))
            if record.get('status') != 'ok':
                continue
            text = record.get('text') or ''
            bodies[record.get('url') or ''] = text
            self.assertEqual(hashlib.sha256(text.encode('utf-8')).hexdigest(),
                             record.get('text_sha256'))
        for unit in load_seed_units():
            with self.subTest(knowledge_id=unit.knowledge_id):
                self.assertIn(unit.source_url, bodies)
                self.assertEqual(unit.source_digest, recorded[unit.source_url])
                self.assertEqual(
                    unit.source_digest,
                    hashlib.sha256(bodies[unit.source_url].encode('utf-8')).hexdigest())

    def test_units_do_not_copy_source_bodies(self):
        if not EVIDENCE_DIR.is_dir():
            self.skipTest('缺少 docs_local 证据，跳过逐字查重')
        bodies: dict[str, str] = {}
        for path in EVIDENCE_DIR.glob('*.json'):
            record = json.loads(path.read_text(encoding='utf-8'))
            if record.get('status') == 'ok' and record.get('text'):
                bodies[record.get('url') or ''] = record['text']
        for unit in load_seed_units():
            body = bodies.get(unit.source_url)
            if not body:
                self.fail(f'缺少 {unit.source_url} 的正文证据')
            text = ' '.join([unit.mechanism, *unit.constraints])
            shared = collector.longest_shared_run(text, body)
            self.assertLessEqual(
                shared, collector.MAX_VERBATIM_RUN,
                f'{unit.knowledge_id} 与来源正文连续重合 {shared} 字')

    def test_collection_records_sources_failures_and_units(self):
        collection = load_collection()
        self.assertEqual(collection.get('schema'), collector.COLLECTION_SCHEMA)
        self.assertGreaterEqual(len(collection['sources']), 10)
        ok = [item for item in collection['sources'] if item.get('status') == 'ok']
        ok_urls = {item['url'] for item in ok}
        # seed 用到的每个 URL 都必须是本轮抓取成功的来源，且不引用失败来源。
        # 反方向不要求相等：部分官方页只进入结构参考库，不直接产出知识单元。
        seed_urls = {unit.source_url for unit in load_seed_units()}
        self.assertTrue(seed_urls <= ok_urls,
                        f'seed 引用了未成功抓取的来源：{sorted(seed_urls - ok_urls)}')
        self.assertGreaterEqual(len(ok_urls), len(seed_urls))
        self.assertIn('failures', collection)
        self.assertIn('rejected_candidates', collection)
        self.assertTrue(collection['rejected_candidates'])
        for item in collection['rejected_candidates']:
            self.assertTrue(item.get('url'))
            self.assertTrue(item.get('reason'))
        calls = collection.get('calls') or []
        summary = collection.get('call_summary') or {}
        self.assertEqual(summary.get('search', 0),
                         sum(1 for call in calls if call['capability'] == 'search'))
        self.assertEqual(summary.get('fetch', 0),
                         sum(1 for call in calls if call['capability'] == 'fetch'))

    def test_collection_units_match_seed(self):
        collection = load_collection()
        seed_ids = [unit.knowledge_id for unit in load_seed_units()]
        collection_ids = [item['knowledge_id'] for item in collection['units']]
        self.assertEqual(seed_ids, collection_ids)
        counts: dict[str, int] = {}
        for item in collection['units']:
            counts[item['kb']] = counts.get(item['kb'], 0) + 1
        self.assertEqual(collection['kb_coverage'], counts)


class LegacySeedStillParsesTests(unittest.TestCase):
    def test_parse_units_accepts_old_seed_text(self):
        units = parse_units(OLD_SEED.read_text(encoding='utf-8'), source='old')
        self.assertEqual(len(units), 32)
        self.assertTrue(all(unit.kb in KB_IDS for unit in units))


if __name__ == '__main__':
    unittest.main()
