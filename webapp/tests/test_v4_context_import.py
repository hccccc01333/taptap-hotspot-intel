"""V4 routes must import normally when memory/context.py is on sys.path."""
from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


class V4ContextImportTests(unittest.TestCase):
    def test_fastapi_import_keeps_v4_context_package(self):
        code = (
            "import webapp.main; "
            "import context; "
            "assert hasattr(context, '__path__'), context.__file__; "
            "from context.delivery import load_delivery_index"
        )
        result = subprocess.run(
            [sys.executable, '-X', 'utf8', '-c', code], cwd=ROOT,
            capture_output=True, text=True, encoding='utf-8', timeout=60)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
