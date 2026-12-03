"""Sign the independent official-reference grant registry.

The HMAC key is read only from V4_OFFICIAL_REFERENCE_GRANT_KEY.  It must be an
operator-controlled secret of at least 32 bytes and must never be committed,
placed in candidate metadata, or passed on the command line.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.file_io import atomic_write_text, output_lock  # noqa: E402
from context.official_reference_library import (  # noqa: E402
    GRANT_REGISTRY_SCHEMA,
    sign_grant_registry,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='签名官方参考库可信授权清单')
    parser.add_argument('--input', required=True, help='仅含 schema/grants 的未签名 JSON')
    parser.add_argument('--output', required=True, help='签名后的 registry 输出路径')
    parser.add_argument('--force', action='store_true', help='允许覆盖已存在的输出')
    args = parser.parse_args(argv)
    try:
        output = Path(args.output)
        key = os.environ.get('V4_OFFICIAL_REFERENCE_GRANT_KEY')
        if not key:
            raise ValueError('缺少环境变量 V4_OFFICIAL_REFERENCE_GRANT_KEY')
        value = json.loads(Path(args.input).read_text(encoding='utf-8'))
        if not isinstance(value, dict) or value.get('schema') != GRANT_REGISTRY_SCHEMA:
            raise ValueError('未签名 registry schema 非法')
        if set(value) != {'schema', 'grants'}:
            raise ValueError('未签名 registry 只能包含 schema/grants')
        registry = sign_grant_registry(value['grants'], key)
        payload = json.dumps(registry, ensure_ascii=False, indent=2)
        with output_lock(output.parent):
            if output.exists() and not args.force:
                raise ValueError(f'输出已存在，未覆盖：{output}')
            atomic_write_text(output, payload)
        print(json.dumps({'schema': registry['schema'], 'grants': len(registry['grants']),
                          'signed': True,
                          'registry_sha256': hashlib.sha256(payload.encode('utf-8')).hexdigest()},
                         ensure_ascii=False))
        return 0
    except (OSError, ValueError, json.JSONDecodeError) as error:
        print(f'授权清单签名失败：{error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
