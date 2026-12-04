"""四组知识上下文构造的离线测试（不联网、不写文件、不调用模型）。

覆盖：A 组空上下文、B/C/D 的字符预算与裁剪、B 不带 id/阶段、C/D 带 id 与阶段、
D 的阶段过滤与需求观察「非代表性」标注、阶段推断不读参考标注、纯函数可复现。
"""
from __future__ import annotations

import re
import unittest

from business_knowledge.experiment import (
    ARMS,
    ARM_LABELS,
    ARM_MAX_CHARS,
    NEED_DISCLAIMER,
    Library,
    build_context,
    context_stats,
    infer_stage,
    knowledge_refs,
    load_library,
)

ID_RE = re.compile(r'TAP-[A-Z]{2,6}-\d{3}')
STAGE_TOKENS = ('reservation', 'testing', 'first_launch', 'long_term', 'unknown')

#: 复用的线索形状与 scripts/knowledge_ab_eval.py 一致（title/brief/reference_stage）。
CLUE_RESERVATION = {
    'title': '《雾海灯塔》首次开放预约',
    'brief': '一款叙事解谜新游首次在 TapTap 开放预约，官方未公布测试与上线时间。',
    'reference_stage': 'reservation',
}
CLUE_TESTING = {
    'title': '《元素旅团》开启首次删档测试招募',
    'brief': '回合制新游开启首测招募，玩家填写问卷抽取资格，测试为期两周。',
    'reference_stage': 'testing',
}
CLUE_LAUNCH = {
    'title': '《云端牧场》今日正式首发上线',
    'brief': '模拟经营新游结束预约，今日正式上线，首发期开放限时折扣与登录奖励。',
    'reference_stage': 'first_launch',
}


class ContextArmsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.library = load_library()

    def test_arm_a_has_no_context(self) -> None:
        label, text = build_context('A')
        self.assertEqual(label, ARM_LABELS['A'])
        self.assertEqual(text, '')
        # 显式给大预算也不注入任何东西
        self.assertEqual(build_context('A', clue=CLUE_RESERVATION, max_chars=5000)[1], '')

    def test_every_arm_respects_its_budget(self) -> None:
        for arm in ARMS:
            label, text = build_context(arm, clue=CLUE_RESERVATION)
            self.assertEqual(label, ARM_LABELS[arm])
            self.assertLessEqual(len(text), ARM_MAX_CHARS[arm], msg=arm)
        for arm in ('B', 'C', 'D'):
            self.assertTrue(build_context(arm, clue=CLUE_RESERVATION)[1], msg=arm)

    def test_unknown_arm_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            build_context('E')
        with self.assertRaises(ValueError):
            build_context('B', max_chars=-1)

    def test_b_is_prose_without_ids_or_stage_annotations(self) -> None:
        text = build_context('B', clue=CLUE_RESERVATION)[1]
        self.assertEqual(knowledge_refs(text), [])
        self.assertIsNone(ID_RE.search(text))
        self.assertNotIn('[KB', text)
        self.assertNotIn('约束：', text)
        for token in STAGE_TOKENS:
            self.assertNotIn(token, text, msg=token)

    def test_c_carries_ids_stages_and_constraints(self) -> None:
        text = build_context('C', clue=CLUE_RESERVATION)[1]
        refs = knowledge_refs(text)
        self.assertGreaterEqual(len(refs), 3)
        self.assertIn('约束：', text)
        self.assertIn('[KB', text)
        self.assertIn('复核 ', text)
        self.assertTrue(any(ref.startswith('TAP-CASE-') for ref in refs))
        self.assertTrue(any(ref.startswith('TAP-RESV-') for ref in refs))
        # 至少一条单元块带适用阶段
        self.assertRegex(text, r'\[TAP-[A-Z]{2,6}-\d{3}\]\[KB\d{2}\]\[[a-z_/]+\]')

    def test_c_does_not_include_player_needs(self) -> None:
        text = build_context('C', clue=CLUE_RESERVATION)[1]
        self.assertNotIn('TAP-NEED-', text)
        self.assertNotIn(NEED_DISCLAIMER, text)


class StageFilterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.library = load_library()

    def test_reservation_filter_keeps_only_reservation_units(self) -> None:
        text = build_context('D', clue=CLUE_RESERVATION)[1]
        refs = knowledge_refs(text)
        self.assertIn('TAP-RESV-001', refs)
        self.assertNotIn('TAP-TEST-001', refs)
        self.assertNotIn('TAP-LONG-001', refs)
        units = self.library.units
        allowed = {unit.knowledge_id for unit in units
                   if 'reservation' in unit.applicable_stage}
        for ref in refs:
            if ref.startswith('TAP-NEED-') or ref.startswith('TAP-CASE-'):
                continue
            self.assertIn(ref, allowed)

    def test_testing_filter_keeps_only_testing_units(self) -> None:
        text = build_context('D', clue=CLUE_TESTING)[1]
        refs = knowledge_refs(text)
        self.assertIn('TAP-TEST-001', refs)
        self.assertNotIn('TAP-RESV-001', refs)
        self.assertNotIn('TAP-LONG-001', refs)

    def test_stage_specific_units_rank_before_cross_stage_units(self) -> None:
        text = build_context('D', clue=CLUE_LAUNCH)[1]
        unit_rows = [line for line in text.splitlines()
                     if line.startswith('- [TAP-') and '[KB' in line]
        self.assertTrue(unit_rows)
        # 首条应是只适用于 first_launch 的专属单元，而不是跨阶段通用单元
        first_id = ID_RE.search(unit_rows[0]).group(0)
        unit = next(item for item in self.library.units
                    if item.knowledge_id == first_id)
        self.assertEqual(unit.applicable_stage, ('first_launch',))

    def test_d_marks_need_observations_as_non_representative(self) -> None:
        text = build_context('D', clue=CLUE_RESERVATION)[1]
        need_ids = re.findall(r'TAP-NEED-\d{3}', text)
        self.assertGreaterEqual(len(need_ids), 1)
        self.assertIn('TAP-NEED-001', need_ids)
        self.assertEqual(text.count(NEED_DISCLAIMER), len(need_ids))
        self.assertIn('非代表性', text)

    def test_d_ignores_reference_stage_label(self) -> None:
        # 线索说的是测试，但参考标注被写成 long_term：D 必须按文本推断，不能读标注。
        clue = dict(CLUE_TESTING, reference_stage='long_term')
        text = build_context('D', clue=clue)[1]
        refs = knowledge_refs(text)
        self.assertIn('TAP-TEST-001', refs)
        self.assertNotIn('TAP-LONG-001', refs)

    def test_explicit_stage_overrides_inference(self) -> None:
        text = build_context('D', clue=CLUE_TESTING, stage='long_term')[1]
        refs = knowledge_refs(text)
        self.assertIn('TAP-LONG-001', refs)
        self.assertNotIn('TAP-TEST-001', refs)

    def test_unknown_stage_uses_unknown_units(self) -> None:
        text = build_context('D', clue={'title': '传闻某游戏将更换发行商',
                                        'brief': '行业媒体转述匿名消息，厂商未回应。'})[1]
        refs = knowledge_refs(text)
        self.assertIn('TAP-METRIC-001', refs)
        self.assertNotIn('TAP-TEST-001', refs)


class InferenceTests(unittest.TestCase):
    def test_stage_clues(self) -> None:
        cases = (
            (CLUE_RESERVATION, 'reservation'),
            (CLUE_TESTING, 'testing'),
            (CLUE_LAUNCH, 'first_launch'),
            ({'title': '《星布谷地》1.2 版本更新上线',
              'brief': '已运营一年的生活模拟游戏发布 1.2 版本，新增地图与活动。'},
             'long_term'),
            ({'title': '某工作室新作在展会曝光，未公布定档信息',
              'brief': '展会上播放了一段概念 PV，官方未说明平台、测试或上线时间。'},
             'unknown'),
        )
        for clue, expected in cases:
            self.assertEqual(infer_stage(clue), expected, msg=clue['title'])

    def test_negated_phrases_do_not_flip_the_stage(self) -> None:
        self.assertEqual(infer_stage({'title': '新游开放预约，暂无测试计划'}), 'reservation')
        self.assertEqual(infer_stage({'title': '新游结束预约，今日正式上线'}), 'first_launch')
        self.assertEqual(infer_stage({'title': '游戏结束测试并正式上线'}), 'first_launch')

    def test_empty_clue_is_unknown(self) -> None:
        self.assertEqual(infer_stage(None), 'unknown')
        self.assertEqual(infer_stage({}), 'unknown')
        self.assertEqual(infer_stage('   '), 'unknown')


class BudgetAndCropTests(unittest.TestCase):
    def test_zero_budget_yields_nothing(self) -> None:
        self.assertEqual(build_context('B', clue=CLUE_RESERVATION, max_chars=0)[1], '')
        self.assertEqual(build_context('D', clue=CLUE_RESERVATION, max_chars=0)[1], '')

    def test_tight_budget_drops_whole_blocks_instead_of_cutting_them(self) -> None:
        text = build_context('C', clue=CLUE_RESERVATION, max_chars=500)[1]
        self.assertTrue(text)
        self.assertLessEqual(len(text), 500)
        for line in text.splitlines()[1:]:
            self.assertTrue(line.endswith('）'), msg=line[-20:])

    def test_tighter_budget_is_shorter(self) -> None:
        wide = build_context('D', clue=CLUE_RESERVATION)[1]
        narrow = build_context('D', clue=CLUE_RESERVATION, max_chars=900)[1]
        self.assertLessEqual(len(narrow), 900)
        self.assertLess(len(narrow), len(wide))

    def test_context_stats(self) -> None:
        self.assertEqual(context_stats([]), {'n': 0, 'min': 0, 'max': 0, 'mean': 0.0})
        self.assertEqual(context_stats([0, 100, 200]),
                         {'n': 3, 'min': 0, 'max': 200, 'mean': 100.0})


class PurityTests(unittest.TestCase):
    def test_same_input_same_output_and_no_mutation(self) -> None:
        clue = dict(CLUE_RESERVATION)
        first = build_context('D', clue=clue)
        second = build_context('D', clue=clue)
        self.assertEqual(first, second)
        self.assertEqual(clue, CLUE_RESERVATION)

    def test_empty_library_yields_empty_context(self) -> None:
        empty = Library()
        for arm in ('A', 'B', 'C', 'D'):
            self.assertEqual(build_context(arm, clue=CLUE_RESERVATION, library=empty)[1], '')

    def test_labels_are_stable(self) -> None:
        for arm in ARMS:
            label, _ = build_context(arm, clue=CLUE_RESERVATION)
            self.assertTrue(label.startswith(arm))
            self.assertEqual(label, ARM_LABELS[arm])


if __name__ == '__main__':
    unittest.main()
