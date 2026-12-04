"""V4.27 运行调度测试（离线、假运行器、注入时钟）。

覆盖：计划校验、成功、幂等、失败重试/不重试、指数退避、崩溃恢复、
依赖阻塞、并发上限、指标与健康报告、坏状态、停止/恢复开关。
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path

import scripts.v4_runtime as rt

BASE = datetime(2026, 12, 4, 16, 0, tzinfo=rt.TZ)


class FakeClock:
    """可推进的注入时钟。"""

    def __init__(self, start: datetime = BASE):
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> datetime:
        self.now = self.now + timedelta(seconds=seconds)
        return self.now


class ScriptedRunner:
    """按任务与尝试次数返回脚本化结果，并记录并发峰值。"""

    kind = 'scripted'

    def __init__(self, script: dict[str, list] | None = None, *, sleep: float = 0.0):
        self.script = script or {}
        self.sleep = sleep
        self.calls: list[tuple[str, int]] = []
        self.peak = 0
        self._active = 0
        self._lock = threading.Lock()

    def __call__(self, job, context):
        with self._lock:
            self.calls.append((job.id, context.attempt))
            self._active += 1
            self.peak = max(self.peak, self._active)
        try:
            if self.sleep:
                time.sleep(self.sleep)
            outcomes = self.script.get(job.id, [rt.JobResult.success()])
            index = min(max(context.attempt, 1), len(outcomes)) - 1
            outcome = outcomes[index]
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        finally:
            with self._lock:
                self._active -= 1


def job(job_id: str, **overrides) -> dict:
    payload = {'id': job_id, 'title': f'任务 {job_id}'}
    payload.update(overrides)
    return payload


class RuntimeCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.state_path = self.tmp / 'state.json'
        self.metrics_path = self.tmp / 'metrics.json'
        self.health_path = self.tmp / 'health.md'

    def write_plan(self, jobs: list[dict], defaults: dict | None = None,
                   name: str = 'test-plan') -> Path:
        payload = {'schema': rt.SCHEMA_PLAN, 'name': name,
                   'defaults': defaults or {}, 'jobs': jobs}
        path = self.tmp / 'jobs.json'
        path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        return path

    def load_plan(self, jobs: list[dict], defaults: dict | None = None) -> rt.Plan:
        return rt.load_plan(self.write_plan(jobs, defaults))

    def run_once(self, plan: rt.Plan, runner, *, now: datetime = BASE, **kwargs):
        return rt.run_tick(plan, self.state_path, runner, now=now,
                           metrics_path=self.metrics_path,
                           health_path=self.health_path, **kwargs)

    def state(self) -> dict:
        loaded = rt.load_state(self.state_path)
        assert loaded is not None
        return loaded


# --------------------------------------------------------------------------- 计划校验
class PlanValidationTests(RuntimeCase):
    def test_plan_defaults_order_and_paths(self) -> None:
        plan = self.load_plan(
            [job('c', depends_on=['b']), job('b', depends_on=['a']), job('a')],
            defaults={'max_attempts': 4, 'timeout_seconds': 120,
                      'max_concurrency': 2, 'backoff_seconds': 5,
                      'backoff_factor': 3, 'backoff_max_seconds': 40,
                      'out_root': 'out', 'delivery_dir': 'deliveries'})
        self.assertEqual(plan.order, ('a', 'b', 'c'))
        self.assertEqual(plan.policy.max_attempts, 4)
        self.assertEqual(plan.policy.max_concurrency, 2)
        self.assertEqual(plan.jobs[0].max_attempts, 4)
        self.assertEqual(plan.out_root, (self.tmp / 'out').resolve())
        self.assertEqual(plan.delivery_dir, (self.tmp / 'deliveries').resolve())
        self.assertTrue(plan.digest.startswith('sha256:'))

    def test_plan_rejects_unknown_schema(self) -> None:
        payload = {'schema': 'v3', 'jobs': [job('a')]}
        with self.assertRaises(rt.PlanError):
            rt.validate_plan(payload)

    def test_plan_rejects_empty_jobs(self) -> None:
        with self.assertRaises(rt.PlanError):
            rt.validate_plan({'schema': rt.SCHEMA_PLAN, 'jobs': []})

    def test_plan_rejects_duplicate_ids(self) -> None:
        with self.assertRaises(rt.PlanError):
            rt.validate_plan({'schema': rt.SCHEMA_PLAN,
                              'jobs': [job('a'), job('a')]})

    def test_plan_rejects_missing_title_and_bad_planner(self) -> None:
        with self.assertRaises(rt.PlanError):
            rt.validate_plan({'schema': rt.SCHEMA_PLAN, 'jobs': [{'id': 'a'}]})
        with self.assertRaises(rt.PlanError):
            rt.validate_plan({'schema': rt.SCHEMA_PLAN,
                              'jobs': [job('a', planner='magic')]})

    def test_plan_rejects_unknown_fields(self) -> None:
        with self.assertRaises(rt.PlanError):
            rt.validate_plan({'schema': rt.SCHEMA_PLAN,
                              'jobs': [job('a', max_attemps=3)]})
        with self.assertRaises(rt.PlanError):
            rt.validate_plan({'schema': rt.SCHEMA_PLAN,
                              'defaults': {'max_attempt': 3},
                              'jobs': [job('a')]})

    def test_plan_rejects_dangling_dependency(self) -> None:
        with self.assertRaises(rt.PlanError):
            rt.validate_plan({'schema': rt.SCHEMA_PLAN,
                              'jobs': [job('a', depends_on=['ghost'])]})

    def test_plan_rejects_dependency_cycle(self) -> None:
        with self.assertRaises(rt.PlanError):
            rt.validate_plan({'schema': rt.SCHEMA_PLAN,
                              'jobs': [job('a', depends_on=['b']),
                                       job('b', depends_on=['a'])]})

    def test_plan_rejects_bad_numbers(self) -> None:
        cases = [
            {'max_attempts': 0},
            {'max_attempts': True},
            {'timeout_seconds': -1},
            {'max_concurrency': 99},
            {'backoff_factor': 0.5},
            {'backoff_max_seconds': 5, 'backoff_seconds': 10},
        ]
        for defaults in cases:
            with self.subTest(defaults=defaults), self.assertRaises(rt.PlanError):
                rt.validate_plan({'schema': rt.SCHEMA_PLAN,
                                  'defaults': defaults,
                                  'jobs': [job('a')]})

    def test_plan_rejects_unknown_retryable_kind(self) -> None:
        with self.assertRaises(rt.PlanError):
            rt.validate_plan({'schema': rt.SCHEMA_PLAN,
                              'defaults': {'retryable_kinds': ['weird']},
                              'jobs': [job('a')]})

    def test_backoff_delay_caps_and_grows(self) -> None:
        policy = rt.RetryPolicy(backoff_seconds=10, backoff_factor=2,
                                backoff_max_seconds=25)
        self.assertEqual(rt.backoff_delay(1, policy), 10)
        self.assertEqual(rt.backoff_delay(2, policy), 20)
        self.assertEqual(rt.backoff_delay(3, policy), 25)
        self.assertEqual(rt.backoff_delay(9, policy), 25)


# --------------------------------------------------------------------------- 成功 / 幂等
class SuccessTests(RuntimeCase):
    def test_success_writes_state_metrics_and_health(self) -> None:
        plan = self.load_plan([job('a'), job('b', depends_on=['a'])])
        success = rt.JobResult.success(provider_calls=2, estimated_cost_cny=0.02,
                                       elapsed_seconds=0.5)
        runner = ScriptedRunner({'a': [success], 'b': [success]})
        report = self.run_once(plan, runner)
        self.assertEqual(report['status'], 'ok')
        self.assertEqual(report['exit_code'], rt.EXIT_OK)
        self.assertEqual(report['executed'], ['a', 'b'])
        metrics = json.loads(self.metrics_path.read_text(encoding='utf-8'))
        self.assertEqual(metrics['schema'], rt.SCHEMA_METRICS)
        self.assertEqual(metrics['totals']['succeeded'], 2)
        self.assertEqual(metrics['totals']['failed'], 0)
        self.assertEqual(metrics['providers']['cumulative_calls'], 4)
        self.assertAlmostEqual(
            metrics['providers']['cumulative_estimated_cost_cny'], 0.04)
        health = self.health_path.read_text(encoding='utf-8')
        self.assertIn('# V4 运行调度健康报告', health)
        self.assertIn('正常', health)
        self.assertIn('| a | succeeded |', health)
        self.assertEqual(self.state()['run']['status'], 'completed')

    def test_second_run_does_not_repeat_succeeded(self) -> None:
        plan = self.load_plan([job('a')])
        runner = ScriptedRunner()
        self.run_once(plan, runner)
        report = self.run_once(plan, runner, now=BASE + timedelta(hours=1))
        self.assertEqual(runner.calls, [('a', 1)])
        self.assertEqual(report['executed'], [])
        self.assertEqual(report['exit_code'], rt.EXIT_OK)
        self.assertEqual(self.state()['jobs']['a']['attempts'], 1)

    def test_runner_dict_result_and_skipped(self) -> None:
        plan = self.load_plan([job('a'), job('b')])
        runner = ScriptedRunner({
            'a': [{'status': 'ok', 'provider_calls': 3,
                   'estimated_cost_cny': 0.5, 'elapsed_seconds': 2.0}],
            'b': [{'ok': True, 'skipped': True}],
        })
        report = self.run_once(plan, runner)
        self.assertEqual(report['status'], 'ok')
        state = self.state()
        self.assertEqual(state['jobs']['a']['provider_calls'], 3)
        self.assertEqual(state['jobs']['b']['status'], 'skipped')
        metrics = json.loads(self.metrics_path.read_text(encoding='utf-8'))
        self.assertEqual(metrics['providers']['cumulative_estimated_cost_cny'], 0.5)
        self.assertEqual(metrics['totals']['skipped'], 1)


    def test_runner_skipped_result_is_not_requeued(self) -> None:
        plan = self.load_plan([job('a')])
        runner = ScriptedRunner({'a': [{'ok': True, 'skipped': True}]})
        self.run_once(plan, runner)
        report = self.run_once(plan, runner, now=BASE + timedelta(hours=1))
        self.assertEqual(runner.calls, [('a', 1)])
        self.assertEqual(report['executed'], [])
        self.assertEqual(self.state()['jobs']['a']['status'], 'skipped')


# --------------------------------------------------------------------------- 失败与重试
class RetryTests(RuntimeCase):
    def test_timeout_retry_backoff_then_success(self) -> None:
        plan = self.load_plan([job('a')], defaults={
            'max_attempts': 3, 'backoff_seconds': 10, 'backoff_factor': 2,
            'backoff_max_seconds': 60})
        clock = FakeClock()
        runner = ScriptedRunner({'a': [rt.JobResult.failure('timeout', '超时'),
                                       rt.JobResult.success()]})
        first = self.run_once(plan, runner, now=clock.now)
        self.assertEqual(first['status'], 'degraded')
        self.assertEqual(first['exit_code'], rt.EXIT_PENDING)
        self.assertEqual(first['backoffs'][0]['delay_seconds'], 10)
        entry = self.state()['jobs']['a']
        self.assertEqual(entry['status'], 'pending')
        self.assertEqual(entry['attempts'], 1)
        self.assertEqual(entry['next_run_at'], rt.iso(BASE + timedelta(seconds=10)))

        clock.advance(10)
        second = self.run_once(plan, runner, now=clock.now, mode='resume')
        self.assertEqual(second['status'], 'ok')
        self.assertEqual(second['executed'], ['a'])
        state = self.state()['jobs']['a']
        self.assertEqual(state['status'], 'succeeded')
        self.assertEqual(state['attempts'], 2)

    def test_retry_not_due_is_postponed(self) -> None:
        plan = self.load_plan([job('a')], defaults={'backoff_seconds': 60})
        runner = ScriptedRunner({'a': [rt.JobResult.failure('network', '断网')]})
        self.run_once(plan, runner)
        report = self.run_once(plan, runner, now=BASE + timedelta(seconds=5))
        self.assertEqual(report['executed'], [])
        self.assertEqual(report['exit_code'], rt.EXIT_PENDING)
        self.assertEqual(self.state()['jobs']['a']['attempts'], 1)

    def test_exponential_backoff_until_exhausted(self) -> None:
        plan = self.load_plan([job('a')], defaults={
            'max_attempts': 4, 'backoff_seconds': 10, 'backoff_factor': 2,
            'backoff_max_seconds': 25})
        clock = FakeClock()
        runner = ScriptedRunner({'a': [rt.JobResult.failure('timeout', '超时')] * 4})
        delays = []
        for _ in range(4):
            report = self.run_once(plan, runner, now=clock.now)
            if report['backoffs']:
                delays.append(report['backoffs'][0]['delay_seconds'])
                clock.now = rt.as_tz(report['backoffs'][0]['next_run_at'])
            else:
                break
        self.assertEqual(delays, [10.0, 20.0, 25.0])
        entry = self.state()['jobs']['a']
        self.assertEqual(entry['status'], 'failed')
        self.assertEqual(entry['attempts'], 4)
        self.assertEqual(report['exit_code'], rt.EXIT_FAILED)
        self.assertTrue(any('最大尝试次数' in item for item in report['warnings']))

    def test_non_retryable_config_fails_immediately(self) -> None:
        plan = self.load_plan([job('a')], defaults={'max_attempts': 5})
        runner = ScriptedRunner({'a': [rt.JobResult.failure('config', '缺少配置')]})
        report = self.run_once(plan, runner)
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(report['exit_code'], rt.EXIT_FAILED)
        entry = self.state()['jobs']['a']
        self.assertEqual(entry['status'], 'failed')
        self.assertEqual(entry['attempts'], 1)
        self.assertIsNone(entry['next_run_at'])
        self.assertEqual(entry['last_error_kind'], 'config')
        self.assertTrue(any('不重试' in item for item in report['warnings']))

    def test_runner_exception_classification(self) -> None:
        plan = self.load_plan([job('timeout'), job('weird')])
        runner = ScriptedRunner({'timeout': [TimeoutError('slow')],
                                 'weird': [ValueError('boom')]})
        report = self.run_once(plan, runner)
        state = self.state()
        self.assertEqual(state['jobs']['timeout']['status'], 'pending')
        self.assertEqual(state['jobs']['timeout']['last_error_kind'], 'timeout')
        self.assertEqual(state['jobs']['weird']['status'], 'failed')
        self.assertEqual(state['jobs']['weird']['last_error_kind'], 'unknown')
        # 一个可重试（待重试）+ 一个不可重试（已失败）：整体按最终失败处理。
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(report['exit_code'], rt.EXIT_FAILED)

    def test_max_attempts_exhausted_marks_failed(self) -> None:
        plan = self.load_plan([job('a')], defaults={
            'max_attempts': 2, 'backoff_seconds': 10})
        clock = FakeClock()
        runner = ScriptedRunner({'a': [rt.JobResult.failure('network', '断网')] * 2})
        first = self.run_once(plan, runner, now=clock.now)
        self.assertEqual(first['exit_code'], rt.EXIT_PENDING)
        clock.advance(10)
        second = self.run_once(plan, runner, now=clock.now)
        self.assertEqual(second['status'], 'failed')
        self.assertEqual(self.state()['jobs']['a']['status'], 'failed')

    def test_retryable_kinds_can_be_narrowed(self) -> None:
        plan = self.load_plan([job('a')], defaults={
            'max_attempts': 3, 'retryable_kinds': ['network']})
        runner = ScriptedRunner({'a': [rt.JobResult.failure('timeout', '超时')]})
        report = self.run_once(plan, runner)
        self.assertEqual(report['exit_code'], rt.EXIT_FAILED)
        self.assertEqual(self.state()['jobs']['a']['status'], 'failed')


# --------------------------------------------------------------------------- 恢复 / 坏状态
class RecoveryTests(RuntimeCase):
    def test_crash_running_job_recovered_and_retried(self) -> None:
        plan = self.load_plan([job('a')])
        seed = rt.new_state(plan, now=BASE, plan_path=plan.path)
        seed['jobs']['a'].update({'status': 'running', 'attempts': 1})
        seed['run']['status'] = 'running'
        rt.save_state(self.state_path, seed, now=BASE)
        runner = ScriptedRunner()
        report = self.run_once(plan, runner, mode='resume')
        self.assertEqual(report['recovered'], ['a'])
        self.assertEqual(runner.calls, [('a', 2)])
        state = self.state()
        self.assertEqual(state['jobs']['a']['status'], 'succeeded')
        self.assertEqual(state['jobs']['a']['attempts'], 2)
        self.assertEqual(state['run']['recoveries'], 1)
        self.assertIn('crash_recovery',
                      [item['reason'] for item in state['jobs']['a']['history']
                       if item.get('event') == 'interrupted'])

    def test_crashed_job_with_exhausted_attempts_fails(self) -> None:
        plan = self.load_plan([job('a')], defaults={'max_attempts': 2})
        seed = rt.new_state(plan, now=BASE, plan_path=plan.path)
        seed['jobs']['a'].update({'status': 'running', 'attempts': 2})
        seed['run']['status'] = 'running'
        rt.save_state(self.state_path, seed, now=BASE)
        runner = ScriptedRunner()
        report = self.run_once(plan, runner, mode='resume')
        self.assertEqual(runner.calls, [])
        self.assertEqual(report['exit_code'], rt.EXIT_FAILED)
        self.assertEqual(self.state()['jobs']['a']['status'], 'failed')

    def test_resume_without_state_is_config_error(self) -> None:
        plan = self.load_plan([job('a')])
        with self.assertRaises(rt.StateError):
            self.run_once(plan, ScriptedRunner(), mode='resume')

    def test_corrupt_state_is_rejected(self) -> None:
        self.state_path.write_text('{not json', encoding='utf-8')
        plan = self.load_plan([job('a')])
        with self.assertRaises(rt.StateError):
            rt.load_state(self.state_path)
        with self.assertRaises(rt.StateError):
            self.run_once(plan, ScriptedRunner())

    def test_reset_state_archives_corrupt_file(self) -> None:
        self.state_path.write_text('{not json', encoding='utf-8')
        plan = self.load_plan([job('a')])
        report = self.run_once(plan, ScriptedRunner(), force_reset_state=True)
        self.assertEqual(report['exit_code'], rt.EXIT_OK)
        self.assertIsNotNone(report['archived_state'])
        backups = list(self.tmp.glob('state.json.reset-*.bak'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(self.state()['jobs']['a']['status'], 'succeeded')

    def test_unknown_job_status_rejected(self) -> None:
        plan = self.load_plan([job('a')])
        state = rt.new_state(plan, now=BASE, plan_path=plan.path)
        state['jobs']['a']['status'] = 'weird'
        rt.save_state(self.state_path, state, now=BASE)
        with self.assertRaises(rt.StateError):
            rt.load_state(self.state_path)

    def test_plan_digest_mismatch_rejected_until_allowed(self) -> None:
        plan = self.load_plan([job('a')])
        self.run_once(plan, ScriptedRunner())
        changed = self.load_plan([job('a', title='改过的标题')])
        with self.assertRaises(rt.StateError):
            self.run_once(changed, ScriptedRunner())
        report = self.run_once(changed, ScriptedRunner(), allow_plan_change=True)
        self.assertEqual(report['exit_code'], rt.EXIT_OK)
        self.assertTrue(any('digest' in item for item in report['warnings']))
        self.assertEqual(self.state()['plan']['digest'], changed.digest)

    def test_plan_growth_adds_pending_job(self) -> None:
        plan = self.load_plan([job('a')])
        self.run_once(plan, ScriptedRunner())
        grown = self.load_plan([job('a'), job('b')])
        report = self.run_once(grown, ScriptedRunner(), allow_plan_change=True)
        self.assertEqual(report['executed'], ['b'])
        self.assertEqual(self.state()['jobs']['a']['attempts'], 1)

    def test_out_of_plan_jobs_are_preserved_with_warning(self) -> None:
        plan = self.load_plan([job('a')])
        state = rt.new_state(plan, now=BASE, plan_path=plan.path)
        state['jobs']['ghost'] = rt._job_state(None, job_id='ghost')
        rt.save_state(self.state_path, state, now=BASE)
        report = self.run_once(plan, ScriptedRunner())
        self.assertTrue(any('计划外任务' in item for item in report['warnings']))
        self.assertIn('ghost', self.state()['jobs'])


# --------------------------------------------------------------------------- 依赖 / 禁用
class DependencyTests(RuntimeCase):
    def test_dependency_runs_in_same_tick_after_upstream(self) -> None:
        plan = self.load_plan([job('b', depends_on=['a']), job('a')])
        runner = ScriptedRunner()
        report = self.run_once(plan, runner)
        self.assertEqual(report['executed'], ['a', 'b'])
        self.assertEqual([call[0] for call in runner.calls], ['a', 'b'])

    def test_dependent_blocked_when_upstream_fails(self) -> None:
        plan = self.load_plan([job('a'), job('b', depends_on=['a'])])
        runner = ScriptedRunner({'a': [rt.JobResult.failure('config', '坏配置')]})
        report = self.run_once(plan, runner)
        self.assertEqual([call[0] for call in runner.calls], ['a'])
        state = self.state()
        self.assertEqual(state['jobs']['b']['status'], 'blocked')
        self.assertEqual(state['jobs']['b']['last_error_kind'], 'dependency')
        self.assertEqual(report['exit_code'], rt.EXIT_FAILED)
        self.assertTrue(any('阻塞' in item for item in report['warnings']))

    def test_disabled_job_skipped_then_requeued(self) -> None:
        plan = self.load_plan([job('a', enabled=False)])
        report = self.run_once(plan, ScriptedRunner())
        self.assertEqual(report['executed'], [])
        self.assertEqual(self.state()['jobs']['a']['status'], 'skipped')
        self.assertEqual(report['exit_code'], rt.EXIT_OK)
        enabled = self.load_plan([job('a')])
        report = self.run_once(enabled, ScriptedRunner(), allow_plan_change=True)
        self.assertEqual(report['executed'], ['a'])
        self.assertEqual(self.state()['jobs']['a']['status'], 'succeeded')


# --------------------------------------------------------------------------- 运行器契约
class RunnerContractTests(RuntimeCase):
    def test_subprocess_runner_builds_e2e_command(self) -> None:
        plan = self.load_plan([job(
            'evt_70', event_type='patch', planner='template',
            urls=['https://example.test/1', 'https://example.test/2'])])
        runner = rt.SubprocessRunner(python='python', root=Path('C:/repo'))
        context = rt.JobContext(
            job=plan.jobs[0], attempt=1, now=BASE, run_id='run-test',
            out_root=plan.out_root, delivery_dir=plan.delivery_dir,
            state_dir=self.tmp)
        command = runner.build_command(plan.jobs[0], context)
        self.assertEqual(command[0], 'python')
        self.assertEqual(command[3],
                         str(Path('C:/repo') / 'scripts' / 'v4_e2e_run.py'))
        pairs = {command[index]: command[index + 1]
                 for index in range(4, len(command) - 1, 2)}
        self.assertEqual(pairs['--title'], '任务 evt_70')
        self.assertEqual(pairs['--event-type'], 'patch')
        self.assertEqual(pairs['--event-id'], 'evt_70')
        self.assertEqual(pairs['--urls'], 'https://example.test/1,'
                                          'https://example.test/2')
        self.assertEqual(pairs['--out'], str(plan.out_root))
        self.assertEqual(pairs['--delivery-dir'], str(plan.delivery_dir))
        self.assertEqual(pairs['--planner'], 'template')
        self.assertEqual(pairs['--timeout'], '600.0')

    def test_failure_classification_matrix(self) -> None:
        self.assertEqual(rt.classify_failure('request timed out'), 'timeout')
        self.assertEqual(rt.classify_failure('Connection refused'), 'network')
        self.assertEqual(rt.classify_failure('missing DEEPSEEK_API_KEY'), 'auth')
        self.assertEqual(rt.classify_failure('bad config'), 'config')
        self.assertEqual(rt.classify_failure('weird failure'), 'unknown')
        self.assertEqual(rt.classify_failure('', exit_code=3), 'config')
        self.assertEqual(rt.classify_failure('anything', timed_out=True), 'timeout')
        self.assertTrue(rt.is_retryable('timeout'))
        self.assertTrue(rt.is_retryable('network'))
        self.assertFalse(rt.is_retryable('auth'))
        self.assertFalse(rt.is_retryable('config'))
        self.assertFalse(rt.is_retryable('unknown'))


# --------------------------------------------------------------------------- 并发
class ConcurrencyTests(RuntimeCase):
    def test_concurrency_limit_caps_parallel_runs(self) -> None:
        plan = self.load_plan([job(f'j{index}') for index in range(4)],
                              defaults={'max_concurrency': 2})
        runner = ScriptedRunner(sleep=0.08)
        report = self.run_once(plan, runner)
        self.assertEqual(len(report['executed']), 4)
        self.assertEqual(runner.peak, 2)

    def test_serial_limit_runs_one_at_a_time(self) -> None:
        plan = self.load_plan([job('a'), job('b'), job('c')],
                              defaults={'max_concurrency': 1})
        runner = ScriptedRunner(sleep=0.03)
        self.run_once(plan, runner)
        self.assertEqual(runner.peak, 1)


# --------------------------------------------------------------------------- 指标 / 健康
class MetricsTests(RuntimeCase):
    def test_metrics_accumulate_provider_cost_and_failures(self) -> None:
        plan = self.load_plan([job('a'), job('bad')])
        runner = ScriptedRunner({
            'a': [rt.JobResult.success(provider_calls=3,
                                       estimated_cost_cny=0.4,
                                       elapsed_seconds=1.5)],
            'bad': [rt.JobResult.failure('auth', '缺少 API Key',
                                         provider_calls=1,
                                         estimated_cost_cny=0.1,
                                         elapsed_seconds=0.5)],
        })
        report = self.run_once(plan, runner)
        metrics = json.loads(self.metrics_path.read_text(encoding='utf-8'))
        self.assertEqual(metrics['totals']['jobs'], 2)
        self.assertEqual(metrics['totals']['failed'], 1)
        self.assertEqual(metrics['providers']['cumulative_calls'], 4)
        self.assertAlmostEqual(metrics['providers']['cumulative_estimated_cost_cny'],
                               0.5)
        self.assertEqual(metrics['failures'][0]['job_id'], 'bad')
        self.assertEqual(metrics['failures'][0]['kind'], 'auth')
        self.assertEqual(metrics['durations']['slowest_job'], 'a')
        self.assertEqual(report['status'], 'failed')
        health = self.health_path.read_text(encoding='utf-8')
        self.assertIn('存在失败', health)
        self.assertIn('缺少 API Key', health)

    def test_pending_metrics_include_next_run(self) -> None:
        plan = self.load_plan([job('a')], defaults={'backoff_seconds': 30})
        runner = ScriptedRunner({'a': [rt.JobResult.failure('timeout', '超时')]})
        self.run_once(plan, runner)
        metrics = json.loads(self.metrics_path.read_text(encoding='utf-8'))
        self.assertEqual(metrics['pending'][0]['job_id'], 'a')
        self.assertEqual(metrics['pending'][0]['next_run_at'],
                         rt.iso(BASE + timedelta(seconds=30)))
        self.assertEqual(metrics['retries']['scheduled'][0]['delay_seconds'], 30)
        self.assertEqual(metrics['attempts']['this_tick'], 1)


# --------------------------------------------------------------------------- 停止 / 恢复
class SchedulerSwitchTests(RuntimeCase):
    def _seed_running(self, plan: rt.Plan) -> None:
        state = rt.new_state(plan, now=BASE, plan_path=plan.path)
        state['jobs']['a'].update({'status': 'running', 'attempts': 1})
        state['run']['status'] = 'running'
        rt.save_state(self.state_path, state, now=BASE)

    def test_stop_interrupts_running_and_blocks_execution(self) -> None:
        plan = self.load_plan([job('a')])
        self._seed_running(plan)
        summary = rt.stop_scheduler(self.state_path, now=BASE, reason='回滚演练')
        self.assertEqual(summary['interrupted'], ['a'])
        state = self.state()
        self.assertFalse(state['scheduler']['enabled'])
        self.assertEqual(state['jobs']['a']['status'], 'interrupted')

        runner = ScriptedRunner()
        report = self.run_once(plan, runner, now=BASE + timedelta(minutes=5),
                               mode='resume')
        self.assertEqual(report['exit_code'], rt.EXIT_STOPPED)
        self.assertEqual(report['status'], 'stopped')
        self.assertEqual(runner.calls, [])
        metrics = json.loads(self.metrics_path.read_text(encoding='utf-8'))
        self.assertEqual(metrics['status'], 'stopped')
        self.assertFalse(metrics['state']['scheduler_enabled'])
        self.assertIn('调度已停止', self.health_path.read_text(encoding='utf-8'))
        # 停止状态下任务保留 interrupted，不被改写成成功。
        self.assertEqual(self.state()['jobs']['a']['status'], 'interrupted')

    def test_start_reenables_and_completes_interrupted_job(self) -> None:
        plan = self.load_plan([job('a')])
        self._seed_running(plan)
        rt.stop_scheduler(self.state_path, now=BASE)
        summary = rt.start_scheduler(self.state_path, now=BASE)
        self.assertEqual(summary['requeued'], ['a'])
        report = self.run_once(plan, ScriptedRunner(), mode='resume')
        self.assertEqual(report['exit_code'], rt.EXIT_OK)
        self.assertEqual(self.state()['jobs']['a']['status'], 'succeeded')


if __name__ == '__main__':
    unittest.main()
