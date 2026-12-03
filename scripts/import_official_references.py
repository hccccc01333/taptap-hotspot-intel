"""Initialize, validate, or import the permission-gated official reference library.

This command performs no network access and does not fetch source pages.  It
writes metadata and structure patterns only; raw copy and images are rejected.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_json, output_lock  # noqa: E402
from context.official_reference_library import (  # noqa: E402
    build_empty_official_library,
    load_official_library,
    official_library_summary,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='官方参考库权限门控：初始化空骨架、校验或导入元数据')
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--init', metavar='OUTPUT', help='创建空的 pending_authorization 骨架')
    action.add_argument('--init-self-collected', metavar='OUTPUT',
                        help='创建空的 active_self_collected 骨架占位（写入前需先填来源与模式）')
    action.add_argument('--check', metavar='INPUT', help='只校验，不写入')
    action.add_argument('--input', metavar='INPUT', help='导入已授权的本地 JSON 元数据')
    parser.add_argument('--output', metavar='OUTPUT', help='导入输出路径')
    parser.add_argument('--grants', metavar='REGISTRY',
                        help='独立签名的可信授权 registry；非空库必需')
    parser.add_argument('--force', action='store_true', help='允许覆盖已存在的输出')
    args = parser.parse_args(argv)

    def write_output(output: Path, value: dict[str, Any]) -> None:
        with output_lock(output.parent):
            if output.exists() and not args.force:
                raise ValueError(f'输出已存在，未覆盖：{output}')
            atomic_write_json(output, value)

    def grant_context() -> tuple[Any, str | None]:
        if not args.grants:
            return None, None
        key = os.environ.get('V4_OFFICIAL_REFERENCE_GRANT_KEY')
        expected_digest = os.environ.get('V4_OFFICIAL_REFERENCE_REGISTRY_SHA256')
        if not key or not expected_digest:
            raise ValueError('缺少 grant 密钥或当前 registry SHA-256 环境变量')
        expected_digest = expected_digest.strip().lower()
        if not re.fullmatch(r'[0-9a-f]{64}', expected_digest):
            raise ValueError('当前 registry SHA-256 必须是 64 位十六进制')
        raw = Path(args.grants).read_bytes()
        actual_digest = hashlib.sha256(raw).hexdigest()
        if not hmac.compare_digest(actual_digest, expected_digest):
            raise ValueError('grant registry 不是运营方固定的当前版本')
        return json.loads(raw.decode('utf-8')), key

    try:
        if args.init or args.init_self_collected:
            target, self_collected = (args.init_self_collected, True) if args.init_self_collected else (args.init, False)
            if args.output or args.input or args.check or args.grants:
                parser.error('初始化只接受 OUTPUT，不能再传 --input/--output/--check/--grants')
            output = Path(target)
            library = build_empty_official_library()
            if self_collected:
                library['status'] = 'active_self_collected'
                library['note'] = ('自采集公开官方页面骨架：需填入来源溯源与结构模式后才能校验通过；'
                                   '公开页面仅作结构参考，不授权复制原文或图片。')
            write_output(output, library)
            print(json.dumps(official_library_summary(library), ensure_ascii=False)
                  if not self_collected else
                  json.dumps({'status': library['status'], 'note': library['note'],
                              'self_collected_sources': 0, 'patterns': 0}, ensure_ascii=False))
            return 0
        if args.check:
            if args.output or args.input or args.init:
                parser.error('--check 只接受 INPUT')
            registry, key = grant_context()
            library = load_official_library(args.check, grant_registry=registry, grant_key=key)
            print(json.dumps(official_library_summary(
                library, grant_registry=registry, grant_key=key), ensure_ascii=False))
            return 0
        if not args.output:
            parser.error('--input 必须同时提供 --output')
        output = Path(args.output)
        registry, key = grant_context()
        library = load_official_library(args.input, grant_registry=registry, grant_key=key)
        write_output(output, library)
        print(json.dumps(official_library_summary(
            library, grant_registry=registry, grant_key=key), ensure_ascii=False))
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f'官方参考库导入失败：{error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
