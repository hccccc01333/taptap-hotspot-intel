"""research.benchmark 测试：冻结、校验与可复现运行。"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from research.benchmark import (
    BenchmarkError,
    build_manifest,
    load_manifest,
    run_manifest,
    verify_case,
    write_manifest,
)

BODY = (
    '海风灯塔主题活动公告（合成）。\n'
    '本次活动由虚拟工作室「海风社」官方公布，将于2026年12月10日正式开启，持续至2026年12月31日。\n'
    '活动期间，玩家可以前往游戏内活动页参与「点亮灯塔」任务，每日完成一次任务即可获得一枚虚拟徽章，'
    '集齐五枚徽章可兑换限定头像框。\n'
    '官方提示：活动奖励领取需要绑定账号，未绑定账号的玩家无法领取。\n'
    '本次活动为虚构示例，仅用于验证研究流程，不代表任何真实游戏或平台的活动安排。')


def make_evidence(event_id: str, body: str, page_version: str) -> dict:
    return {
        'event': {'event_id': event_id,
                  'url': f'https://www.taptap.cn/moment/{event_id}',
                  'title': f'活动公告 {event_id}', 'source': '测试样本',
                  'published_at': '2026-12-02T10:00:00+08:00'},
        'article': {'title': f'活动公告 {event_id}', 'body': body,
                    'url': f'https://www.taptap.cn/moment/{event_id}',
                    'fetched_at': '2026-12-02T10:00:05+08:00',
                    'page_version': page_version},
        'acquisition': {'page_version': page_version,
                        'captures': [{'capture_id': 'cap1', 'page_version': page_version}]},
    }


class ManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.evidence = self.root / 'evidence'

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, folder: str, payload: dict) -> Path:
        path = self.evidence / folder / 'evidence.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return path

    def test_build_dedupes_and_records_hash(self) -> None:
        self.write('a1', make_evidence('evt_a', BODY, 'sha256:' + 'a' * 64))
        self.write('a2', make_evidence('evt_a', BODY + '追加说明。', 'sha256:' + 'b' * 64))
        self.write('short', make_evidence('evt_short', '太短。', 'sha256:' + 'c' * 64))
        manifest = build_manifest(self.evidence)
        self.assertEqual([case.event_id for case in manifest.cases], ['evt_a'])
        case = manifest.cases[0]
        self.assertEqual(case.body_chars, len(BODY + '追加说明。'))
        self.assertEqual(len(case.body_sha256), 64)
        self.assertEqual(len(manifest.skipped), 1)
        self.assertEqual(len(manifest.digest), 64)

    def test_empty_dir_rejected(self) -> None:
        self.evidence.mkdir(parents=True)
        with self.assertRaises(BenchmarkError):
            build_manifest(self.evidence)

    def test_round_trip_keeps_digest(self) -> None:
        self.write('a1', make_evidence('evt_a', BODY, 'sha256:' + 'a' * 64))
        manifest = build_manifest(self.evidence)
        path = write_manifest(manifest, self.root / 'bench.json')
        restored = load_manifest(path)
        self.assertEqual(restored.digest, manifest.digest)
        self.assertEqual(restored.cases[0].page_version, manifest.cases[0].page_version)

    def test_verify_detects_changed_body(self) -> None:
        path = self.write('a1', make_evidence('evt_a', BODY, 'sha256:' + 'a' * 64))
        manifest = build_manifest(self.evidence)
        case = manifest.cases[0]
        ok, reason = verify_case(case)
        self.assertTrue(ok, reason)
        # 正文变化但 page_version 不变：必须被哈希校验拦住。
        path.write_text(json.dumps(make_evidence('evt_a', BODY + '修改。',
                                                 'sha256:' + 'a' * 64),
                                   ensure_ascii=False), encoding='utf-8')
        ok, reason = verify_case(case)
        self.assertFalse(ok)
        self.assertIn('正文哈希', reason)

    def test_verify_detects_version_change(self) -> None:
        path = self.write('a1', make_evidence('evt_a', BODY, 'sha256:' + 'a' * 64))
        manifest = build_manifest(self.evidence)
        case = manifest.cases[0]
        path.write_text(json.dumps(make_evidence('evt_a', BODY, 'sha256:' + 'd' * 64),
                                   ensure_ascii=False), encoding='utf-8')
        ok, reason = verify_case(case)
        self.assertFalse(ok)
        self.assertIn('page_version', reason)

    def test_verify_detects_missing_file(self) -> None:
        path = self.write('a1', make_evidence('evt_a', BODY, 'sha256:' + 'a' * 64))
        manifest = build_manifest(self.evidence)
        path.unlink()
        ok, reason = verify_case(manifest.cases[0])
        self.assertFalse(ok)
        self.assertIn('不存在', reason)


class RunTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.evidence = self.root / 'evidence'
        path = self.evidence / 'a1' / 'evidence.json'
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(make_evidence('evt_a', BODY, 'sha256:' + 'a' * 64),
                                   ensure_ascii=False), encoding='utf-8')

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_run_manifest_is_reproducible(self) -> None:
        manifest = build_manifest(self.evidence)
        first = run_manifest(manifest, event_types=('event',))
        second = run_manifest(manifest, event_types=('event',))
        self.assertEqual(first['manifest_digest'], second['manifest_digest'])
        self.assertEqual(first['summary']['runs'], 1)
        self.assertEqual(first['summary']['mean_coverage_ratio'],
                         second['summary']['mean_coverage_ratio'])
        self.assertEqual(first['runs'][0]['facts_verified'],
                         second['runs'][0]['facts_verified'])

    def test_run_case_flags_reject_changed_file(self) -> None:
        manifest = build_manifest(self.evidence)
        path = Path(manifest.cases[0].evidence_path)
        path.write_text(json.dumps(make_evidence('evt_a', BODY + '修改。',
                                                 'sha256:' + 'a' * 64),
                                   ensure_ascii=False), encoding='utf-8')
        report = run_manifest(manifest, event_types=('event',))
        self.assertEqual(report['summary']['runs'], 0)
        self.assertEqual(report['summary']['failures'], 1)


if __name__ == '__main__':
    unittest.main()
