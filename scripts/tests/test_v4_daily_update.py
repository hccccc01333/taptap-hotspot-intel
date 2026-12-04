"""V4.29 每日更新链路测试（离线：假运行器 + 临时目录，不联网、不写真仓库）。"""
from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import scripts.v4_daily_update as daily


def _clue(title='线索甲', url='https://ak.hypergryph.com/news/0799',
          event_type='patch', **extra):
    item = {'title': title, 'urls': [url], 'event_type': event_type, **extra}
    return item


def _config(tmp, clues=None, **overrides):
    payload = {'schema': daily.CONFIG_SCHEMA, 'planner': 'template',
               'timeout_seconds': 60, 'budget_cny': 0.5}
    payload['clues'] = clues if clues is not None else [
        _clue('线索甲', 'https://ak.hypergryph.com/news/0799', 'patch', event_id='evt_a'),
        _clue('线索乙', 'https://ak.hypergryph.com/news/0800', 'event', event_id='evt_b'),
    ]
    payload.update(overrides)
    path = Path(tmp) / 'v4_daily.json'
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
    return path


def _plan(tmp, config_path, **kwargs):
    return daily.prepare(config_path, date='20261204',
                         run_dir=Path(tmp) / 'run',
                         out_dir=Path(tmp) / 'e2e',
                         delivery_dir=Path(tmp) / 'deliveries',
                         **kwargs)


def _e2e_ok(cost=None, calls=3, elapsed=1.5):
    payload = {'status': 'ok', 'delivery': 'needs_review', 'facts': '3/3',
               'provider': {'calls': calls, 'estimated_cost_cny': cost}}
    return daily.CommandResult(returncode=0, stdout=json.dumps(payload),
                               elapsed_seconds=elapsed)


def _failed(returncode=1, stderr='boom'):
    return daily.CommandResult(returncode=returncode, stdout='', stderr=stderr,
                               elapsed_seconds=2.0)


def _export_ok():
    return daily.CommandResult(returncode=0, stdout='{"ok": true}', elapsed_seconds=0.4)


class FakeRunner:
    """按顺序返回预设结果，并记录每次调用；结果用完默认成功。"""

    def __init__(self, results=None):
        self.results = list(results or [])
        self.calls: list[tuple[list[str], float]] = []

    def __call__(self, command, timeout, **kwargs):
        self.calls.append(([str(part) for part in command], timeout))
        if self.results:
            item = self.results.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return daily.CommandResult(returncode=0, elapsed_seconds=0.1)


def _execute(plan, runner):
    return daily.execute(plan, runner=runner, stream=io.StringIO())


class ConfigTests(unittest.TestCase):
    def test_valid_config_builds_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = _plan(tmp, _config(tmp))
        self.assertEqual(len(plan.clues), 2)
        self.assertEqual(plan.skipped_by_limit, 0)
        first = plan.clues[0]
        self.assertEqual(first.clue.event_id, 'evt_a')
        self.assertIn('v4_e2e_run.py', first.command[3])
        self.assertIn('--urls', first.command)
        self.assertEqual(first.command[first.command.index('--urls') + 1],
                         'https://ak.hypergryph.com/news/0799')
        # 子进程超时 = 研究超时 + 余量
        self.assertEqual(first.timeout_seconds, 120.0)
        self.assertEqual([step.name for step in plan.exports],
                         ['public_deliveries', 'showcase'])
        self.assertTrue(plan.config.digest.startswith('sha256:'))

    def test_default_run_dir_uses_date(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = daily.prepare(_config(tmp), date='20261204',
                                 out_dir=Path(tmp) / 'e2e',
                                 delivery_dir=Path(tmp) / 'deliveries')
        self.assertEqual(plan.options.run_dir.name, 'v4.29-daily-20261204')
        self.assertEqual(plan.options.run_dir.parent, daily.DEFAULT_OUT_ROOT)

    def test_missing_config_rejected(self) -> None:
        with self.assertRaises(daily.ConfigError):
            daily.load_config(Path(tempfile.gettempdir()) / 'no-such-v4-daily.json')

    def test_bad_json_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'bad.json'
            path.write_text('{not json', encoding='utf-8')
            with self.assertRaises(daily.ConfigError):
                daily.load_config(path)

    def test_unknown_field_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(daily.ConfigError):
            daily.load_config(_config(tmp, cluez=[]))

    def test_empty_clues_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(daily.ConfigError):
            daily.load_config(_config(tmp, clues=[]))

    def test_missing_title_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clues = [{'urls': ['https://ak.hypergryph.com/news/0799']}]
            with self.assertRaises(daily.ConfigError):
                daily.load_config(_config(tmp, clues=clues))

    def test_single_url_alias_supported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clues = [{'title': '单 URL', 'url': 'https://ak.hypergryph.com/news/0799',
                      'event_type': 'event', 'event_id': 'evt_url'}]
            plan = _plan(tmp, _config(tmp, clues=clues))
        self.assertEqual(plan.clues[0].clue.urls,
                         ('https://ak.hypergryph.com/news/0799',))

    def test_http_url_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clues = [_clue(url='http://ak.hypergryph.com/news/0799')]
            with self.assertRaises(daily.ConfigError):
                daily.load_config(_config(tmp, clues=clues))

    def test_duplicate_event_id_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clues = [_clue('甲', event_id='same'), _clue('乙', event_id='same')]
            with self.assertRaises(daily.ConfigError):
                daily.load_config(_config(tmp, clues=clues))

    def test_derived_event_id_is_stable_and_safe(self) -> None:
        first = daily.derive_event_id('线索', ('https://ak.hypergryph.com/news/1',))
        second = daily.derive_event_id('线索', ('https://ak.hypergryph.com/news/1',))
        other = daily.derive_event_id('线索', ('https://ak.hypergryph.com/news/2',))
        self.assertEqual(first, second)
        self.assertNotEqual(first, other)
        self.assertTrue(daily.is_safe_event_id(first))


class RunTests(unittest.TestCase):
    def test_dry_run_executes_nothing_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = _config(tmp)
            out_root = Path(tmp) / 'evals'
            out_dir = Path(tmp) / 'e2e'
            buffer = io.StringIO()
            with mock.patch.object(daily, 'run_command',
                                   side_effect=AssertionError('dry-run 不应执行子进程')), \
                    contextlib.redirect_stdout(buffer):
                code = daily.main(['--dry-run', '--config', str(config),
                                   '--date', '20261204',
                                   '--out-root', str(out_root),
                                   '--out', str(out_dir),
                                   '--delivery-dir', str(Path(tmp) / 'deliveries')])
            text = buffer.getvalue()
            self.assertEqual(code, 0)
            self.assertIn('[dry-run]', text)
            self.assertIn('v4_e2e_run.py', text)
            self.assertIn('export_v4_deliveries_public.py', text)
            self.assertIn('export_v4_showcase.py', text)
            self.assertFalse(out_root.exists())
            self.assertFalse(out_dir.exists())

    def test_failure_continues_and_writes_run_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = _plan(tmp, _config(tmp))
            runner = FakeRunner([_failed(stderr='研究失败'), _e2e_ok(cost=0.02),
                                 _export_ok(), _export_ok()])
            report = _execute(plan, runner)
            saved = json.loads((Path(tmp) / 'run' / 'run.json').read_text(encoding='utf-8'))

        self.assertEqual(report['status'], 'degraded')
        self.assertEqual(report['totals']['ok'], 1)
        self.assertEqual(report['totals']['failed'], 1)
        self.assertEqual(report['clues'][0]['status'], 'failed')
        self.assertIn('研究失败', report['clues'][0]['error'])
        self.assertEqual(report['clues'][1]['status'], 'ok')
        self.assertEqual(saved['schema'], daily.RUN_SCHEMA)
        self.assertEqual(saved['totals']['executed'], 2)
        self.assertEqual(len(runner.calls), 4)

    def test_export_order_after_all_clues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = _plan(tmp, _config(tmp))
            runner = FakeRunner([_e2e_ok(), _e2e_ok(), _export_ok(), _export_ok()])
            _execute(plan, runner)
        scripts = [Path(call[0][3]).name for call in runner.calls]
        self.assertEqual(scripts, ['v4_e2e_run.py', 'v4_e2e_run.py',
                                   'export_v4_deliveries_public.py',
                                   'export_v4_showcase.py'])

    def test_limit_caps_executed_clues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clues = [_clue(f'线索{i}', f'https://ak.hypergryph.com/news/80{i}',
                           event_id=f'evt_{i}') for i in range(3)]
            plan = _plan(tmp, _config(tmp, clues=clues), limit=2)
            runner = FakeRunner()
            report = _execute(plan, runner)
        self.assertEqual(len(plan.clues), 2)
        self.assertEqual(plan.skipped_by_limit, 1)
        self.assertEqual(len(runner.calls), 4)  # 2 条线索 + 2 次导出
        self.assertEqual(report['totals']['skipped_by_limit'], 1)

    def test_timeout_recorded_and_other_clue_still_runs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = _plan(tmp, _config(tmp))
            timeout = daily.CommandResult(returncode=-1, timed_out=True, elapsed_seconds=120.0)
            runner = FakeRunner([timeout, _e2e_ok(), _export_ok(), _export_ok()])
            report = _execute(plan, runner)
        self.assertEqual(report['clues'][0]['status'], 'failed')
        self.assertTrue(report['clues'][0]['timed_out'])
        self.assertIn('超时', report['clues'][0]['error'])
        self.assertEqual(report['clues'][1]['status'], 'ok')
        self.assertEqual(report['status'], 'degraded')

    def test_exports_run_when_all_clues_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = _plan(tmp, _config(tmp))
            runner = FakeRunner([_failed(), _failed(), _export_ok(), _export_ok()])
            report = _execute(plan, runner)
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(len(runner.calls), 4)
        self.assertEqual(report['totals']['exports_ok'], 2)

    def test_export_failure_degrades_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = _plan(tmp, _config(tmp, clues=[_clue(event_id='evt_a')]))
            runner = FakeRunner([_e2e_ok(), _failed(stderr='导出炸了'), _export_ok()])
            report = _execute(plan, runner)
        self.assertEqual(report['clues'][0]['status'], 'ok')
        self.assertEqual(report['exports'][0]['status'], 'failed')
        self.assertIn('导出炸了', report['exports'][0]['error'])
        self.assertEqual(report['exports'][1]['status'], 'ok')
        self.assertEqual(report['status'], 'degraded')

    def test_cost_is_summed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = _plan(tmp, _config(tmp))
            runner = FakeRunner([_e2e_ok(cost=0.02), _e2e_ok(cost=0.03),
                                 _export_ok(), _export_ok()])
            report = _execute(plan, runner)
        self.assertAlmostEqual(report['totals']['estimated_cost_cny'], 0.05)

    def test_budget_stops_remaining_clues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = _config(tmp, budget_cny=0.01)
            plan = _plan(tmp, config)
            runner = FakeRunner([_e2e_ok(cost=0.02), _e2e_ok(),
                                 _export_ok(), _export_ok()])
            report = _execute(plan, runner)
        self.assertEqual(report['totals']['executed'], 1)
        self.assertEqual(report['skipped'][0]['reason'], 'budget_cny')
        self.assertEqual(report['status'], 'degraded')
        self.assertEqual(len(runner.calls), 3)  # 1 条线索 + 2 次导出

    def test_runner_exception_is_recorded_not_raised(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            plan = _plan(tmp, _config(tmp))
            runner = FakeRunner([RuntimeError('子进程炸了'), _e2e_ok(),
                                 _export_ok(), _export_ok()])
            report = _execute(plan, runner)
        self.assertEqual(report['clues'][0]['status'], 'failed')
        self.assertIn('RuntimeError', report['clues'][0]['error'])


class CliTests(unittest.TestCase):
    def test_bad_config_exit_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = _config(tmp, clues=[{'urls': []}])
            with contextlib.redirect_stderr(io.StringIO()):
                code = daily.main(['--dry-run', '--config', str(config)])
        self.assertEqual(code, 2)

    def test_bad_limit_exit_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = _config(tmp)
            with contextlib.redirect_stderr(io.StringIO()):
                code = daily.main(['--dry-run', '--config', str(config), '--limit', '0'])
        self.assertEqual(code, 2)

    def test_success_run_exit_code_0(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = _config(tmp)
            fake = FakeRunner()
            buffer = io.StringIO()
            with mock.patch.object(daily, 'run_command', fake), \
                    contextlib.redirect_stdout(buffer):
                code = daily.main(['--config', str(config), '--date', '20261204',
                                   '--out-root', str(Path(tmp) / 'evals'),
                                   '--out', str(Path(tmp) / 'e2e'),
                                   '--delivery-dir', str(Path(tmp) / 'deliveries')])
            run_file = Path(tmp) / 'evals' / 'v4.29-daily-20261204' / 'run.json'
            self.assertTrue(run_file.is_file(), buffer.getvalue())
            saved = json.loads(run_file.read_text(encoding='utf-8'))
        self.assertEqual(code, 0)
        self.assertEqual(saved['status'], 'ok')
        self.assertEqual(saved['totals']['ok'], 2)
        self.assertIn('状态：ok', buffer.getvalue())


if __name__ == '__main__':
    unittest.main()
