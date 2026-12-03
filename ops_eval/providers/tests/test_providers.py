"""Offline tests for the OpsEval provider/model pool.

Every client is an injected stub; these tests perform no network calls.
Run from the workspace root::

    python -X utf8 -m unittest discover -s ops_eval/providers -p "test_*.py"
"""
from __future__ import annotations

import unittest

from ops_eval.providers import openrouter
from ops_eval.providers.errors import (CredentialsMissing, FreeOnlyViolation,
                                       PaidFallbackRefused, QuotaExhausted,
                                       SilentDowngrade, TrainingNotAllowed)
from ops_eval.providers.model_discovery import discover, probe_with_client
from ops_eval.providers.model_registry import (MODELS, count_independent_families,
                                               get_model, independent_families,
                                               validate_panel)
from ops_eval.providers.opencode import build_client
from ops_eval.providers.provider_bridge import (AuditLog, OpenCodeBridge,
                                                ProviderPolicy, load_config,
                                                load_policy)
from ops_eval.providers.quota_manager import QuotaManager


class StubClient:
    """Injected ModelClient stub: deterministic, no I/O."""

    def __init__(self, *, model: str | None = None, content: str = '{"ok": true}',
                 usage: dict | None = None, raises: Exception | None = None) -> None:
        self.model = model
        self.content = content
        self.usage = usage if usage is not None else {}
        self.raises = raises
        self.calls: list[dict] = []

    def complete(self, prompt: str, *, model: str, max_tokens: int,
                 event_id: str, session: str) -> dict:
        self.calls.append({'prompt': prompt, 'model': model, 'max_tokens': max_tokens,
                           'event_id': event_id, 'session': session})
        if self.raises is not None:
            raise self.raises
        return {'content': self.content, 'usage': dict(self.usage),
                'model': self.model or model, 'id': 'stub-call', 'finish_reason': 'stop'}


class StubResponse:
    def __init__(self, data: dict, status_code: int = 200) -> None:
        self.status_code = status_code
        self.text = 'stub'
        self._data = data

    def json(self) -> dict:
        return self._data


def _call(bridge: OpenCodeBridge, model: str = 'hy4-flash-free',
          event_id: str = 'event-001') -> dict:
    return bridge.complete('test prompt', model=model, max_tokens=512,
                           event_id=event_id, session='session-001')


class ConfigTests(unittest.TestCase):
    def test_config_flags_are_free_only_and_panel_independent(self) -> None:
        cfg = load_config()
        providers = cfg['providers']
        self.assertTrue(providers['free_only'])
        self.assertFalse(providers['paid_fallback'])
        self.assertTrue(providers['dynamic_discovery'])
        self.assertTrue(providers['pin_model_version'])
        policy = load_policy()
        self.assertEqual((policy.active_panel_size, policy.min_independent_families), (5, 3))
        self.assertTrue(policy.exclude_generator_family)
        self.assertFalse(policy.allow_training)

    def test_registry_has_all_ten_declared_free_models(self) -> None:
        ids = [spec.model_id for spec in MODELS]
        self.assertEqual(len(ids), 10)
        self.assertEqual(len(set(ids)), 10)
        for model_id in ('beam-free', 'deepseek-v4.1-flash-free', 'mimo-v2.6-flash-free',
                         'nemotron-3.5-lightning-free', 'nemotron-3.5-super-vl-free',
                         'flint-40b-free', 'hy4-flash-free', 'iceman-free',
                         'tidepool-alpha-free', 'seaglass-alpha-free'):
            with self.subTest(model=model_id):
                self.assertIn(model_id, ids)
                self.assertTrue(get_model(model_id).free)


class FamilyIndependenceTests(unittest.TestCase):
    def test_unknown_family_is_not_independent(self) -> None:
        ids = ['beam-free', 'hy4-flash-free', 'flint-40b-free',
               'tidepool-alpha-free', 'seaglass-alpha-free']
        self.assertEqual(independent_families(ids), frozenset())
        self.assertEqual(count_independent_families(ids), 0)

    def test_nemotron_variants_form_one_family(self) -> None:
        ids = ['nemotron-3.5-lightning-free', 'nemotron-3.5-super-vl-free']
        self.assertEqual(independent_families(ids), frozenset({'nemotron'}))
        self.assertEqual(count_independent_families(ids), 1)

    def test_generator_family_is_excluded(self) -> None:
        ids = ['deepseek-v4.1-flash-free', 'mimo-v2.6-flash-free',
               'nemotron-3.5-lightning-free']
        self.assertEqual(independent_families(ids, generator_family='deepseek'),
                         frozenset({'mimo', 'nemotron'}))

    def test_panel_needs_three_known_families(self) -> None:
        ids = ['deepseek-v4.1-flash-free', 'mimo-v2.6-flash-free',
               'nemotron-3.5-lightning-free', 'beam-free']
        self.assertEqual(count_independent_families(ids), 3)
        panel = validate_panel(ids, min_independent_families=3, active_panel_size=5)
        self.assertTrue(panel['valid'])
        self.assertEqual(panel['unknown_family_ids'], ('beam-free',))
        bad = validate_panel(ids[:2] + ['hy4-flash-free'], min_independent_families=3)
        self.assertFalse(bad['valid'])


class BridgePolicyTests(unittest.TestCase):
    def test_free_only_refuses_paid_model_without_calling_client(self) -> None:
        stub = StubClient()
        bridge = OpenCodeBridge(client=stub, policy=ProviderPolicy(free_only=True))
        with self.assertRaises(PaidFallbackRefused):
            _call(bridge, model='gpt-4o')
        self.assertEqual(stub.calls, [])
        self.assertEqual(bridge.audit.records[-1].status, 'refused')

    def test_paid_fallback_flag_does_not_enable_paid_switch(self) -> None:
        for policy in (ProviderPolicy(free_only=True, paid_fallback=True),
                       ProviderPolicy(free_only=False, paid_fallback=True)):
            with self.subTest(policy=policy):
                stub = StubClient()
                bridge = OpenCodeBridge(client=stub, policy=policy)
                with self.assertRaises(PaidFallbackRefused):
                    _call(bridge, model='paid-provider/model')
                self.assertEqual(stub.calls, [])

    def test_no_silent_model_downgrade(self) -> None:
        stub = StubClient(model='beam-free')
        bridge = OpenCodeBridge(client=stub, policy=ProviderPolicy())
        with self.assertRaises(SilentDowngrade):
            _call(bridge, model='hy4-flash-free')
        self.assertEqual(len(stub.calls), 1)
        self.assertEqual(bridge.audit.records[-1].status, 'failed')

    def test_reported_nonzero_cost_refused(self) -> None:
        stub = StubClient(usage={'cost': 0.42})
        bridge = OpenCodeBridge(client=stub, policy=ProviderPolicy())
        with self.assertRaises(FreeOnlyViolation):
            _call(bridge)
        self.assertEqual(bridge.audit.records[-1].status, 'failed')

    def test_training_model_refused_by_default(self) -> None:
        stub = StubClient()
        bridge = OpenCodeBridge(client=stub, policy=ProviderPolicy())
        with self.assertRaises(TrainingNotAllowed):
            _call(bridge, model='iceman-free')
        self.assertEqual(stub.calls, [])

    def test_successful_call_is_audited_with_model_id_and_version(self) -> None:
        stub = StubClient()
        audit = AuditLog()
        bridge = OpenCodeBridge(client=stub, audit=audit, policy=ProviderPolicy())
        result = _call(bridge)
        self.assertEqual(result['model'], 'hy4-flash-free')
        row = audit.records[-1]
        self.assertEqual(row.model_id, 'hy4-flash-free')
        self.assertEqual(row.model_version, get_model('hy4-flash-free').version)
        self.assertEqual(row.status, 'completed')
        self.assertTrue(row.chosen_at)

    def test_missing_client_factory_is_explicit_credentials_error(self) -> None:
        bridge = OpenCodeBridge(policy=ProviderPolicy())
        with self.assertRaises(CredentialsMissing):
            _call(bridge)
        self.assertEqual(bridge.audit.records[-1].status, 'failed')

    def test_no_key_in_environment_is_explicit_error(self) -> None:
        with self.assertRaises(CredentialsMissing) as caught:
            build_client(key_loader=lambda: None)
        self.assertIn('OPENCODE_API_KEY', str(caught.exception))

    def test_injected_key_loader_is_reused(self) -> None:
        client = build_client(key_loader=lambda: '  stub-key  ')
        self.assertEqual(client.api_key, 'stub-key')
        self.assertEqual(client.base_url, 'https://opencode.ai/inference/go/openai/v1')


class QuotaTests(unittest.TestCase):
    def test_quota_exhaustion_holds_task_and_stops_judge(self) -> None:
        quota = QuotaManager({'hy4-flash-free': 1})
        first = quota.reserve('hy4-flash-free', 'event-1', session='s1')
        quota.finalize(first.reservation_id, status='ok')
        with self.assertRaises(QuotaExhausted) as caught:
            quota.reserve('hy4-flash-free', 'event-2', session='s2')
        error = caught.exception
        self.assertTrue(error.hold_action['stop_judge'])
        self.assertFalse(error.hold_action['paid_fallback'])
        self.assertFalse(error.hold_action['standards_relaxed'])
        self.assertEqual(error.hold_action['action'], 'hold_task')
        held = quota.held_tasks()
        self.assertEqual(len(held), 1)
        self.assertEqual(held[0].event_id, 'event-2')
        self.assertFalse(held[0].standards_relaxed)

    def test_failed_calls_still_consume_quota(self) -> None:
        quota = QuotaManager({'beam-free': 2})
        first = quota.reserve('beam-free', 'event-1')
        quota.finalize(first.reservation_id, status='failed', error='timeout')
        second = quota.reserve('beam-free', 'event-2')
        quota.finalize(second.reservation_id, status='ok')
        self.assertEqual(quota.usage('beam-free')['used'], 2)
        with self.assertRaises(QuotaExhausted):
            quota.reserve('beam-free', 'event-3')

    def test_bridge_does_not_downgrade_to_paid_when_quota_exhausted(self) -> None:
        stub = StubClient()
        quota = QuotaManager({'hy4-flash-free': 1})
        bridge = OpenCodeBridge(client=stub, quota=quota, policy=ProviderPolicy())
        _call(bridge, event_id='event-1')
        with self.assertRaises(QuotaExhausted):
            _call(bridge, event_id='event-2')
        self.assertEqual(len(stub.calls), 1)
        self.assertEqual(bridge.audit.records[-1].status, 'held')


class DiscoveryTests(unittest.TestCase):
    def test_documented_id_alone_is_not_available(self) -> None:
        result = discover()
        self.assertEqual(result.available_ids, ())
        self.assertTrue(all(row.source not in ('supplier_list', 'live_probe')
                            for row in result.records))
        by_id = {row.model_id: row for row in result.records}
        self.assertEqual(by_id['hy4-flash-free'].source, 'declared_only')
        self.assertEqual(by_id['iceman-free'].reason, 'training_not_allowed')

    def test_supplier_list_and_probe_are_observations(self) -> None:
        listed = discover(supplier_models=['beam-free'])
        self.assertEqual(listed.available_ids, ('beam-free',))
        probed = discover(supplier_models=['beam-free'],
                          probe=lambda model_id: model_id == 'hy4-flash-free')
        self.assertEqual(probed.available_ids, ('hy4-flash-free',))
        self.assertEqual(probed.records[0].source, 'live_probe')

    def test_probe_failure_overrides_supplier_list(self) -> None:
        result = discover(supplier_models=['beam-free'], probe=lambda model_id: False)
        self.assertEqual(result.available_ids, ())
        self.assertEqual(result.records[0].reason, 'probe_negative')

    def test_discovery_uses_existing_health_client_probe(self) -> None:
        ok = StubClient(content='{"ok": true}')
        broken = StubClient(content='{}')
        self.assertTrue(probe_with_client(ok, 'hy4-flash-free'))
        self.assertFalse(probe_with_client(broken, 'hy4-flash-free'))


class OpenRouterTests(unittest.TestCase):
    def test_openrouter_requires_explicit_optin_and_key(self) -> None:
        self.assertFalse(openrouter.configured(config={'providers': {}}, environ={}))
        self.assertFalse(openrouter.configured(
            config={'providers': {'openrouter_enabled': True}}, environ={}))
        self.assertTrue(openrouter.configured(
            config={'providers': {'openrouter_enabled': True}},
            environ={'OPENROUTER_API_KEY': 'stub-key'}))
        with self.assertRaises(CredentialsMissing):
            openrouter.build(config={'providers': {}}, environ={})

    def test_openrouter_is_stubbed_and_refuses_paid_model(self) -> None:
        def fake_post(url: str, **kwargs: dict) -> StubResponse:
            return StubResponse({'choices': [{'message': {'content': 'ok'},
                                              'finish_reason': 'stop'}],
                                 'model': kwargs['json']['model'], 'usage': {}})

        client = openrouter.OpenRouterClient(api_key='stub-key', http_post=fake_post)
        result = client.complete('p', model='mimo-v2.6-flash-free', max_tokens=64,
                                 event_id='event-1', session='s1')
        self.assertEqual(result['content'], 'ok')
        with self.assertRaises(PaidFallbackRefused):
            client.complete('p', model='paid-model', max_tokens=64,
                            event_id='event-1', session='s1')


if __name__ == '__main__':
    unittest.main()
