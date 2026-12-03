"""research.model_client 测试：解析、错误与不触网约束。"""
from __future__ import annotations

import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from research.model_client import (
    OpenAICompatibleClient,
    ZenCliClient,
    ZenClientError,
)


def fake_runner(code: int = 0, stdout: str = '', stderr: str = ''):
    calls: list[list[str]] = []

    def runner(argv, timeout):
        calls.append(list(argv))
        return code, stdout, stderr

    return runner, calls


class ClientTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.exe = Path(self._tmp.name) / 'opencode.exe'
        self.exe.write_text('stub', encoding='utf-8')

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def client(self, **kwargs) -> ZenCliClient:
        kwargs.setdefault('exe', str(self.exe))
        return ZenCliClient(**kwargs)

    def test_rejects_paid_prefix(self) -> None:
        with self.assertRaises(ValueError):
            ZenCliClient(model='opencode-go/hy4', exe=str(self.exe))

    def test_missing_exe_is_unavailable(self) -> None:
        client = ZenCliClient(exe=str(Path(self._tmp.name) / 'missing.exe'))
        available, reason = client.available()
        self.assertFalse(available)
        self.assertIn('不存在', reason)
        with self.assertRaises(ZenClientError):
            client.complete('hi')

    def test_complete_strips_tui_lines(self) -> None:
        runner, calls = fake_runner(stdout='> build · model\n{"ok": true}\n')
        client = self.client(runner=runner)
        text = client.complete('prompt')
        self.assertEqual(text, '{"ok": true}')
        self.assertEqual(calls[0][:4], [str(self.exe), 'run', '--model',
                                        'opencode/deepseek-v4.1-flash-free'])

    def test_nonzero_exit_raises(self) -> None:
        runner, _ = fake_runner(code=2, stderr='boom')
        client = self.client(runner=runner)
        with self.assertRaises(ZenClientError) as ctx:
            client.complete('prompt')
        self.assertIn('退出码 2', str(ctx.exception))

    def test_empty_output_raises(self) -> None:
        runner, _ = fake_runner(stdout='   \n')
        client = self.client(runner=runner)
        with self.assertRaises(ZenClientError):
            client.complete('prompt')

    def test_blank_prompt_rejected(self) -> None:
        runner, _ = fake_runner(stdout='x')
        client = self.client(runner=runner)
        with self.assertRaises(ValueError):
            client.complete('   ')

    def test_timeout_raises(self) -> None:
        import subprocess

        def runner(argv, timeout):
            raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)

        client = self.client(runner=runner)
        with self.assertRaises(ZenClientError) as ctx:
            client.complete('prompt')
        self.assertIn('超时', str(ctx.exception))


class OpenAICompatibleTests(unittest.TestCase):
    def client(self, poster, **kwargs):
        kwargs.setdefault('base_url', 'https://api.example.com/v1')
        kwargs.setdefault('model', 'qwen-plus')
        kwargs.setdefault('api_key', 'test-key')
        return OpenAICompatibleClient(poster=poster, **kwargs)

    def test_complete_parses_content(self) -> None:
        calls = []

        def poster(url, headers, body, timeout):
            calls.append((url, headers, body, timeout))
            return 200, json.dumps({'choices': [{'message': {'content': '  {"ok": true}  '}}]})

        client = self.client(poster)
        text = client.complete('prompt')
        self.assertEqual(text, '{"ok": true}')
        self.assertTrue(calls[0][0].endswith('/chat/completions'))
        self.assertEqual(calls[0][1]['Authorization'], 'Bearer test-key')
        self.assertEqual(calls[0][2]['model'], 'qwen-plus')

    def test_non_200_raises(self) -> None:
        client = self.client(lambda *a: (429, 'rate limited'), retries=0)
        with self.assertRaises(ZenClientError) as ctx:
            client.complete('prompt')
        self.assertIn('429', str(ctx.exception))

    def test_empty_content_raises(self) -> None:
        client = self.client(lambda *a: (200, json.dumps({'choices': [{'message': {'content': ''}}]})), retries=0)
        with self.assertRaises(ZenClientError):
            client.complete('prompt')

    def test_missing_key_unavailable(self) -> None:
        with mock.patch.object(Path, 'read_text', side_effect=OSError('no file')):
            client = OpenAICompatibleClient(api_key='', poster=lambda *a: (200, '{}'))
        available, reason = client.available()
        self.assertFalse(available)
        self.assertIn('API key', reason)

    def test_rejects_non_https(self) -> None:
        with self.assertRaises(ValueError):
            OpenAICompatibleClient(base_url='http://x', api_key='k')


class ProviderSmokeTests(unittest.TestCase):
    def test_real_smoke_is_opt_in(self) -> None:
        # 真实调用需要网络与额度；只在显式设置 RUN_MODEL_SMOKE 时执行。
        import os
        if os.environ.get('RUN_MODEL_SMOKE') != '1':
            self.skipTest('真实模型冒烟需要 RUN_MODEL_SMOKE=1')


if __name__ == '__main__':
    unittest.main()
