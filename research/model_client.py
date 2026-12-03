"""OpenCode Zen 模型客户端：通过本地 opencode CLI 调用免费模型。

为什么走 CLI 而不是 HTTP：Zen 的正确入口是官方 OpenCode Agent（`opencode run`），
它负责会话、鉴权与免费额度检查；直接拼 HTTP 端点既不合规也不稳定。

使用约束：

- 只调用 ``opencode/`` 前缀的 Zen 模型（免费档），不碰 ``opencode-go`` 付费路径；
- 每次调用都是一次真实网络请求，**不进自动测试**；测试用注入的 runner 验证解析与错误；
- 输出是模型原始文本，调用方必须自己做结构校验（例如 JSON schema），不能直接当事实。
"""
from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Sequence

#: 本地 OpenCode 可执行文件（仓库自带版本）。
DEFAULT_EXE = Path('.toolchain/opencode/1.18.35/opencode.exe')
#: 默认模型：Zen 免费档，2026-12-03 实测可用。
DEFAULT_MODEL = 'opencode/deepseek-v4.1-flash-free'

#: runner 签名：命令行 → (退出码, stdout, stderr)；测试注入，生产用 subprocess。
Runner = Callable[[Sequence[str], float], tuple[int, str, str]]


class ZenClientError(RuntimeError):
    """模型调用失败（不可用/超时/非零退出/空输出）。"""


def _default_runner(argv: Sequence[str], timeout: float) -> tuple[int, str, str]:
    proc = subprocess.run(list(argv), capture_output=True, text=True,
                          timeout=timeout, encoding='utf-8', errors='replace')
    return proc.returncode, proc.stdout or '', proc.stderr or ''


@dataclass
class ZenCliClient:
    """最小可用的 Zen 客户端：一次调用拿一段文本。"""

    model: str = DEFAULT_MODEL
    exe: str = ''
    timeout: float = 120.0
    runner: Runner | None = None

    def __post_init__(self) -> None:
        if not self.model.startswith('opencode/'):
            raise ValueError('只允许 opencode/ 前缀的 Zen 免费模型')
        self._exe = str(self.exe or DEFAULT_EXE)
        self._runner = self.runner or _default_runner

    # ------------------------------------------------------------------ 查询
    def available(self) -> tuple[bool, str]:
        path = Path(self._exe)
        if not path.is_file():
            return False, f'opencode 可执行文件不存在: {path}'
        return True, 'ok'

    # ------------------------------------------------------------------ 调用
    def complete(self, prompt: str, *, timeout: float | None = None) -> str:
        """执行一次 ``opencode run``，返回模型文本；失败抛 :class:`ZenClientError`。"""
        if not str(prompt or '').strip():
            raise ValueError('prompt 不能为空')
        ok, reason = self.available()
        if not ok:
            raise ZenClientError(reason)
        argv = [self._exe, 'run', '--model', self.model, prompt]
        try:
            code, stdout, stderr = self._runner(argv, timeout or self.timeout)
        except subprocess.TimeoutExpired as exc:
            raise ZenClientError(f'调用超时（{timeout or self.timeout}s）') from exc
        except OSError as exc:
            raise ZenClientError(f'无法启动 opencode: {exc}') from exc
        if code != 0:
            raise ZenClientError(
                f'opencode 退出码 {code}：{_tail(stderr) or _tail(stdout)}')
        text = _clean_output(stdout)
        if not text:
            raise ZenClientError('模型返回空输出')
        return text


def _clean_output(stdout: str) -> str:
    """去掉 TUI 噪声行（以 ``>`` 开头的状态行），保留正文。"""
    lines = [line for line in str(stdout or '').splitlines()
             if line.strip() and not line.lstrip().startswith('>')]
    return '\n'.join(lines).strip()


def _tail(text: str, limit: int = 300) -> str:
    value = str(text or '').strip()
    return value[-limit:]


# --------------------------------------------------------------------------- #
# OpenAI 兼容 HTTP 客户端（DashScope 等）
# --------------------------------------------------------------------------- #

#: 从 OpenCode 凭证文件读取 API key 的供应商名（本地便利，不写入仓库）。
OPENCODE_AUTH = Path.home() / '.local' / 'share' / 'opencode' / 'auth.json'
#: 阿里云百炼 OpenAI 兼容端点。
DASHSCOPE_BASE_URL = 'https://dashscope.aliyuncs.com/compatible-mode/v1'
DASHSCOPE_MODEL = 'qwen-plus'


def api_key_from_opencode(name: str = 'alibaba-cn') -> str:
    """从本机 OpenCode 凭证文件读取 API key；失败返回空串（不报错、不打印）。"""
    try:
        payload = json.loads(OPENCODE_AUTH.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return ''
    item = payload.get(name) if isinstance(payload, dict) else None
    return str((item or {}).get('key') or '')


@dataclass
class OpenAICompatibleClient:
    """OpenAI 兼容的 chat 客户端（DashScope 已验证可用）。

    网络抖动与限流会重试（指数退避）；4xx 里除 429 外不重试，避免把参数错误
    当成临时故障。``retries`` 是额外尝试次数，总尝试 = 1 + retries。
    """

    base_url: str = DASHSCOPE_BASE_URL
    model: str = DASHSCOPE_MODEL
    api_key: str = ''
    timeout: float = 60.0
    retries: int = 2
    backoff: float = 2.0
    poster: Callable[..., Any] | None = None
    sleeper: Callable[[float], None] | None = None

    def __post_init__(self) -> None:
        if not str(self.base_url or '').startswith('https://'):
            raise ValueError('base_url 必须是 https')
        if self.retries < 0:
            raise ValueError('retries 不能为负')
        self._key = self.api_key or api_key_from_opencode()
        self._poster = self.poster or _default_poster
        self._sleep = self.sleeper or __import__('time').sleep

    def available(self) -> tuple[bool, str]:
        if not self._key:
            return False, '缺少 API key（设置环境变量或写入 OpenCode 凭证）'
        return True, 'ok'

    def complete(self, prompt: str, *, timeout: float | None = None) -> str:
        if not str(prompt or '').strip():
            raise ValueError('prompt 不能为空')
        ok, reason = self.available()
        if not ok:
            raise ZenClientError(reason)
        body = {'model': self.model,
                'messages': [{'role': 'user', 'content': prompt}]}
        url = self.base_url.rstrip('/') + '/chat/completions'
        headers = {'Authorization': 'Bearer ' + self._key}
        last_error = ''
        for attempt in range(self.retries + 1):
            if attempt:
                self._sleep(self.backoff * (2 ** (attempt - 1)))
            try:
                status, text = self._poster(url, headers, body,
                                            timeout or self.timeout)
            except Exception as exc:  # 网络异常可重试
                last_error = f'{type(exc).__name__}: {exc}'
                continue
            if status in (429, 500, 502, 503, 504):
                last_error = f'HTTP {status}: {_tail(text)}'
                continue
            if status != 200:
                raise ZenClientError(f'HTTP {status}: {_tail(text)}')
            try:
                payload = json.loads(text)
                choices = payload.get('choices') or []
                content = (choices[0] or {}).get('message', {}).get('content', '')
            except (ValueError, AttributeError, IndexError) as exc:
                raise ZenClientError(f'响应解析失败: {exc}') from exc
            value = str(content or '').strip()
            if not value:
                raise ZenClientError('模型返回空内容')
            return value
        raise ZenClientError(f'重试 {self.retries} 次仍失败：{last_error}')


def _default_poster(url: str, headers: dict[str, str], body: dict[str, Any],
                    timeout: float) -> tuple[int, str]:
    import requests

    response = requests.post(url, json=body, headers=headers, timeout=timeout)
    return response.status_code, response.text


__all__ = ['DASHSCOPE_BASE_URL', 'DASHSCOPE_MODEL', 'DEFAULT_EXE', 'DEFAULT_MODEL',
           'OPENCODE_AUTH', 'OpenAICompatibleClient', 'Runner', 'ZenCliClient',
           'ZenClientError', 'api_key_from_opencode']
