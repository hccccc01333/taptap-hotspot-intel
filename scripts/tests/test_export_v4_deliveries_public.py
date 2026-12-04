"""公开交付导出的筛选/去重测试（离线）。"""
from __future__ import annotations

import unittest

from scripts.export_v4_deliveries_public import select_public_items


def item(event_id, title, **extra):
    return {'event_id': event_id, 'title': title, **extra}


class SelectPublicItemsTests(unittest.TestCase):
    def test_keeps_real_events(self) -> None:
        rows = [item('ark_1', '《明日方舟》公告'),
                item('xingbugudi', '星布谷地活动')]
        self.assertEqual([row['event_id'] for row in select_public_items({'deliveries': rows})],
                         ['ark_1', 'xingbugudi'])

    def test_excludes_shadow_and_bench_and_e2e(self) -> None:
        rows = [item('shadow_1', '影子 A'), item('shadow5_00', '影子 B'),
                item('shadow_bench_01', '基准 C'), item('bench_2', '基准 D'),
                item('e2e_ark', '端到端 E'), item('real', '真实 F')]
        result = select_public_items({'deliveries': rows})
        self.assertEqual([row['event_id'] for row in result], ['real'])

    def test_excludes_marker_in_id(self) -> None:
        rows = [item('x_shadow_case', 'x'), item('benchmark_case', 'y'),
                item('fixture_demo', 'z'), item('ok', '真实')]
        self.assertEqual([row['event_id'] for row in select_public_items({'deliveries': rows})],
                         ['ok'])

    def test_dedupes_normalized_titles(self) -> None:
        rows = [item('a', '《明日方舟》制作组通讯#70期'),
                item('b', '明日方舟 制作组通讯#70期'),
                item('c', '别的事件')]
        self.assertEqual([row['event_id'] for row in select_public_items({'deliveries': rows})],
                         ['a', 'c'])

    def test_skips_empty_title_and_bad_items(self) -> None:
        rows = [item('empty', '   '), 'not-a-dict', item('good', '正常')]
        self.assertEqual([row['event_id'] for row in select_public_items({'deliveries': rows})],
                         ['good'])

    def test_empty_index(self) -> None:
        self.assertEqual(select_public_items({}), [])
        self.assertEqual(select_public_items({'deliveries': []}), [])


if __name__ == '__main__':
    unittest.main()
