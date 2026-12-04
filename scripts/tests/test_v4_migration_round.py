"""迁移轮编排测试（离线，不跑真实子进程）。"""
from __future__ import annotations

import subprocess
import unittest

from scripts.v4_migration_round import build_steps, run_steps


class Args:
    takeover = False
    takeover_limit = 1
    budget = 0.1
    v3_db = 'v3.sqlite'
    takeover_state = 'state.json'
    takeover_out = 'out'
    delivery_dir = 'deliveries'
    pack_root = 'data/v4'
    context_db = 'events.sqlite'
    judges = 'judges.json'
    ops_store = 'ops.sqlite'
    skip_ingest = False
    skip_event_engine = False
    skip_judges = False
    skip_eval = False
    skip_memory = False
    skip_strategy = False
    memory_db = 'mem.sqlite'


class BuildStepsTests(unittest.TestCase):
    def test_default_steps_are_ingest_then_judges(self) -> None:
        names = [step['name'] for step in build_steps(Args())]
        self.assertEqual(names, ['ingest_packs', 'event_engine', 'ingest_judgments',
                                 'eval_from_store', 'write_memory',
                                 'strategy_proposals'])

    def test_takeover_prepended(self) -> None:
        args = Args()
        args.takeover = True
        names = [step['name'] for step in build_steps(args)]
        self.assertEqual(names, ['takeover', 'ingest_packs', 'event_engine',
                                 'ingest_judgments', 'eval_from_store',
                                 'write_memory', 'strategy_proposals'])

    def test_skips(self) -> None:
        args = Args()
        args.skip_ingest = True
        args.skip_event_engine = True
        args.skip_judges = True
        args.skip_eval = True
        args.skip_memory = True
        args.skip_strategy = True
        self.assertEqual(build_steps(args), [])


class RunStepsTests(unittest.TestCase):
    def test_dry_run_does_not_execute(self) -> None:
        calls = []
        steps = [{'name': 'a', 'cmd': ['echo', 'a'], 'required': True}]
        records = run_steps(steps, runner=lambda cmd: calls.append(cmd), dry_run=True)
        self.assertEqual(records[0]['status'], 'planned')
        self.assertEqual(calls, [])

    def test_failure_continues_and_records(self) -> None:
        def runner(cmd):
            code = 0 if cmd[-1] == 'ok' else 1
            return subprocess.CompletedProcess(cmd, code, 'out', 'err')

        steps = [{'name': 'bad', 'cmd': ['x', 'bad'], 'required': True},
                 {'name': 'good', 'cmd': ['x', 'ok'], 'required': True}]
        records = run_steps(steps, runner=runner)
        self.assertEqual([r['status'] for r in records], ['failed', 'ok'])
        self.assertIn('err', records[0]['stderr_tail'])

    def test_exception_is_recorded(self) -> None:
        def runner(cmd):
            raise RuntimeError('boom')

        records = run_steps([{'name': 'x', 'cmd': ['x'], 'required': True}],
                            runner=runner)
        self.assertEqual(records[0]['status'], 'failed')
        self.assertIn('boom', records[0]['error'])


if __name__ == '__main__':
    unittest.main()
