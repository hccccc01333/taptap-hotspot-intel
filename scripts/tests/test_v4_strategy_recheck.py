"""Offline tests for preregistered promotion/rollback rules (no network/model)."""
from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from context.strategy_learning import (
    DEFAULT_CANDIDATE, GATE_FINGERPRINT, check_overlap, canonical_url, decide,
    normalize_path, recheck, sha256_file, source_index,
)
from scripts.v4_strategy_recheck import main

CANDIDATE = DEFAULT_CANDIDATE
DEV_IDS = ['blue_archive_beauty_reaction', 'infinite_warm_outfit_water_bottle',
           'linhai_mascot_online', 'sky_light_encounter_bug']
HOLDOUT_IDS = ['gujie_immortality_free_fangame', 'hunger_wild_launch_event',
               'phigros_free_rhythm_game', 'tapaim_fps_aim_practice']

_ROOT = Path(__file__).resolve().parents[2]
_FROZEN_EVIDENCE = _ROOT / 'docs_local/evaluations/v4-system-evaluation-20261126'
_FROZEN_EVIDENCE_MISSING = '冻结评测证据属于本地证据目录（docs_local 不入库），此处跳过'


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')


def _events(ids: list[str], urls: list[str] | None = None) -> dict[str, Any]:
    urls = urls or [f'https://www.taptap.cn/moment/m-{item}' for item in ids]
    return {'schema': 'test-events-v0.1', 'events': [
        {'event_id': event_id, 'url': url} for event_id, url in zip(ids, urls)
    ]}


def _evaluation(rate: float, adaptive: int, legacy: int, unsupported: int,
                approvals: int, publications: int, promoted: int,
                quote_supported: int = 4, quote_total: int = 4) -> dict[str, Any]:
    return {
        'schema': 'test-candidate-evaluation-v0.1',
        'candidate': CANDIDATE,
        'signal_cards_built_rate': rate,
        'quote_supported': quote_supported,
        'quote_total': quote_total,
        'quote_supported_rate': quote_supported / quote_total if quote_total else 0.0,
        'unsupported_numeric_count': unsupported,
        'human_approvals': approvals,
        'public_deliveries': publications,
        'promoted_strategies': ['already_promoted'] * promoted,
        'article_adaptive_units': adaptive,
        'article_legacy_units': legacy,
    }


def _fixture(base: str | Path, *, rate: float = 1.0, adaptive: int = 8,
             legacy: int = 44, unsupported: int = 0, approvals: int = 0,
             publications: int = 0, promoted: int = 0,
             dev_ids: list[str] | None = None,
             holdout_ids: list[str] | None = None,
             holdout_urls: list[str] | None = None,
             omit_holdout: bool = False,
             extra_rows: list[dict[str, Any]] | None = None,
             system: dict[str, Any] | None = None) -> dict[str, Any]:
    root = Path(base)
    rel = {
        'record': 'frozen/system-evaluation.json',
        'anchor': 'frozen/handoff.json',
        'dev_eval': 'evidence/dev-candidate.json',
        'holdout_eval': 'evidence/holdout-candidate.json',
        'dev_manifest': 'manifests/dev-events.json',
        'holdout_manifest': 'manifests/holdout-events.json',
    }
    dev_ids = dev_ids if dev_ids is not None else list(DEV_IDS)
    holdout_ids = holdout_ids if holdout_ids is not None else list(HOLDOUT_IDS)
    _write_json(root / rel['dev_eval'], {
        **_evaluation(rate, adaptive, legacy, unsupported, approvals,
                      publications, promoted),
        'source_sha256': {rel['dev_eval']: '0' * 64},
    })
    _write_json(root / rel['holdout_eval'], {
        **_evaluation(rate, adaptive, legacy, unsupported, approvals,
                      publications, promoted),
        'source_sha256': {rel['holdout_eval']: '0' * 64},
    })
    _write_json(root / rel['dev_manifest'], _events(dev_ids))
    _write_json(root / rel['holdout_manifest'], _events(holdout_ids, holdout_urls))

    def row(role: str, evidence: str) -> dict[str, Any]:
        return {
            'candidate': CANDIDATE, 'dataset_role': role,
            'status': 'passed_local_review_only', 'business_metric': 'signal_cards_built',
            'metric_value': 4, 'metric_denominator': 4, 'metric_rate': rate,
            'adaptive_units': adaptive, 'legacy_units': legacy, 'extra_adaptive_units': 0,
            'decision': 'fixture row', 'evidence': evidence,
        }

    matrix = [row('development', rel['dev_eval'])]
    if not omit_holdout:
        matrix.append(row('holdout', rel['holdout_eval']))
    matrix.extend(extra_rows or [])
    decision_block = {'production_promotions': 0, 'human_approvals': 0,
                      'new_public_deliveries': 0}
    decision_block.update(system or {})
    record = {
        'schema': 'test-evaluation-record-v0.1',
        'sources': [
            {'path': rel[key], 'sha256': sha256_file(root / rel[key])}
            for key in ('dev_eval', 'holdout_eval', 'dev_manifest', 'holdout_manifest')
        ],
        'candidate_matrix': matrix,
        'decision': decision_block,
    }
    _write_json(root / rel['record'], record)
    anchor_digests = {normalize_path(rel[key]): sha256_file(root / rel[key])
                      for key in ('record', 'dev_eval', 'holdout_eval',
                                  'dev_manifest', 'holdout_manifest')}
    _write_json(root / rel['anchor'], {'source_sha256': anchor_digests})
    return {'root': root, 'rel': rel, 'record': record, 'anchor_path': rel['anchor']}


def _run(fixture: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return recheck(fixture['record'], fixture['root'], candidate=CANDIDATE,
                   dev_manifest=fixture['rel']['dev_manifest'],
                   holdout_manifest=fixture['rel']['holdout_manifest'],
                   anchor=fixture['anchor_path'],
                   record_path=fixture['rel']['record'], **kwargs)


def _failed(report: dict[str, Any]) -> list[str]:
    return report['decision_reasons']


class StrategyLearningTests(unittest.TestCase):
    def test_promote_when_all_preregistered_gates_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = _fixture(directory)
            report = _run(fixture)
        self.assertEqual(report['decision'], 'promote')
        self.assertEqual(_failed(report), [])
        self.assertTrue(report['source_binding']['ok'])
        self.assertEqual(report['source_binding']['checked'], 4)
        self.assertEqual(report['anchor_binding']['status'], 'verified')
        self.assertTrue(report['overlap_check']['ok'])
        self.assertEqual(set(report['roles']), {'development', 'holdout'})
        for role in ('development', 'holdout'):
            self.assertTrue(report['roles'][role]['metrics']['signal_cards_built_rate'] >= 1.0)
        self.assertTrue(report['version_record']['promotion_eligible'])
        self.assertEqual(report['version_record']['new_active_version'], 'V3')
        self.assertFalse(report['version_record']['publication_performed'])
        self.assertFalse(report['version_record']['production_config_modified'])
        self.assertEqual(report['version_record']['gate_fingerprint'], GATE_FINGERPRINT)
        self.assertTrue(report['version_record']['version_id'].startswith('v4sl-'))

    def test_keep_inactive_on_metric_or_cost_shortfall(self):
        cases = [
            {'rate': 0.75},
            {'adaptive': 45, 'legacy': 44},
            {'rate': 1.0, 'adaptive': 8, 'legacy': 44},
        ]
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                report = _run(_fixture(directory, **case))
                if case.get('rate') == 0.75:
                    self.assertEqual(report['decision'], 'keep_inactive')
                    self.assertTrue(any('.signal_cards_built_rate' in name
                                        for name in _failed(report)))
                elif case.get('adaptive', 8) > case.get('legacy', 44):
                    self.assertEqual(report['decision'], 'keep_inactive')
                    self.assertTrue(any('.cost_not_above_baseline' in name
                                        for name in _failed(report)))
                else:
                    self.assertEqual(report['decision'], 'promote')

    def test_rollback_on_forged_source_that_self_declares_a_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = _fixture(directory)
            target = fixture['root'] / fixture['rel']['holdout_eval']
            tampered = json.loads(target.read_text(encoding='utf-8'))
            tampered['signal_cards_built_rate'] = 1.0
            tampered['source_sha256'][fixture['rel']['holdout_eval']] = sha256_file(target)
            _write_json(target, tampered)
            report = _run(fixture)
        self.assertEqual(report['decision'], 'rollback')
        self.assertIn('candidate_evidence_bound', _failed(report))
        binding = next(gate for gate in report['gate_results']
                       if gate['gate'] == 'source_digests_verified')
        self.assertFalse(binding['passed'])
        self.assertTrue(any(item['status'] == 'mismatch'
                            for item in report['source_binding']['failures']))

    def test_rollback_on_duplicate_event_overlap(self):
        cases = [
            {'holdout_ids': HOLDOUT_IDS[:2] + [DEV_IDS[0], HOLDOUT_IDS[3]]},
            {'holdout_urls': [f'https://www.taptap.cn/moment/m-{item}'
                              for item in HOLDOUT_IDS[:3]] +
                             [f'https://www.taptap.cn/moment/m-{DEV_IDS[0]}']},
            {'holdout_ids': ['repeated_event', 'repeated_event', 'other_1', 'other_2']},
        ]
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                report = _run(_fixture(directory, **case))
                self.assertEqual(report['decision'], 'rollback')
                self.assertIn('holdout_disjoint', _failed(report))
                self.assertFalse(report['overlap_check']['ok'])

    def test_threshold_boundaries_are_inclusive(self):
        with tempfile.TemporaryDirectory() as directory:
            exact = _run(_fixture(directory, rate=1.0, adaptive=8, legacy=8))
        self.assertEqual(exact['decision'], 'promote')
        self.assertTrue(all(gate['passed'] for gate in exact['gate_results']))
        for case, expected_failure in (
            ({'rate': 1.0 - 1e-6}, 'development.signal_cards_built_rate'),
            ({'adaptive': 9, 'legacy': 8}, 'development.cost_not_above_baseline'),
        ):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as directory:
                report = _run(_fixture(directory, **case))
                self.assertEqual(report['decision'], 'keep_inactive')
                self.assertIn(expected_failure, _failed(report))

    def test_hard_compliance_counts_force_rollback(self):
        for field, value in (('unsupported', 1), ('approvals', 1),
                             ('publications', 1), ('promoted', 1)):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as directory:
                report = _run(_fixture(directory, **{field: value}))
                self.assertEqual(report['decision'], 'rollback')
                self.assertTrue(any(f'.{field if field != "approvals" else "automatic_approvals"}'
                                    in name or f'system_{field}' in name
                                    for name in _failed(report)))

    def test_missing_holdout_role_is_a_hard_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            report = _run(_fixture(directory, omit_holdout=True))
        self.assertEqual(report['decision'], 'rollback')
        self.assertIn('required_roles_present', _failed(report))

    def test_prior_failed_attempts_are_retained_not_deleted(self):
        extra = [{'candidate': CANDIDATE, 'dataset_role': 'holdout-failed-dns',
                  'status': 'failed_inactive', 'metric_value': 0, 'metric_denominator': 4,
                  'metric_rate': 0.0, 'adaptive_units': 0, 'legacy_units': 0,
                  'evidence': 'evidence/holdout-candidate.json'},
                 {'candidate': CANDIDATE, 'dataset_role': 'temporal-stability',
                  'status': 'completed_with_drift', 'metric_value': 4,
                  'metric_denominator': 4, 'metric_rate': 1.0,
                  'adaptive_units': 8, 'legacy_units': 44,
                  'evidence': 'evidence/holdout-candidate.json'}]
        with tempfile.TemporaryDirectory() as directory:
            report = _run(_fixture(directory, extra_rows=extra))
        self.assertEqual(report['decision'], 'promote')
        self.assertEqual(len(report['excluded_rows']), 2)
        self.assertTrue(all(row['reason'] for row in report['excluded_rows']))

    def test_cli_writes_only_to_out_dir_and_keeps_compliance_boundary(self):
        with tempfile.TemporaryDirectory() as root_dir, \
                tempfile.TemporaryDirectory() as out_dir:
            fixture = _fixture(root_dir)
            before = {str(path.relative_to(root_dir)): sha256_file(path)
                      for path in fixture['root'].rglob('*') if path.is_file()}
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main([
                    '--root', str(fixture['root']),
                    '--evaluation-record', fixture['rel']['record'],
                    '--dev-manifest', fixture['rel']['dev_manifest'],
                    '--holdout-manifest', fixture['rel']['holdout_manifest'],
                    '--anchor', fixture['anchor_path'],
                    '--out', out_dir,
                ])
            after = {str(path.relative_to(root_dir)): sha256_file(path)
                     for path in fixture['root'].rglob('*') if path.is_file()}
            summary = json.loads(stdout.getvalue())
            report = json.loads((Path(out_dir) / 'strategy-recheck.json').read_text(encoding='utf-8'))
            version = json.loads((Path(out_dir) / 'strategy-version.json').read_text(encoding='utf-8'))
            out_names = sorted(path.name for path in Path(out_dir).iterdir())
        self.assertEqual(code, 0)
        self.assertEqual(before, after)
        self.assertEqual(summary['decision'], 'promote')
        self.assertEqual(summary['production_default'], 'V3')
        self.assertFalse(summary['publication_performed'])
        self.assertFalse(summary['production_config_modified'])
        self.assertEqual(version, report['version_record'])
        self.assertEqual(out_names, ['strategy-recheck.json', 'strategy-version.json'])

    @unittest.skipUnless(
        (_FROZEN_EVIDENCE / 'system-evaluation.json').is_file()
        and (_FROZEN_EVIDENCE / 'human-review-handoff.json').is_file(),
        _FROZEN_EVIDENCE_MISSING,
    )
    def test_real_frozen_record_rechecks_the_unseen_holdout(self):
        root = _ROOT
        record_path = ('docs_local/evaluations/v4-system-evaluation-20261126/'
                       'system-evaluation.json')
        anchor_path = ('docs_local/evaluations/v4-system-evaluation-20261126/'
                       'human-review-handoff.json')
        record = json.loads((root / record_path).read_text(encoding='utf-8'))
        report = recheck(record, root, record_path=record_path, anchor=anchor_path)
        self.assertEqual(report['decision'], 'promote')
        self.assertEqual(_failed(report), [])
        self.assertEqual(report['source_binding']['checked'], 28)
        self.assertEqual(report['source_binding']['verified'], 28)
        self.assertEqual(report['anchor_binding']['status'], 'verified')
        self.assertEqual(report['overlap_check']['id_overlap'], [])
        self.assertEqual(report['overlap_check']['url_overlap'], [])
        self.assertEqual(len(report['excluded_rows']), 2)
        for role in ('development', 'holdout'):
            metrics = report['roles'][role]['metrics']
            self.assertEqual(metrics['signal_cards_built_rate'], 1.0)
            self.assertEqual(metrics['quote_supported_rate'], 1.0)
            self.assertEqual(metrics['unsupported_numeric_count'], 0)
            self.assertEqual(metrics['automatic_approvals'], 0)
            self.assertEqual(metrics['publications'], 0)
            self.assertLessEqual(metrics['cost_ratio'], 1.0)
        self.assertEqual(report['version_record']['decision'], 'promote')
        self.assertEqual(report['version_record']['production_default'], 'V3')
        self.assertFalse(report['version_record']['publication_performed'])

    def test_helpers_canonicalize_paths_and_urls(self):
        self.assertEqual(normalize_path('a\\b\\c.json'), 'a/b/c.json')
        self.assertEqual(canonical_url('https://www.taptap.cn/moment/123?x=1'),
                         'taptap.cn/moment/123')
        with self.assertRaises(ValueError):
            source_index({'sources': [
                {'path': 'a.json', 'sha256': 'a' * 64},
                {'path': 'a.json', 'sha256': 'b' * 64},
            ]})
        self.assertEqual(decide([{'passed': True, 'severity': 'performance'}]), 'promote')
        self.assertEqual(decide([{'passed': False, 'severity': 'cost'}]), 'keep_inactive')
        self.assertEqual(decide([{'passed': False, 'severity': 'integrity'}]), 'rollback')
        self.assertTrue(check_overlap([], [])['ok'])


if __name__ == '__main__':
    unittest.main()
