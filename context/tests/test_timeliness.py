"""时效性补查决策的离线测试（不联网、不调模型、不审批）。"""
import unittest

from context.timeliness import MIN_OVERLAP, canonical_url, recheck_event

URL = 'https://www.taptap.cn/moment/123'
OLD_VERSION = 'sha256:' + 'a' * 64
NEW_VERSION = 'sha256:' + 'b' * 64


def stored(*, facts=None, version=OLD_VERSION, url=URL):
    return {'event_id': 'evt', 'source_url': url, 'page_version': version,
            'facts': facts if facts is not None else [
                {'fact_id': 'fact_old', 'text': '活动时间是11月5日',
                 'quote': '活动将于2026年11月5日正式开启，敬请期待后续公告',
                 'status': 'active'}]}


def observed(*, version=NEW_VERSION, body='活动将于2026年11月5日正式开启，敬请期待后续公告',
             facts=None, executed=True, url=URL, captures=None):
    return {'event_id': 'evt', 'source_url': url, 'page_version': version,
            'article': {'body': body, 'url': url},
            'facts': facts if facts is not None else [],
            'captures': captures if captures is not None else [
                {'capture_id': 'cap_1', 'page_version': version}],
            'run': {'executed': executed, 'error': '', 'failure_stage': ''}}


class TimelinessTests(unittest.TestCase):
    def test_canonical_url_ignores_query_fragment_trailing_slash_and_default_port(self):
        self.assertEqual(canonical_url('HTTPS://WWW.TAPTAP.CN:443/moment/123/?x=1#top'), URL)
        self.assertEqual(canonical_url('not a url'), '')

    def test_same_page_version_is_no_change_without_side_effects(self):
        report = recheck_event(stored=stored(), observed=observed(version=OLD_VERSION))
        self.assertEqual(report['status'], 'no_change')
        self.assertEqual(report['decision']['action'], 'none')

    def test_failed_or_missing_run_never_produces_replacement(self):
        report = recheck_event(stored=stored(), observed=observed(executed=False, facts=[
            {'text': '活动时间是11月5日', 'quote': '活动将于2026年11月5日正式开启，敬请期待后续公告',
             'region': 'article_body'}]))
        self.assertEqual(report['status'], 'recheck_failed')
        self.assertEqual(report['decision']['action'], 'record_failure')
        self.assertEqual(report['facts'], [])

    def test_binding_mismatch_is_rejected(self):
        report = recheck_event(stored=stored(), observed=observed(url='https://www.taptap.cn/moment/999'))
        self.assertEqual(report['decision']['reason'], 'event_or_url_binding_mismatch')
        report = recheck_event(stored=stored(), observed=observed(version='sha256:short'))
        self.assertEqual(report['decision']['reason'], 'invalid_observed_page_version')

    def test_new_version_with_intact_quote_still_refreshes_evidence(self):
        report = recheck_event(stored=stored(), observed=observed())
        self.assertEqual(report['status'], 'changed_facts_intact')
        self.assertEqual(report['summary']['intact'], 1)
        self.assertEqual(report['decision']['action'], 'ingest_and_refresh')
        self.assertTrue(report['decision']['requires_human_review'])

    def test_missing_quote_gets_traceable_candidate_from_article_body(self):
        new_body = '活动延期。新的说明是活动将于2026年11月5日正式开启，详情见后续公告。'
        report = recheck_event(stored=stored(), observed=observed(
            body=new_body,
            facts=[{'text': '延期后的活动时间',
                    'quote': '活动将于2026年11月5日正式开启，详情见后续公告',
                    'region': 'article_body'}]))
        self.assertEqual(report['status'], 'changed_with_replacement_candidates')
        self.assertEqual(report['summary']['missing'], 1)
        candidate = report['facts'][0]['replacement_candidates'][0]
        self.assertGreaterEqual(candidate['overlap_chars'], MIN_OVERLAP)
        self.assertTrue(candidate['verbatim_in_new_body'])
        self.assertFalse(candidate['verified'])
        self.assertEqual(candidate['relation'], 'candidate_requires_human_confirmation')
        self.assertEqual(candidate['page_version'], NEW_VERSION)
        self.assertEqual(candidate['capture_ids'], ['cap_1'])

    def test_comment_region_and_short_quotes_are_never_replacements(self):
        body = '活动延期。' + '新的说明是活动将于2026年11月5日正式开启，详情见后续公告。'
        report = recheck_event(stored=stored(), observed=observed(
            body=body,
            facts=[{'text': '评论区的说法',
                    'quote': '活动将于2026年11月5日正式开启，详情见后续公告',
                    'region': 'comment'}]))
        self.assertEqual(report['status'], 'changed_stale_only')
        self.assertEqual(report['facts'][0]['replacement_candidates'], [])
        short = recheck_event(stored=stored(facts=[
            {'fact_id': 'fact_short', 'text': '名字', 'quote': '饥困荒野', 'status': 'active'}]),
            observed=observed(body='饥困荒野与新的公告正文', facts=[
                {'text': '名字', 'quote': '饥困荒野与新的公告正文', 'region': 'article_body'}]))
        self.assertEqual(short['facts'][0]['replacement_candidates'], [])

    def test_no_stored_version_requests_ingest_only(self):
        report = recheck_event(stored=None, observed=observed())
        self.assertEqual(report['status'], 'no_stored_version')
        self.assertEqual(report['decision']['action'], 'ingest_only')
        self.assertTrue(report['decision']['publication_not_authorized'])


if __name__ == '__main__':
    unittest.main()
