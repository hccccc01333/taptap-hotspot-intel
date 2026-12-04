"""V3 交付冻结开关测试（不写生产库）。"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from agent_v3.freeze import (
    DeliveryFrozen,
    ENV_FLAG,
    delivery_frozen,
    require_delivery_writable,
)


class FreezeTests(unittest.TestCase):
    def test_default_off(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(ENV_FLAG, None)
            self.assertFalse(delivery_frozen())
            self.assertIsNone(require_delivery_writable())

    def test_truthy_values(self) -> None:
        for value in ('1', 'true', 'YES', 'on'):
            with self.subTest(value=value), mock.patch.dict(
                    os.environ, {ENV_FLAG: value}):
                self.assertTrue(delivery_frozen())

    def test_falsey_values(self) -> None:
        for value in ('0', 'off', 'false', ''):
            with self.subTest(value=value), mock.patch.dict(
                    os.environ, {ENV_FLAG: value}):
                self.assertFalse(delivery_frozen())

    def test_guard_raises_when_frozen(self) -> None:
        with mock.patch.dict(os.environ, {ENV_FLAG: '1'}):
            with self.assertRaises(DeliveryFrozen):
                require_delivery_writable()


if __name__ == '__main__':
    unittest.main()
