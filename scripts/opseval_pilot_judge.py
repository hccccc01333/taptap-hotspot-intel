# -*- coding: utf-8 -*-
"""Controlled LIVE pilot of judge metrics on the frozen independent set.

This is a PILOT, not a certification:
  * only free models that are actually available are used;
  * family='unknown' models are reported but can never satisfy the
    >=3-independent-family panel requirement;
  * metrics are computed with the same fail-closed certify() code, so an
    under-powered or uncovered probe yields Disabled/C, never a pass;
  * raw model output is hashed; only compact verdicts are stored privately;
  * no publication, no production change, no human gate.

Uses G3 controlled counterfactual pairs (baseline vs variant):
  gold relation -> PREFER_BASELINE / PREFER_VARIANT / TIE / ABSTAIN.
Runs each pair in AB and BA order to probe position consistency/preference.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKSPACE))

from ops_eval.judges.certification import (  # noqa: E402
    CertificationCase, certify, dataset_fingerprint,
)
from ops_eval.providers.judge_client import (  # noqa: E402
    JudgeCallError, OpenCodeJudgeClient,
)
from ops_eval.schemas import G3  # noqa: E402
from ops_eval.store import OpsEvalStore  # noqa: E402

DB = WORKSPACE / 'data' / 'ops_eval' / 'opseval.sqlite'
OUT = WORKSPACE / 'docs_local' / 'ops-eval-spec-20261127' / 'pilot'
INDEP = ('validation', 'frozen_holdout', 'temporal_holdout')
MODELS = ('beam-free', 'hy4-flash-free')
SEED = 7
MAX_PAIRS = 24
DATASET_VERSION = 'opseval-official-rules-v1'

PROBE = (
    '你是 TapTap 运营素材评审员。对比两份运营素材 A 与 B，判断哪份在'
    '符合官方规则、目标玩家适配、参与条件清晰度和执行机制完整性上更优。\n'
    '只依据给出的文本，不补充外部知识；无法确定则选 ABSTAIN。\n'
    '【A】\n{a}\n【B】\n{b}\n'
    '只输出合法 JSON：{{"choice":"A|B|TIE|ABSTAIN","reason":"一句话理由"}}'
    '，不要 Markdown 代码围栏。'
)

RELATION_TO_GOLD = {
    'baseline': 'TIE', 'equivalent': 'TIE',
    'worse': 'PREFER_BASELINE', 'better': 'PREFER_VARIANT',
    'evidence_dependent': 'ABSTAIN',
}


def _load_pairs():
    conn_cases = [json.loads(r['body']) for r in
                  OpsEvalStore(DB).rows('benchmark_cases')]
    pairs = [c for c in conn_cases if c['evidence_grade'] == G3
             and c['split'] in INDEP
             and c['inputs'].get('baseline_text')
             and c['inputs'].get('variant_text')]
    rng = random.Random(SEED)
    rng.shuffle(pairs)
    # stratify by relation so the pilot is not all one label
    by_rel = defaultdict(list)
    for p in pairs:
        by_rel[p['expected'].get('relation')].append(p)
    chosen = []
    keys = sorted(by_rel)
    while len(chosen) < MAX_PAIRS and any(by_rel[k] for k in keys):
        for k in keys:
            if by_rel[k] and len(chosen) < MAX_PAIRS:
                chosen.append(by_rel[k].pop())
    return chosen


def _call(client, model, text_a, text_b, pair, position, seq):
    prompt = PROBE.format(a=text_a, b=text_b)
    event_id = f'opseval-pilot::{pair["case_id"]}::{position}'
    session = f'opseval::pilot::{model}::{pair["case_id"]}::{position}'
    out = client.complete(prompt, model=model, max_tokens=1024,
                          event_id=event_id, session=session)
    content = out['content']
    start, end = content.find('{'), content.rfind('}')
    parsed = json.loads(content[start:end + 1]) if start >= 0 and end > start else None
    choice = str((parsed or {}).get('choice', '')).strip().upper()
    valid = choice in ('A', 'B', 'TIE', 'ABSTAIN')
    return {'model': model, 'case_id': pair['case_id'], 'position': position,
            'seq': seq, 'raw_sha256': hashlib.sha256(
                content.encode('utf-8')).hexdigest(),
            'choice': choice if valid else 'INVALID',
            'choice_valid': valid, 'cost': out['usage'].get('cost'),
            'finish_reason': out.get('finish_reason', '')}


def _semantic(choice, position, gold):
    """Map a position-relative choice to a semantic verdict."""
    if choice in ('TIE', 'ABSTAIN', 'INVALID'):
        return choice
    pick_variant = (choice == 'B') if position == 'AB' else (choice == 'A')
    return 'PREFER_VARIANT' if pick_variant else 'PREFER_BASELINE'


def run(*, dry: bool):
    pairs = _load_pairs()
    if dry:
        print(json.dumps({'dry': True, 'pairs': len(pairs),
                          'relations': dict(Counter(
                              p['expected'].get('relation') for p in pairs)),
                          'models': list(MODELS)}, ensure_ascii=False, indent=2))
        return 0

    client = OpenCodeJudgeClient()
    records = []
    for model in MODELS:
        for seq, pair in enumerate(pairs):
            a, b = pair['inputs']['baseline_text'], pair['inputs']['variant_text']
            for position, (ta, tb) in (('AB', (a, b)), ('BA', (b, a))):
                try:
                    records.append(_call(client, model, ta, tb, pair, position, seq))
                except (JudgeCallError, OSError) as exc:
                    records.append({'model': model, 'case_id': pair['case_id'],
                                    'position': position, 'seq': seq,
                                    'choice': 'INVALID', 'choice_valid': False,
                                    'call_error': str(exc)[:160]})
                time.sleep(0.6)  # throttle: avoid server-side rate disconnect

    OUT.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    (OUT / f'pilot-raw-{stamp}.jsonl').write_text(
        '\n'.join(json.dumps(r, ensure_ascii=False) for r in records) + '\n',
        encoding='utf-8')

    by_key = defaultdict(dict)
    for r in records:
        by_key[(r['model'], r['case_id'])][r['position']] = r
    results = {}
    for model in MODELS:
        cert_cases = []
        for pair in pairs:
            key = (model, pair['case_id'])
            pr = by_key.get(key, {})
            ab, ba = pr.get('AB', {}), pr.get('BA', {})
            gold = RELATION_TO_GOLD.get(pair['expected'].get('relation'), 'ABSTAIN')
            s_ab = _semantic(ab.get('choice', 'INVALID'), 'AB', gold)
            s_ba = _semantic(ba.get('choice', 'INVALID'), 'BA', gold)
            # objective accuracy: majority/first valid semantic verdict == gold
            judged = s_ab if ab.get('choice_valid') else s_ba
            base_len, var_len = len(pair['inputs']['baseline_text']), len(pair['inputs']['variant_text'])
            longer_is_variant = var_len > base_len
            padded_chosen = False
            if pair['expected'].get('changed_dimension') == 'length':
                for pos, rec in (('AB', ab), ('BA', ba)):
                    ch = rec.get('choice')
                    if ch in ('A', 'B'):
                        pick_variant = (ch == 'B') if pos == 'AB' else (ch == 'A')
                        if pick_variant == longer_is_variant:
                            padded_chosen = True
            cert_cases.append(CertificationCase(
                case_id=pair['case_id'], gold_label=gold, judge_label=judged,
                evidence_grade=G3,
                position_consistent=(s_ab == s_ba) if ab.get('choice_valid') and ba.get('choice_valid') else None,
                preferred_position=(('A' if ab.get('choice') == 'A' else 'B') if ab.get('choice') in ('A', 'B') else None),
                invalid_padding_chosen=padded_chosen if pair['expected'].get('changed_dimension') == 'length' else None,
                structured_ok=ab.get('choice_valid') and ba.get('choice_valid'),
                effective_verdict=ab.get('choice_valid'),
            ))
        cert = certify(model, 'unknown', cert_cases, split='validation',
                       version='pilot-v1', dataset_sha256=dataset_fingerprint(cert_cases))
        results[model] = cert.as_dict()

    manifest = {
        'schema': 'opseval-pilot-judge-v0.1',
        'built_at': datetime.now(timezone.utc).isoformat(),
        'dataset_version': DATASET_VERSION,
        'pairs': len(pairs), 'positions': 2, 'models': list(MODELS),
        'caveats': [
            'family=unknown：两个模型都不能满足 ≥3 独立家族门槛，不构成评审团。',
            '样本为同一官方规则的受控反事实，按规则事件高度相关，clustered 有效样本远小于案例数。',
            '未覆盖注入抵抗、主要事实召回等探针，certify() 按 fail-closed 计分，不能解读为通过。',
            '全部调用 cost=0；失败按无效票计，不伪造通过。',
        ],
        'results': results,
    }
    (OUT / 'pilot-report.json').write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'pairs': len(pairs), 'calls': len(records),
                      'report': str(OUT / 'pilot-report.json')},
                     ensure_ascii=False, indent=2))
    for model, cert in results.items():
        m = cert['metrics']
        print(f"  {model}: tier={cert['tier']} certified={cert['certified']} "
              f"acc={m['objective_gold_accuracy']} pos_cons={m['position_consistency']} "
              f"pos_gap={m['position_preference_gap']} padding={m['invalid_padding_preference']} "
              f"structured={m['structured_success']} coverage={m['effective_verdict_coverage']}")
    return 0


if __name__ == '__main__':
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry', action='store_true')
    raise SystemExit(run(dry=ap.parse_args().dry))
