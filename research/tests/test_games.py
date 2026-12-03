"""research.games 测试：种子词典匹配与书名号合并。"""
from __future__ import annotations

import unittest

from research.games import known_games, merge_games
from research.knowledge import extract_games


class KnownGamesTests(unittest.TestCase):
    def test_matches_alias(self) -> None:
        self.assertEqual(known_games('蔚蓝档案新学生爆料'), ('蔚蓝档案',))
        self.assertEqual(known_games('碧蓝档案国服活动'), ('蔚蓝档案',))

    def test_case_insensitive(self) -> None:
        self.assertEqual(known_games(' THE FINALS 第12赛季'), ('THE FINALS',))
        self.assertEqual(known_games('The Finals 更新'), ('THE FINALS',))

    def test_longest_alias_wins(self) -> None:
        # 「明日方舟：终末地」优先于短别名「终末地」，不重复计数。
        self.assertEqual(known_games('明日方舟：终末地罗德岛篇'), ('明日方舟：终末地',))
        self.assertEqual(known_games('终末地卫星干员一览'), ('明日方舟：终末地',))

    def test_short_alias_ignored(self) -> None:
        # 少于 3 字的别名不参与匹配。
        self.assertEqual(known_games('少前'), ())

    def test_multiple_games(self) -> None:
        names = known_games('鹅鸭杀联动葫芦娃，蔚蓝档案也有新学生')
        self.assertIn('鹅鸭杀', names)
        self.assertIn('蔚蓝档案', names)

    def test_no_match(self) -> None:
        self.assertEqual(known_games('一条普通热点'), ())


class ExtractMergeTests(unittest.TestCase):
    def test_seed_extends_book_title(self) -> None:
        self.assertEqual(extract_games('《THE FINALS》第12赛季'), ('THE FINALS',))
        extended = extract_games('《THE FINALS》第12赛季', use_seed=True)
        self.assertIn('THE FINALS', extended)

    def test_seed_only_when_enabled(self) -> None:
        self.assertEqual(extract_games('蔚蓝档案新学生爆料'), ())
        self.assertEqual(extract_games('蔚蓝档案新学生爆料', use_seed=True),
                         ('蔚蓝档案',))

    def test_merge_games_dedupes(self) -> None:
        self.assertEqual(merge_games(('A', 'B'), ('B', 'C')), ('A', 'B', 'C'))


if __name__ == '__main__':
    unittest.main()
