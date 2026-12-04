"""v4.0.0 发布清单测试（离线）。"""
from __future__ import annotations

import unittest

from release.finalize import FinalizeError, build_manifest


def gate(ready=True):
    return {'ready_for_release': ready, 'blocking_gates': [] if ready else ['G4'],
            'gates': [{'gate_id': 'G1', 'status': 'pass'}] * 8}


def evidence(green=True):
    return {'tests': {'green': green, 'suites': {'knowledge': 92,
                                                 'scripts': 335,
                                                 'research': 561}},
            'review': {'human_reviewed_deliveries': 12, 'reviewer': '张三'}}


class ManifestTests(unittest.TestCase):
    def test_builds_when_ready(self) -> None:
        manifest = build_manifest(version='v4.0.0', commit='a' * 40,
                                  gate_result=gate(), evidence=evidence(),
                                  generated_at='2026-12-04T17:30:00+08:00')
        self.assertEqual(manifest['version'], 'v4.0.0')
        self.assertEqual(manifest['gate']['total'], 8)
        self.assertEqual(manifest['tests']['suites']['research'], 561)

    def test_rejects_blocked_gate(self) -> None:
        with self.assertRaises(FinalizeError):
            build_manifest(version='v4.0.0', commit='a' * 40,
                           gate_result=gate(False), evidence=evidence(),
                           generated_at='2026-12-04T17:30:00+08:00')

    def test_rejects_bad_version_and_commit(self) -> None:
        with self.assertRaises(FinalizeError):
            build_manifest(version='v3.9.0', commit='a' * 40, gate_result=gate(),
                           evidence=evidence(), generated_at='2026-12-04T17:30:00+08:00')
        with self.assertRaises(FinalizeError):
            build_manifest(version='v4.0.0', commit='abc', gate_result=gate(),
                           evidence=evidence(), generated_at='2026-12-04T17:30:00+08:00')

    def test_rejects_not_green_tests(self) -> None:
        with self.assertRaises(FinalizeError):
            build_manifest(version='v4.0.0', commit='a' * 40, gate_result=gate(),
                           evidence=evidence(False), generated_at='2026-12-04T17:30:00+08:00')


if __name__ == '__main__':
    unittest.main()
