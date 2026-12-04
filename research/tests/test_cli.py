"""research.cli 测试：--planner 参数映射与模型降级（不联网、不写仓库目录）。

覆盖：
- ``--planner template/auto`` 行为不变；
- ``--planner model`` 走 ``plan_with_model``：注入 fake caller 正常出题；无 key /
  非法 JSON / 调用异常都降级模板并记录，退出码仍是 0（失败不中断研究）；
- ``--planner model-legacy`` 保留旧 ``ModelPlanner`` 路径（不可用仍退出 3）。

所有测试都注入 fake 调用器或空凭证环境，不实例化真实联网客户端。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from typing import ClassVar
from unittest import mock

from research import cli
from research.model_planner import DEEPSEEK_API_KEY_ENV

#: 冻结页面样本（离线回放，不联网）；用于验证「模型失败不中断研究」。
FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'pages'

#: 新适配器（plan_with_model）接受的输出。
VALID_OUTPUT = ('{"questions":[{"id":"deadline","text":"活动截止时间是什么？",'
                '"kind":"date","priority":"p0","keywords":["截止"]}]}')
#: 旧 ModelPlanner 接受的输出（parse_questions 要求 id 3-24 字符）。
LEGACY_OUTPUT = ('{"questions":[{"id":"legacy_question","text":"官方是否确认？",'
                 '"kind":"presence","priority":"p0","keywords":["确认"]}]}')


class FakeCaller:
    """新适配器的 :class:`~research.model_planner.ModelCaller` 替身。"""

    model = 'fake/caller'

    def __init__(self, output: str = VALID_OUTPUT,
                 error: Exception | None = None) -> None:
        self.output = output
        self.error = error
        self.prompts: list[str] = []
        self.timeouts: list[float] = []

    def available(self) -> tuple[bool, str]:
        return True, 'ok'

    def call(self, prompt: str, *, timeout: float) -> str:
        self.prompts.append(prompt)
        self.timeouts.append(timeout)
        if self.error is not None:
            raise self.error
        return self.output


class LegacyClient:
    """旧 ``ModelPlanner(client=...)`` 的 ``client.complete`` 替身。"""

    model = 'legacy/stub'

    def __init__(self, output: str = LEGACY_OUTPUT, *,
                 enabled: bool = True,
                 error: Exception | None = None) -> None:
        self.output = output
        self.enabled = enabled
        self.error = error
        self.calls = 0

    def available(self) -> tuple[bool, str]:
        return self.enabled, ('ok' if self.enabled else '未配置 API key')

    def complete(self, prompt: str, *, timeout: float | None = None) -> str:
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.output


def base_args(tmp: str) -> list[str]:
    """最小离线参数：--plan-only 不进入取证，不会触网也不会写事件包。"""
    return ['--title', '海风灯塔主题活动公告', '--urls', 'https://a.com/1',
            '--event-type', 'event', '--plan-only',
            '--out', str(Path(tmp) / 'research'),
            '--delivery-dir', str(Path(tmp) / 'deliveries')]


def run_main(argv: list[str], **kwargs) -> tuple[int, str, str]:
    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = cli.main(argv, **kwargs)
    return code, stdout.getvalue(), stderr.getvalue()


class PlannerArgsTests(unittest.TestCase):
    def test_default_is_auto(self) -> None:
        self.assertEqual(cli.build_parser().parse_args([]).planner, 'auto')

    def test_choices_map_to_namespace(self) -> None:
        parser = cli.build_parser()
        for choice in ('auto', 'template', 'model', 'model-legacy'):
            self.assertEqual(parser.parse_args(['--planner', choice]).planner,
                             choice, choice)

    def test_unknown_choice_rejected(self) -> None:
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit):
            cli.build_parser().parse_args(['--planner', 'model_v2'])


class TemplatePlannerTests(unittest.TestCase):
    def test_template_plan_only_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_main(base_args(tmp) + ['--planner', 'template'])
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['planner'], {'planner': 'template'})
        self.assertEqual(payload['plan']['planner'], 'template')
        self.assertTrue(payload['plan']['questions'])


class ModelPlannerTests(unittest.TestCase):
    def test_injected_caller_drives_plan(self) -> None:
        caller = FakeCaller()
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_main(base_args(tmp) + ['--planner', 'model'],
                                      planner_caller=caller)
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        info = payload['planner']
        self.assertEqual(info['planner'], 'model')
        self.assertFalse(info['degraded'])
        self.assertEqual(info['adapter'], 'research-model-planner-v0.2')
        self.assertTrue(info['call']['ok'])
        self.assertEqual(payload['plan']['planner'], 'model')
        self.assertEqual(payload['plan']['questions'][0]['question_id'], 'deadline')
        self.assertEqual(len(caller.prompts), 1)

    def test_without_key_degrades_to_template(self) -> None:
        with mock.patch.dict(os.environ, {DEEPSEEK_API_KEY_ENV: ''}), \
                tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_main(base_args(tmp) + ['--planner', 'model'])
        self.assertEqual(code, 0, err)  # 不再因为缺 key 退出 3
        payload = json.loads(out)
        info = payload['planner']
        self.assertEqual(info['planner'], 'template_fallback')
        self.assertTrue(info['degraded'])
        self.assertIn('未配置', info['model_error'])
        self.assertIn('降级模板', err)  # 降级要在 stderr 留痕
        self.assertEqual(payload['plan']['planner'], 'template')
        self.assertTrue(payload['plan']['questions'])

    def test_invalid_json_degrades_to_template(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_main(
                base_args(tmp) + ['--planner', 'model'],
                planner_caller=FakeCaller('这不是 JSON'))
        self.assertEqual(code, 0, err)
        info = json.loads(out)['planner']
        self.assertEqual(info['planner'], 'template_fallback')
        self.assertIn('ModelPlanParseError', info['model_error'])

    def test_caller_error_degrades_without_aborting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_main(
                base_args(tmp) + ['--planner', 'model'],
                planner_caller=FakeCaller(error=RuntimeError('boom')))
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload['planner']['planner'], 'template_fallback')
        self.assertIn('boom', payload['planner']['model_error'])
        self.assertTrue(payload['plan']['questions'])


class ModelFailureEndToEndTests(unittest.TestCase):
    def test_degraded_plan_still_runs_research(self) -> None:
        page = json.loads((FIXTURES / 'event_notice_full.json')
                          .read_text(encoding='utf-8'))
        with tempfile.TemporaryDirectory() as tmp:
            argv = ['--title', '海风灯塔主题活动公告',
                    '--urls', page['url'], '--event-type', 'event',
                    '--planner', 'model', '--fixtures', str(FIXTURES),
                    '--no-delivery', '--json',
                    '--out', str(Path(tmp) / 'research'),
                    '--delivery-dir', str(Path(tmp) / 'deliveries')]
            code, out, err = run_main(argv,
                                      planner_caller=FakeCaller('不是 JSON'))
            payload = json.loads(out)
            pack_written = Path(payload['pack_dir']).is_dir()
        # 模型输出不合法 → 降级模板，但研究照常取证并写出事件包。
        self.assertEqual(code, 0, err)
        self.assertTrue(payload['ok'])
        self.assertTrue(pack_written)
        self.assertEqual(payload['planner']['planner'], 'template_fallback')
        self.assertIn('ModelPlanParseError', payload['planner']['model_error'])
        self.assertEqual(payload['sources_attempted'], ['src1'])
        self.assertGreater(payload['facts_total'], 0)


class ProviderLogTests(unittest.TestCase):
    """降级审计要随 provider-calls.json 落盘（研究目录里的 notes 留痕）。"""

    class RouterStub:
        limits: ClassVar[dict[str, int]] = {'fetch': 2}
        history: ClassVar[tuple] = ()

    def test_fallbacks_are_recorded(self) -> None:
        fallbacks = [{'url': 'https://a.com/1', 'status': 'degraded',
                      'degraded': True, 'ok': False}]
        with tempfile.TemporaryDirectory() as tmp:
            path = cli._write_provider_log(self.RouterStub(), Path(tmp),
                                           fallbacks=fallbacks)
            payload = json.loads(path.read_text(encoding='utf-8'))
        self.assertEqual(payload['schema'], 'research-provider-calls-v0.1')
        self.assertEqual(payload['calls'], [])
        self.assertTrue(payload['fallbacks'][0]['degraded'])
        self.assertFalse(payload['fallbacks'][0]['ok'])

    def test_no_fallback_key_without_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = cli._write_provider_log(self.RouterStub(), Path(tmp))
            payload = json.loads(path.read_text(encoding='utf-8'))
        self.assertNotIn('fallbacks', payload)


class LegacyPlannerTests(unittest.TestCase):
    def test_model_legacy_uses_old_model_planner(self) -> None:
        client = LegacyClient()
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_main(
                base_args(tmp) + ['--planner', 'model-legacy'],
                legacy_client=client)
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload['planner']['planner'], 'model')
        self.assertEqual(payload['plan']['planner'], 'model')
        self.assertEqual(payload['plan']['questions'][0]['question_id'],
                         'legacy_question')
        self.assertEqual(client.calls, 1)

    def test_model_legacy_unavailable_exits_3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, _out, err = run_main(
                base_args(tmp) + ['--planner', 'model-legacy'],
                legacy_client=LegacyClient(enabled=False))
        self.assertEqual(code, 3)
        self.assertIn('模型规划不可用', err)

    def test_model_legacy_invalid_json_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_main(
                base_args(tmp) + ['--planner', 'model-legacy'],
                legacy_client=LegacyClient(output='不是 JSON'))
        self.assertEqual(code, 0, err)
        info = json.loads(out)['planner']
        self.assertEqual(info['planner'], 'template_fallback')
        self.assertIn('ModelPlannerError', info['model_error'])


class AutoPlannerTests(unittest.TestCase):
    def test_auto_template_when_client_unavailable(self) -> None:
        client = LegacyClient(enabled=False)
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_main(base_args(tmp) + ['--planner', 'auto'],
                                      legacy_client=client)
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload['planner'], {'planner': 'template'})
        self.assertEqual(payload['plan']['planner'], 'template')
        self.assertEqual(client.calls, 0)

    def test_auto_uses_client_when_available(self) -> None:
        client = LegacyClient()
        with tempfile.TemporaryDirectory() as tmp:
            code, out, err = run_main(base_args(tmp) + ['--planner', 'auto'],
                                      legacy_client=client)
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload['planner']['planner'], 'model')
        self.assertEqual(payload['plan']['planner'], 'model')
        self.assertEqual(client.calls, 1)


if __name__ == '__main__':
    unittest.main()
