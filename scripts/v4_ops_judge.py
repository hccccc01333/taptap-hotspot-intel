"""V4 TapTap operations-acceptance judge CLI (proxy signal, not approval).

Two candidate delivery files are compared blind, in both positions, by two or
more distinct judge models.  Default is ``--demo`` with a deterministic stub
client (no network, no credentials).  ``--live`` requires a model credential
and uses the OpenCode Go inference endpoint; the judge system prompt is distinct
from the drafting prompt in business_event_pack.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from context.ops_judge import Candidate, judge_pair  # noqa: E402
from scripts.business_event_pack import _load_api_key, DEFAULT_GO_BASE  # noqa: E402

JUDGE_SYSTEM = (
    '你是 TapTap 社区运营的验收助理，负责比较两份交付哪份更适合社区运营阅读。'
    '只依据用户给出的材料，不补充外部知识，不因篇幅、标题或措辞花哨加分。'
    '按五个维度逐项给 1-5 分并各给一句基于材料的理由，最后只输出 winner 字段。'
)
DEFAULT_MODELS = ('hy4-flash-free', 'beam-free')


class DemoClient:
    """Deterministic offline stub; never contacts a model.

    It expresses a stable preference for one *identity* by picking that
    identity's current position, which is what a position-unbiased judge does.
    """

    def __init__(self, prefer: str = 'A') -> None:
        self.prefer = prefer.upper() if prefer.upper() in ('A', 'B') else 'tie'
        self._call_index: dict[str, int] = {}

    def complete(self, prompt: str, *, model: str, max_tokens: int,
                 event_id: str, session: str) -> dict[str, Any]:
        index = self._call_index.get(model, 0)
        self._call_index[model] = index + 1
        order = 'AB' if index % 2 == 0 else 'BA'  # calls are AB then BA per model
        if self.prefer == 'tie':
            winner = 'tie'
        else:
            # Pick the preferred identity's current position letter.
            winner = self.prefer if order == 'AB' else ('B' if self.prefer == 'A' else 'A')
        scores = {k: 4 for k in ('fact_support', 'unknown_disclosure',
                                 'risk_discipline', 'taptap_fit', 'data_honesty')}
        return {'content': json.dumps({
            'scores': scores,
            'reasons': {winner.lower(): '离线演示判定（非真实模型输出）'},
            'winner': winner,
        }, ensure_ascii=False)}


class GoJudgeClient:
    """Minimal OpenCode Go chat client with a judge-specific system prompt."""

    def __init__(self, *, api_key: str | None = None,
                 base_url: str = DEFAULT_GO_BASE, timeout: float = 180.0) -> None:
        self.api_key = api_key or _load_api_key()
        self.base_url = base_url.rstrip('/')
        self.timeout = timeout

    def complete(self, prompt: str, *, model: str, max_tokens: int,
                 event_id: str, session: str) -> dict[str, Any]:
        import requests
        if not self.api_key:
            raise RuntimeError('缺少模型凭证：设置 OPENCODE_API_KEY 或 OpenCode auth.json')
        response = requests.post(
            self.base_url + '/chat/completions',
            headers={'Authorization': 'Bearer ' + self.api_key,
                     'Content-Type': 'application/json',
                     'User-Agent': 'taptap-intel-ops-judge/0.1',
                     'x-opencode-session': session},
            json={'model': model,
                  'messages': [
                      {'role': 'system', 'content': JUDGE_SYSTEM},
                      {'role': 'user', 'content': prompt},
                  ],
                  'max_tokens': max_tokens, 'temperature': 0.1},
            timeout=self.timeout)
        if response.status_code != 200:
            raise RuntimeError(f'评审接口 HTTP {response.status_code}: {response.text[:200]}')
        data = response.json()
        content = (((data.get('choices') or [{}])[0].get('message') or {})
                   .get('content') or '')
        if not str(content).strip():
            raise RuntimeError('评审模型未返回 content')
        return {'content': content, 'usage': data.get('usage') or {},
                'model': data.get('model') or model}


def load_candidate(path: Path, candidate_id: str, generator_model: str) -> Candidate:
    data = json.loads(path.read_text(encoding='utf-8'))
    intel = data.get('intelligence') or {}
    parts = [str(data.get('event', {}).get('title', '')),
             str(intel.get('one_line', '')), str(intel.get('summary', '')),
             str(intel.get('why_taptap', ''))]
    facts = intel.get('facts') or []
    for fact in facts[:20]:
        if isinstance(fact, dict):
            parts.append(str(fact.get('text', '')))
        else:
            parts.append(str(fact))
    metrics = {
        'fact_count': len(facts),
        'unknown_count': len(intel.get('unknowns') or []),
        'types_present': [key for key in ('intelligence', 'material', 'idea')
                          if data.get(key)],
        'schema': data.get('schema'),
    }
    return Candidate(candidate_id, generator_model, '\n'.join(parts), metrics)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='TapTap 运营验收 LLM 代理评审（双向/等长/多模型）')
    parser.add_argument('--a', required=True, help='候选 A 的 delivery.json 路径')
    parser.add_argument('--b', required=True, help='候选 B 的 delivery.json 路径')
    parser.add_argument('--a-generator', default='hy4-flash-free')
    parser.add_argument('--b-generator', default='beam-free')
    parser.add_argument('--models', default=','.join(DEFAULT_MODELS),
                        help='评审模型（逗号分隔，至少两个，且与生成模型不同）')
    parser.add_argument('--out', default=None, help='报告输出路径（不写则只打印）')
    parser.add_argument('--live', action='store_true',
                        help='调用真实模型；默认离线演示桩，不联网')
    parser.add_argument('--demo-prefer', default='A', choices=['A', 'B', 'tie'])
    args = parser.parse_args(argv)

    models = [item.strip() for item in args.models.split(',') if item.strip()]
    a = load_candidate(Path(args.a), 'A', args.a_generator)
    b = load_candidate(Path(args.b), 'B', args.b_generator)
    client = GoJudgeClient() if args.live else DemoClient(args.demo_prefer)
    try:
        result = judge_pair(client, a, b, models=models)
    except (RuntimeError, ValueError) as exc:
        print(f'评审失败：{exc}')
        return 3
    result['mode'] = 'live' if args.live else 'demo_offline'
    result['boundary'] = ('代理信号：不是事实核验、人工批准、发布授权或生产晋升。'
                          '生产默认仍为 V3。')
    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(rendered + '\n', encoding='utf-8')
    print('decision:', result['decision'], '| agreement:', result['agreement_ratio'],
          '| valid judges:', result['valid_judges'])
    print('rejected:', result['rejected_judges'])
    if args.out:
        print('report:', out)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
