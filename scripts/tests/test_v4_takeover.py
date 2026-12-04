"""V4.31 接管入口测试：dry-run、失败继续、预算守卫、状态、只读边界。

全部离线：V3 库是临时 SQLite，runner 是临时假脚本；不访问网络、不调用模型。
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

import migration.v3_bridge as bridge
import scripts.v4_takeover as takeover


FAKE_RUNNER = '''\
"""测试用假 e2e runner：形状对齐 scripts/v4_e2e_run.py，行为由标题关键字决定。"""
import argparse
import json
import sys
import time
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument('--title', required=True)
parser.add_argument('--urls', default='')
parser.add_argument('--event-type', default='event')
parser.add_argument('--event-id', required=True)
parser.add_argument('--out', required=True)
parser.add_argument('--delivery-dir', default='')
parser.add_argument('--planner', default='template')
parser.add_argument('--timeout', type=float, default=600.0)
args, _unknown = parser.parse_known_args()

out = Path(args.out)
out.mkdir(parents=True, exist_ok=True)
with (out / 'invocations.txt').open('a', encoding='utf-8') as handle:
    handle.write(args.event_id + '\\n')

if 'sleep' in args.title:
    time.sleep(10)
if 'boom' in args.title:
    print('fake runner crashed', file=sys.stderr)
    sys.exit(4)

cost = 0.02
if 'expensive' in args.title:
    cost = 0.4
failed = 'fail' in args.title
manifest = {
    'schema': 'v4.0-e2e-run-v0.1',
    'status': 'failed' if failed else 'ok',
    'input': {'event_id': args.event_id},
    'research': {'facts_total': 2, 'facts_verified': 1 if failed else 2},
    'delivery': {'status': 'draft' if failed else 'needs_review',
                 'checks_passed': not failed},
    'provider': {'calls': 2, 'estimated_cost_cny': cost},
}
target = out / args.event_id
target.mkdir(parents=True, exist_ok=True)
(target / 'e2e.json').write_text(
    json.dumps(manifest, ensure_ascii=False), encoding='utf-8')
print(json.dumps({'status': manifest['status'], 'event_id': args.event_id,
                  'delivery': manifest['delivery']['status'],
                  'facts': '1/2' if failed else '2/2',
                  'provider': manifest['provider'], 'elapsed_s': 0.1,
                  'manifest': str(target / 'e2e.json')}, ensure_ascii=False))
sys.exit(0 if not failed else 1)
'''


def make_v3_db(path: Path, topics: list[dict]) -> None:
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE topic (
            topic_id TEXT, title TEXT, first_seen_at TEXT, last_seen_at TEXT,
            event_id TEXT);
        CREATE TABLE evidence (
            evidence_id TEXT, platform TEXT, kind TEXT, title TEXT, url TEXT,
            published_at TEXT, first_seen_at TEXT);
        CREATE TABLE topic_member (topic_id TEXT, evidence_id TEXT, active INTEGER);
    """)
    for item in topics:
        topic_id = item['topic_id']
        conn.execute('INSERT INTO topic VALUES (?,?,?,?,?)',
                     (topic_id, item.get('title', ''), '2026-10-20T00:00:00+00:00',
                      item.get('last_seen', '2026-10-27T00:00:00+00:00'),
                      item.get('event_id')))
        conn.execute('INSERT INTO evidence VALUES (?,?,?,?,?,?,?)',
                     (f'evidence_{topic_id}', 'taptap', 'content',
                      item.get('title', ''), item.get('url', ''),
                      '2026-10-20T00:00:00+00:00', '2026-10-20T00:00:00+00:00'))
        conn.execute('INSERT INTO topic_member VALUES (?,?,?)',
                     (topic_id, f'evidence_{topic_id}', 1))
    conn.commit()
    conn.close()


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(chunk)
    return digest.hexdigest()


class TakeoverTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.db = self.tmp / 'agent.sqlite3'
        self.runner = self.tmp / 'fake_runner.py'
        self.runner.write_text(FAKE_RUNNER, encoding='utf-8')
        self.state = self.tmp / 'state' / 'takeover-state.json'
        self.out = self.tmp / 'out'
        self.deliveries = self.tmp / 'deliveries'

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _topics(self, *topics: dict) -> None:
        make_v3_db(self.db, list(topics))

    def _argv(self, *extra: str) -> list[str]:
        return ['--db', str(self.db), '--runner', str(self.runner),
                '--state', str(self.state), '--out', str(self.out),
                '--delivery-dir', str(self.deliveries), *extra]

    def _run(self, *extra: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = takeover.main(self._argv(*extra))
        return code, out.getvalue(), err.getvalue()

    def _invocations(self) -> list[str]:
        path = self.out / 'invocations.txt'
        if not path.is_file():
            return []
        return [line for line in path.read_text(encoding='utf-8').splitlines() if line]

    def _state_entries(self) -> dict:
        return bridge.load_entries(self.state)


class DryRunTests(TakeoverTestCase):
    def test_dry_run_reports_candidates_and_writes_nothing(self) -> None:
        self._topics(
            {'topic_id': 'topic_a', 'title': '第一条线索', 'url': 'https://example.com/a'},
            {'topic_id': 'topic_b', 'title': '第二条线索', 'url': 'https://example.com/b'},
        )
        code, stdout, stderr = self._run('--dry-run')
        self.assertEqual(code, takeover.EXIT_OK, stderr)
        self.assertIn('候选：2 条', stdout)
        self.assertIn('v3_topic_a', stdout)
        self.assertIn('dry-run', stdout)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.state.exists())
        self.assertFalse(self.deliveries.exists())
        self.assertEqual(self._invocations(), [])

    def test_dry_run_json_plan_is_machine_readable(self) -> None:
        self._topics({'topic_id': 'topic_a', 'title': '线索', 'url': 'https://example.com/a'})
        code, stdout, _stderr = self._run('--dry-run', '--json')
        self.assertEqual(code, takeover.EXIT_OK)
        payload = json.loads(stdout)
        self.assertTrue(payload['dry_run'])
        self.assertEqual(payload['scan']['candidate_count'], 1)
        self.assertEqual(payload['plan'][0]['action'], 'run')
        self.assertEqual(payload['plan'][0]['event_id'], 'v3_topic_a')
        self.assertFalse(self.out.exists())

    def test_dry_run_budget_projection_stops(self) -> None:
        self._topics(*[{'topic_id': f'topic_{index}', 'title': f'线索{index}',
                        'url': f'https://example.com/{index}'} for index in range(3)])
        code, stdout, _stderr = self._run(
            '--dry-run', '--budget-cny', '0.05', '--est-cost-cny', '0.05')
        self.assertEqual(code, takeover.EXIT_OK)
        self.assertIn('计划：运行 1 条', stdout)
        self.assertIn('预算守卫停止 2 条', stdout)
        self.assertFalse(self.out.exists())

    def test_dry_run_reports_bad_rows(self) -> None:
        self._topics(
            {'topic_id': 'topic_good', 'title': '好', 'url': 'https://example.com/good'},
            {'topic_id': 'topic_bad', 'title': '坏', 'url': 'ftp://example.com/x'},
        )
        code, stdout, _stderr = self._run('--dry-run')
        self.assertEqual(code, takeover.EXIT_OK)
        self.assertIn('候选：1 条', stdout)
        self.assertIn('坏数据 1 条', stdout)


class RunTests(TakeoverTestCase):
    def test_success_writes_state_manifest_and_delivery(self) -> None:
        self._topics({'topic_id': 'topic_ok', 'title': '正常线索',
                      'url': 'https://example.com/ok'})
        code, stdout, stderr = self._run('--limit', '5')
        self.assertEqual(code, takeover.EXIT_OK, stderr)
        self.assertIn('成功', stdout)
        entries = self._state_entries()
        self.assertEqual(entries['v3_topic_ok']['status'], 'ok')
        self.assertEqual(entries['v3_topic_ok']['url'], 'https://example.com/ok')
        self.assertEqual(entries['v3_topic_ok']['cost_cny'], 0.02)
        self.assertEqual(entries['v3_topic_ok']['attempts'], 1)
        self.assertEqual(self._invocations(), ['v3_topic_ok'])
        manifest = json.loads((self.out / 'takeover.json').read_text(encoding='utf-8'))
        self.assertFalse(manifest['dry_run'])
        self.assertEqual(manifest['summary']['ok'], 1)
        self.assertEqual(manifest['summary']['failed'], 0)
        self.assertTrue(manifest['db_unchanged'])
        self.assertAlmostEqual(manifest['budget']['spent_cny'], 0.02, places=6)

    def test_failure_continues_to_next_candidate(self) -> None:
        self._topics(
            {'topic_id': 'topic_fail', 'title': 'fail 线索',
             'url': 'https://example.com/fail',
             'last_seen': '2026-10-27T03:00:00+00:00'},
            {'topic_id': 'topic_ok', 'title': '正常线索',
             'url': 'https://example.com/ok',
             'last_seen': '2026-10-27T02:00:00+00:00'},
        )
        code, _stdout, _stderr = self._run()
        self.assertEqual(code, takeover.EXIT_FAILED)
        self.assertEqual(self._invocations(), ['v3_topic_fail', 'v3_topic_ok'])
        entries = self._state_entries()
        self.assertEqual(entries['v3_topic_fail']['status'], 'failed')
        self.assertEqual(entries['v3_topic_ok']['status'], 'ok')
        manifest = json.loads((self.out / 'takeover.json').read_text(encoding='utf-8'))
        self.assertEqual(manifest['summary']['failed'], 1)
        self.assertEqual(manifest['summary']['ok'], 1)

    def test_resume_skips_completed_events(self) -> None:
        self._topics({'topic_id': 'topic_ok', 'title': '正常线索',
                      'url': 'https://example.com/ok'})
        first, _stdout, _stderr = self._run()
        self.assertEqual(first, takeover.EXIT_OK)
        code, stdout, _stderr = self._run('--resume')
        self.assertEqual(code, takeover.EXIT_OK)
        self.assertIn('跳过', stdout)
        self.assertEqual(self._invocations(), ['v3_topic_ok'])
        self.assertEqual(self._state_entries()['v3_topic_ok']['attempts'], 1)

    def test_without_resume_reruns_and_keeps_attempts(self) -> None:
        self._topics({'topic_id': 'topic_ok', 'title': '正常线索',
                      'url': 'https://example.com/ok'})
        self._run()
        _code, stdout, _stderr = self._run()
        self.assertIn('未加 --resume', stdout)
        self.assertEqual(self._invocations(), ['v3_topic_ok', 'v3_topic_ok'])
        self.assertEqual(self._state_entries()['v3_topic_ok']['attempts'], 2)

    def test_budget_guard_blocks_before_first_run(self) -> None:
        self._topics({'topic_id': 'topic_ok', 'title': '正常线索',
                      'url': 'https://example.com/ok'})
        code, stdout, _stderr = self._run('--budget-cny', '0.01', '--est-cost-cny', '0.05')
        self.assertEqual(code, takeover.EXIT_BUDGET)
        self.assertIn('预算守卫停止', stdout)
        self.assertEqual(self._invocations(), [])
        self.assertFalse(self.state.exists())

    def test_budget_stop_after_expensive_candidate(self) -> None:
        self._topics(
            {'topic_id': 'topic_expensive', 'title': 'expensive 线索',
             'url': 'https://example.com/expensive',
             'last_seen': '2026-10-27T04:00:00+00:00'},
            {'topic_id': 'topic_cheap', 'title': '正常线索',
             'url': 'https://example.com/cheap',
             'last_seen': '2026-10-27T02:00:00+00:00'},
        )
        code, _stdout, _stderr = self._run('--budget-cny', '0.3')
        self.assertEqual(code, takeover.EXIT_BUDGET)
        self.assertEqual(self._invocations(), ['v3_topic_expensive'])
        manifest = json.loads((self.out / 'takeover.json').read_text(encoding='utf-8'))
        self.assertTrue(manifest['budget']['stopped'])
        self.assertEqual(manifest['budget']['stopped_event_ids'], ['v3_topic_cheap'])

    def test_v3_database_bytes_are_untouched(self) -> None:
        self._topics({'topic_id': 'topic_ok', 'title': '正常线索',
                      'url': 'https://example.com/ok'})
        before = sha256(self.db)
        self._run()
        self.assertEqual(sha256(self.db), before)
        manifest = json.loads((self.out / 'takeover.json').read_text(encoding='utf-8'))
        self.assertTrue(manifest['database']['unchanged'])

    def test_title_starting_with_dash_is_passed_safely(self) -> None:
        self._topics({'topic_id': 'topic_dash', 'title': '-奇怪的标题',
                      'url': 'https://example.com/dash'})
        code, _stdout, stderr = self._run()
        self.assertEqual(code, takeover.EXIT_OK, stderr)
        self.assertEqual(self._invocations(), ['v3_topic_dash'])

    def test_corrupt_state_blocks_run(self) -> None:
        self._topics({'topic_id': 'topic_ok', 'title': '正常线索',
                      'url': 'https://example.com/ok'})
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text('{broken', encoding='utf-8')
        code, _stdout, stderr = self._run()
        self.assertEqual(code, takeover.EXIT_CONFIG)
        self.assertIn('状态文件不可用', stderr)
        self.assertEqual(self._invocations(), [])

    def test_zero_candidates_is_ok(self) -> None:
        self._topics()
        code, stdout, _stderr = self._run()
        self.assertEqual(code, takeover.EXIT_OK)
        self.assertIn('没有可用候选', stdout)
        self.assertFalse(self.out.exists())


class PathGuardTests(TakeoverTestCase):
    def _expect_rejected(self, option: str, value: str) -> None:
        self._topics({'topic_id': 'topic_ok', 'title': '正常线索',
                      'url': 'https://example.com/ok'})
        argv = self._argv('--dry-run')
        index = argv.index(option)
        argv[index + 1] = value
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = takeover.main(argv)
        self.assertEqual(code, takeover.EXIT_CONFIG)
        self.assertIn('拒绝写入 V3 生产目录', err.getvalue())
        self.assertFalse(self.out.exists())

    def test_refuses_state_inside_data_v3(self) -> None:
        self._expect_rejected('--state', str(takeover.PROTECTED_ROOT / 'takeover-state.json'))

    def test_refuses_out_inside_data_v3(self) -> None:
        self._expect_rejected('--out', str(takeover.PROTECTED_ROOT / 'takeover'))

    def test_refuses_delivery_dir_inside_data_v3(self) -> None:
        self._expect_rejected('--delivery-dir', str(takeover.PROTECTED_ROOT / 'deliveries'))

    def test_guard_rejects_nested_and_resolved_paths(self) -> None:
        with self.assertRaises(takeover.UnsafePathError):
            takeover.assert_safe_write_path(
                takeover.PROTECTED_ROOT / 'nested' / 'deeper' / 'x.json')
        with self.assertRaises(takeover.UnsafePathError):
            takeover.assert_safe_write_path(takeover.PROTECTED_ROOT)
        allowed = takeover.assert_safe_write_path(self.tmp / 'ok' / 'state.json')
        self.assertEqual(allowed, (self.tmp / 'ok' / 'state.json').resolve())


class ArgumentValidationTests(TakeoverTestCase):
    def setUp(self) -> None:
        super().setUp()
        self._topics({'topic_id': 'topic_ok', 'title': '正常线索',
                      'url': 'https://example.com/ok'})

    def test_negative_limit_rejected(self) -> None:
        code, _stdout, stderr = self._run('--dry-run', '--limit', '-1')
        self.assertEqual(code, takeover.EXIT_CONFIG)
        self.assertIn('--limit', stderr)
        self.assertFalse(self.out.exists())

    def test_negative_budget_rejected(self) -> None:
        code, _stdout, stderr = self._run('--dry-run', '--budget-cny', '-1')
        self.assertEqual(code, takeover.EXIT_CONFIG)
        self.assertIn('--budget-cny', stderr)

    def test_zero_timeout_rejected(self) -> None:
        code, _stdout, stderr = self._run('--timeout', '0')
        self.assertEqual(code, takeover.EXIT_CONFIG)
        self.assertIn('--timeout', stderr)

    def test_invalid_since_rejected(self) -> None:
        code, _stdout, stderr = self._run('--dry-run', '--since', '昨天')
        self.assertEqual(code, takeover.EXIT_CONFIG)
        self.assertIn('候选扫描失败', stderr)


class RunnerTests(TakeoverTestCase):
    def test_default_runner_is_the_e2e_script(self) -> None:
        self.assertTrue(takeover.DEFAULT_RUNNER.is_file())
        self.assertEqual(takeover.DEFAULT_RUNNER.name, 'v4_e2e_run.py')

    def test_missing_runner_returns_config_error(self) -> None:
        self._topics({'topic_id': 'topic_ok', 'title': '正常线索',
                      'url': 'https://example.com/ok'})
        code, _stdout, stderr = self._run('--runner', str(self.tmp / 'nope.py'))
        self.assertEqual(code, takeover.EXIT_CONFIG)
        self.assertIn('runner 不存在', stderr)

    def test_timeout_is_reported_for_slow_runner(self) -> None:
        self._topics(
            {'topic_id': 'topic_sleep', 'title': 'sleep 线索',
             'url': 'https://example.com/sleep',
             'last_seen': '2026-10-27T03:00:00+00:00'},
            {'topic_id': 'topic_ok', 'title': '正常线索',
             'url': 'https://example.com/ok'},
        )
        candidates = bridge.list_candidates(self.db, limit=5)
        sleep_candidate = next(item for item in candidates
                               if item.event_id == 'v3_topic_sleep')
        outcome = takeover.run_candidate(
            sleep_candidate, runner=self.runner, out_dir=self.out,
            delivery_dir=self.deliveries, timeout=5.0, subprocess_timeout=0.5)
        self.assertEqual(outcome['status'], 'timeout')
        self.assertIn('超时', outcome['error'])

    def test_run_candidate_without_runner_file(self) -> None:
        candidate = bridge.Candidate(event_id='v3_x', title='t', url='https://example.com/x')
        outcome = takeover.run_candidate(candidate, runner=self.tmp / 'missing.py',
                                         out_dir=self.out, delivery_dir=self.deliveries)
        self.assertEqual(outcome['status'], 'failed')
        self.assertIn('runner 不存在', outcome['error'])


class BudgetTrackerTests(unittest.TestCase):
    def test_unknown_cost_falls_back_to_estimate(self) -> None:
        budget = takeover.BudgetTracker(0.5, 0.05)
        self.assertEqual(budget.charge(None), 0.05)
        self.assertEqual(budget.charge(0.2), 0.2)
        self.assertAlmostEqual(budget.spent, 0.25, places=6)
        self.assertAlmostEqual(budget.remaining(), 0.25, places=6)

    def test_can_run_respects_reservation(self) -> None:
        budget = takeover.BudgetTracker(0.1, 0.05)
        self.assertTrue(budget.can_run())
        budget.charge(0.06)
        self.assertFalse(budget.can_run())

    def test_negative_inputs_rejected(self) -> None:
        with self.assertRaises(ValueError):
            takeover.BudgetTracker(-1, 0.05)
        with self.assertRaises(ValueError):
            takeover.BudgetTracker(0.5, -0.01)


if __name__ == '__main__':
    unittest.main()
