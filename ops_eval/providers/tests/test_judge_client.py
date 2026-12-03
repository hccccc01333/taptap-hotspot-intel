import unittest
from types import SimpleNamespace

from ops_eval.providers.judge_client import JudgeCallError, OpenCodeJudgeClient


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = str(payload)[:300]

    def json(self):
        return self._payload


class JudgeClientTests(unittest.TestCase):
    def client(self, payload, status=200):
        posted = {}

        def post(url, **kwargs):
            posted['url'] = url
            posted['kwargs'] = kwargs
            return _Resp(payload, status)

        return OpenCodeJudgeClient(api_key='dummy', http_post=post), posted

    def test_prompt_sent_verbatim_without_hardcoded_system_role(self):
        c, p = self.client({'choices': [{'message': {'content': 'OK'}}]})
        c.complete('裁判提示词', model='beam-free', max_tokens=64,
                   event_id='e', session='s')
        messages = p['kwargs']['json']['messages']
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]['role'], 'user')
        self.assertEqual(messages[0]['content'], '裁判提示词')

    def test_zero_cost_enforced(self):
        c, _ = self.client({'choices': [{'message': {'content': 'OK'}}],
                            'usage': {'cost': 0}})
        out = c.complete('x', model='beam-free', max_tokens=8, event_id='e', session='s')
        self.assertEqual(out['content'], 'OK')

    def test_nonzero_cost_refused(self):
        c, _ = self.client({'choices': [{'message': {'content': 'OK'}}],
                            'usage': {'cost': 0.01}})
        with self.assertRaises(JudgeCallError):
            c.complete('x', model='paid', max_tokens=8, event_id='e', session='s')

    def test_empty_content_is_explicit_failure(self):
        c, _ = self.client({'choices': [{'message': {'reasoning': 'x' * 100},
                                         'finish_reason': 'length'}]})
        with self.assertRaises(JudgeCallError) as ctx:
            c.complete('x', model='hy4-flash-free', max_tokens=8,
                       event_id='e', session='s', retries=1)
        self.assertIn('length', str(ctx.exception))

    def test_http_error(self):
        c, _ = self.client({'error': 'x'}, status=401)
        with self.assertRaises(JudgeCallError):
            c.complete('x', model='beam-free', max_tokens=8, event_id='e', session='s', retries=1)

    def test_permanent_403_fails_fast_without_retry(self):
        calls = []

        def post(url, **kwargs):
            calls.append(url)
            return _Resp({'error': 'RegionError'}, status=403)

        c = OpenCodeJudgeClient(api_key='dummy', http_post=post)
        with self.assertRaises(JudgeCallError):
            c.complete('x', model='beam-free', max_tokens=8,
                       event_id='e', session='s', retries=3)
        self.assertEqual(len(calls), 1, '地域/鉴权类错误不得重试')


if __name__ == '__main__':
    unittest.main()
