# -*- coding: utf-8 -*-
"""Bounded retry, checkpoint resume, leases, scheduler and cache."""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ops_eval.runtime.audit import AuditLog, redact
from ops_eval.runtime.cache import TTLCache
from ops_eval.runtime.checkpoint import CheckpointStore
from ops_eval.runtime.queue import DurableQueue
from ops_eval.runtime.retry_policy import RetryExhausted, RetryPolicy, run_with_retry
from ops_eval.runtime.scheduler import Scheduler, TaskSpec

BASE = Path(__file__).resolve().parents[1] / 'state'
BASE.mkdir(parents=True, exist_ok=True)


class RuntimeLayerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=BASE)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.audit = AuditLog(self.root)

    def test_bounded_retry_and_full_audit(self):
        calls = []

        def always_fail():
            calls.append(1)
            raise RuntimeError('上游失败')

        with self.assertRaises(RetryExhausted) as ctx:
            run_with_retry(always_fail, policy=RetryPolicy(max_attempts=3),
                           audit=self.audit, label='model_call', sleep=lambda _: None)
        self.assertEqual(len(calls), 3)
        self.assertEqual(ctx.exception.attempts, 3)
        self.assertEqual(len([e for e in self.audit.events('retry')
                              if e['actor'] == 'model_call']), 3)
        self.assertEqual(redact({'api_key': 'SECRET', 'nested': {'token': 'x'}}),
                         {'api_key': '***REDACTED***',
                          'nested': {'token': '***REDACTED***'}})
        self.assertEqual(len(self.audit.events()), 3)

    def test_checkpoint_resume_and_stale_hash(self):
        store = CheckpointStore(self.root)
        saved = store.save('job:1', {'processed': [1, 2]})
        resumed = store.resume('job:1', {'processed': []})
        self.assertEqual(resumed.state, {'processed': [1, 2]})
        self.assertEqual(resumed.sha256, saved.sha256)
        with self.assertRaises(ValueError):
            store.save('job:1', {'processed': [3]}, expected_sha256='stale')
        new = store.save('job:1', {'processed': [1, 2, 3]},
                         expected_sha256=saved.sha256)
        self.assertEqual(store.load('job:1').state, new.state)
        self.assertEqual(new.sequence, 2)

    def test_queue_lease_expiry_and_bounded_failures(self):
        clock = [100.0]
        queue = DurableQueue(self.root, now_fn=lambda: clock[0])
        queue.enqueue('j1', {'task': 'x'})
        queue.enqueue('j1', {'task': 'duplicate'})
        enqueues = [e for e in queue.snapshot()['j1']['history'] if e['op'] == 'enqueue']
        self.assertEqual(len(enqueues), 1)
        leased = queue.claim('worker-a', lease_seconds=10)
        self.assertEqual(leased.attempts, 1)
        self.assertIsNone(queue.claim('worker-b', lease_seconds=10))
        clock[0] = 111.0
        reclaimed = queue.claim('worker-b', lease_seconds=10)
        self.assertEqual(reclaimed.lease_owner, 'worker-b')
        self.assertEqual(reclaimed.attempts, 2)
        # Each retry needs a new lease; attempts are capped at three.
        policy = RetryPolicy(max_attempts=3)
        self.assertEqual(queue.fail('j1', 'transient', policy=policy).status, 'queued')
        clock[0] = 120.0
        queue.claim('worker-c', lease_seconds=10)
        self.assertEqual(queue.fail('j1', 'transient', policy=policy).status, 'failed')
        self.assertEqual(len([h for h in queue.get('j1').history if h['op'] == 'fail']), 2)

    def test_scheduler_due_once_and_cache_ttl(self):
        clock = [100.0]
        checkpoints = CheckpointStore(self.root)
        queue = DurableQueue(self.root, now_fn=lambda: clock[0])
        scheduler = Scheduler(queue, checkpoints, audit=self.audit,
                              now_fn=lambda: clock[0])
        scheduler.register(TaskSpec('daily', 10, {'kind': 'daily'}))
        first = scheduler.due()
        self.assertEqual(len(first), 1)
        self.assertEqual(len(scheduler.due()), 0)
        self.assertEqual(scheduler.next_run('daily'), 110.0)
        clock[0] = 110.0
        self.assertEqual(len(scheduler.due()), 1)

        times = [0.0]
        cache = TTLCache(ttl_seconds=5, now_fn=lambda: times[0])
        cache.put('prompt', 'answer', model='beam-free')
        self.assertEqual(cache.get('prompt', model='beam-free'), 'answer')
        times[0] = 6.0
        self.assertIsNone(cache.get('prompt', model='beam-free'))
        self.assertEqual(cache.stats()['hits'], 1)
        self.assertEqual(cache.stats()['misses'], 1)


if __name__ == '__main__':
    unittest.main()
