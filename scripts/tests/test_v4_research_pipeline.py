"""自动研究流水线测试：去重、幂等与端到端（离线）。"""
from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    'v4_research_pipeline', ROOT / 'scripts' / 'v4_research_pipeline.py')
MODULE = importlib.util.module_from_spec(_SPEC)
assert _SPEC.loader is not None
_SPEC.loader.exec_module(MODULE)

PAGE_VERSION = 'sha256:' + 'c' * 64
BODY = (
    '海风灯塔主题活动公告（合成）。\n'
    '本次活动由虚拟工作室「海风社」官方公布，将于2026年12月10日正式开启，持续至2026年12月31日。\n'
    '活动期间，玩家可以前往游戏内活动页参与「点亮灯塔」任务，每日完成一次任务即可获得一枚虚拟徽章，'
    '集齐五枚徽章可兑换限定头像框。\n'
    '官方提示：活动奖励领取需要绑定账号，未绑定账号的玩家无法领取。\n'
    '本次活动为虚构示例，仅用于验证研究流程，不代表任何真实游戏或平台的活动安排。')


def make_evidence(event_id: str, body: str = BODY) -> dict:
    return {
        'event': {'event_id': event_id,
                  'url': f'https://www.taptap.cn/moment/{event_id}',
                  'title': f'活动公告 {event_id}', 'source': '测试样本',
                  'published_at': '2026-12-02T10:00:00+08:00'},
        'article': {'title': f'活动公告 {event_id}', 'body': body,
                    'url': f'https://www.taptap.cn/moment/{event_id}',
                    'fetched_at': '2026-12-02T10:00:05+08:00',
                    'page_version': PAGE_VERSION},
        'acquisition': {'page_version': PAGE_VERSION,
                        'captures': [{'capture_id': 'cap1', 'page_version': PAGE_VERSION}]},
    }


class PipelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.evidence_dir = self.root / 'evidence'

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def write(self, folder: str, payload: dict) -> Path:
        path = self.evidence_dir / folder / 'evidence.json'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return path

    def test_collect_dedupes_and_skips_short(self) -> None:
        self.write('a1', make_evidence('evt_a'))
        self.write('a2', make_evidence('evt_a', BODY + '追加说明。'))
        self.write('short', make_evidence('evt_short', '太短了。'))
        events, skipped = MODULE.collect_events(
            MODULE.find_evidence(self.evidence_dir))
        self.assertEqual([item[0].event_id for item in events], ['evt_a'])
        self.assertEqual(len(skipped), 1)

    def test_pipeline_runs_and_is_idempotent(self) -> None:
        self.write('a1', make_evidence('evt_a'))
        out = self.root / 'out'
        code = MODULE.main(['--evidence-dir', str(self.evidence_dir),
                            '--out', str(out)])
        self.assertEqual(code, 0)
        report = json.loads((out / 'pipeline-report.json').read_text(encoding='utf-8'))
        self.assertEqual(report['summary']['processed'], 1)
        self.assertEqual(report['summary']['failed'], 0)
        self.assertTrue((out / 'pack' / 'evt_a' / 'evidence.json').is_file())

        code2 = MODULE.main(['--evidence-dir', str(self.evidence_dir),
                             '--out', str(out)])
        self.assertEqual(code2, 0)
        report2 = json.loads((out / 'pipeline-report.json').read_text(encoding='utf-8'))
        self.assertEqual(report2['summary']['processed'], 0)
        self.assertEqual(report2['summary']['skipped_done'], 1)
        # 幂等重跑时累计值仍反映账本中的总量。
        self.assertEqual(report2['summary']['cumulative']['events'], 1)
        self.assertGreater(report2['summary']['cumulative']['facts_delivered'], 0)

    def test_pipeline_builds_delivery(self) -> None:
        self.write('a1', make_evidence('evt_a'))
        out = self.root / 'out'
        delivery = self.root / 'delivery'
        code = MODULE.main(['--evidence-dir', str(self.evidence_dir),
                            '--out', str(out), '--delivery-dir', str(delivery)])
        self.assertEqual(code, 0)
        index = json.loads((delivery / 'index.json').read_text(encoding='utf-8'))
        self.assertEqual(len(index['deliveries']), 1)
        row = index['deliveries'][0]
        self.assertEqual(row['event_id'], 'evt_a')
        self.assertTrue(row['checks_passed'])
        self.assertEqual(row['status'], 'needs_review')

    def test_pipeline_survives_all_failures(self) -> None:
        bad = make_evidence('evt_bad')
        # 非法 page_version：build_event_pack 会拒绝，交付层没有 summary.json 也不能崩。
        bad['acquisition']['page_version'] = 'sha256:' + 'z' * 64
        bad['article']['page_version'] = 'sha256:' + 'z' * 64
        self.write('bad', bad)
        out = self.root / 'out'
        delivery = self.root / 'delivery'
        code = MODULE.main(['--evidence-dir', str(self.evidence_dir),
                            '--out', str(out), '--delivery-dir', str(delivery)])
        self.assertEqual(code, 1)
        report = json.loads((out / 'pipeline-report.json').read_text(encoding='utf-8'))
        self.assertEqual(report['summary']['failed'], 1)
        self.assertEqual(report['delivery_events'], 0)

    def test_infer_event_type(self) -> None:
        from research.planner import infer_event_type
        self.assertEqual(infer_event_type('鹅鸭杀×葫芦兄弟联动官宣'), 'collab')
        self.assertEqual(infer_event_type('新版本更新公告'), 'patch')
        self.assertEqual(infer_event_type('某游戏被指抄袭'), 'controversy')
        self.assertEqual(infer_event_type('二季度营收公布'), 'industry')
        self.assertEqual(infer_event_type('一条普通热点'), 'event')


if __name__ == '__main__':
    unittest.main()
