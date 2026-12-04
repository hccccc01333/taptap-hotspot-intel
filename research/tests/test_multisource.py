"""research.multisource 测试：句面印证、host 规则、归一化与冲突候选。

所有用例只使用构造数据，不联网、不调用模型。
"""
from __future__ import annotations

import json
import tempfile
import unittest

from research.multisource import (
    CONFLICT_NOTE,
    MultisourceError,
    compress_whitespace,
    extract_host,
    extract_sentences,
    merge_sources,
    normalize_source,
    normalize_url,
    render_report,
    sentence_key,
    write_merge,
)


def src(url: str, body: str, *, title: str = '测试来源', published_at: str = '',
        memory=None, source_id=None) -> dict:
    record = {'url': url, 'title': title, 'body': body,
              'published_at': published_at}
    if memory is not None:
        record['memory'] = memory
    if source_id is not None:
        record['source_id'] = source_id
    return record


class NormalizationTests(unittest.TestCase):
    def test_url_strips_query_fragment_and_www(self) -> None:
        self.assertEqual(
            normalize_url('HTTPS://WWW.Example.COM:443/a/b?utm=1&x=2#frag'),
            'https://example.com/a/b')
        self.assertEqual(normalize_url('http://example.com:80'),
                         'http://example.com/')
        self.assertEqual(normalize_url('https://example.com:8443/x?q=1'),
                         'https://example.com:8443/x')

    def test_host_extraction(self) -> None:
        self.assertEqual(extract_host('https://www.example.com/a'), 'example.com')
        self.assertEqual(extract_host('https://news.example.com/a'), 'news.example.com')

    def test_url_without_host_or_scheme_rejected(self) -> None:
        for value in ('', '   ', 'example.com/a', 'ftp://example.com/a'):
            with self.assertRaises(MultisourceError):
                normalize_url(value)

    def test_whitespace_compression(self) -> None:
        self.assertEqual(compress_whitespace('  a\n\t b　 c  '), 'a b c')

    def test_sentence_key_fullwidth_whitespace_punctuation(self) -> None:
        left = '《测试》ＡＢＣ公司与项目将于２０２６年１２月１０日上线！'
        right = '《测试》 ABC 公司与项目将于 2026 年 12 月 10 日上线!'
        self.assertEqual(sentence_key(left), sentence_key(right))
        # 句面键只用于匹配，不改原文；大小写仍视为不同。
        self.assertNotEqual(sentence_key('ABC 活动'), sentence_key('abc 活动'))

    def test_evidence_shape_and_memory(self) -> None:
        evidence = {
            'event': {'event_id': 'evt_1', 'url': 'https://a.example.com/x',
                      'title': '事件标题',
                      'published_at': '2026-12-01T08:00:00+08:00'},
            'article': {'url': 'https://a.example.com/x?utm=1#top',
                        'title': '文章标题',
                        'body': '第一行正文足够长。\n第二行正文也足够长！'},
            'acquisition': {'schema': 'x'},
        }
        source = normalize_source(evidence)
        self.assertEqual(source.url, 'https://a.example.com/x')
        self.assertEqual(source.host, 'a.example.com')
        self.assertEqual(source.title, '文章标题')
        self.assertEqual(source.published_at, '2026-12-01T08:00:00+08:00')
        self.assertEqual(source.memory, {'event_id': 'evt_1'})
        self.assertEqual(source.body, '第一行正文足够长。 第二行正文也足够长！')
        self.assertEqual(source.raw_body,
                         '第一行正文足够长。\n第二行正文也足够长！')

    def test_missing_body_rejected(self) -> None:
        with self.assertRaises(MultisourceError):
            normalize_source({'url': 'https://a.example.com/x', 'body': '   '})
        with self.assertRaises(MultisourceError):
            normalize_source({'url': '', 'body': '足够长的正文内容。'})

    def test_published_at_optional_and_article_fallback(self) -> None:
        evidence = {
            'event': {'event_id': 'evt_2'},
            'article': {'url': 'https://a.example.com/x', 'title': '标题',
                        'body': '这是足够长的正文内容。',
                        'published_at': '2026-12-02T08:00:00+08:00'},
        }
        self.assertEqual(normalize_source(evidence).published_at,
                         '2026-12-02T08:00:00+08:00')
        flat = normalize_source({'url': 'https://b.example.com/y',
                                 'body': '这是足够长的正文内容。',
                                 'published_at': None})
        self.assertEqual(flat.published_at, '')


class SentenceTests(unittest.TestCase):
    def test_split_on_chinese_punctuation_and_newline(self) -> None:
        sentences = extract_sentences(
            '短句。\n这是一个足够长的完整句子，用于分句测试！'
            '另一个句子也足够长？最后一句没有标点但足够长')
        self.assertEqual(len(sentences), 3)
        self.assertTrue(sentences[0].startswith('这是'))
        self.assertTrue(sentences[0].endswith('！'))
        self.assertTrue(sentences[1].endswith('？'))
        self.assertEqual(sentences[2], '最后一句没有标点但足够长')

    def test_min_chars_filter(self) -> None:
        self.assertEqual(extract_sentences('太短。', min_chars=10), ())
        self.assertEqual(extract_sentences('这是一个超过十个字符的句子。',
                                           min_chars=10),
                         ('这是一个超过十个字符的句子。',))

    def test_same_source_duplicate_kept_once(self) -> None:
        text = '同一句在正文里出现两次。\n同一句在正文里出现两次。'
        self.assertEqual(extract_sentences(text),
                         ('同一句在正文里出现两次。',))


class CorroborationTests(unittest.TestCase):
    def test_two_hosts_same_sentence_is_corroborated(self) -> None:
        text = '活动将于2026年12月10日正式开启，敬请期待。'
        merge = merge_sources([
            src('https://a.example.com/news/1', text),
            src('https://b.example.com/news/2', text),
        ])
        coverage = merge['coverage']
        self.assertEqual(coverage['source_count'], 2)
        self.assertEqual(coverage['host_count'], 2)
        self.assertEqual(coverage['sentence_count'], 1)
        self.assertEqual(coverage['corroborated_count'], 1)
        self.assertEqual(coverage['single_source_count'], 0)
        item = merge['corroborated'][0]
        self.assertEqual(item['host_count'], 2)
        self.assertEqual(item['match'], 'exact')
        self.assertEqual({source['host'] for source in item['sources']},
                         {'a.example.com', 'b.example.com'})
        self.assertEqual(item['sources'][0]['sentence_id'], 'source_1:s001')
        self.assertIn('fingerprint', merge)
        self.assertTrue(merge['fingerprint'].startswith('sha256:'))

    def test_same_host_does_not_corroborate(self) -> None:
        text = '活动将于2026年12月10日正式开启，敬请期待。'
        merge = merge_sources([
            src('https://news.example.com/a', text),
            src('https://www.news.example.com/b', text),
        ])
        coverage = merge['coverage']
        self.assertEqual(coverage['host_count'], 1)
        self.assertEqual(coverage['corroborated_count'], 0)
        self.assertEqual(coverage['single_source_count'], 1)
        self.assertEqual(coverage['same_host_only_count'], 1)
        self.assertEqual(merge['corroborated'], [])
        self.assertEqual(merge['single_source'][0]['host_count'], 1)

    def test_normalized_sentence_is_corroborated(self) -> None:
        merge = merge_sources([
            src('https://a.example.com/1',
                '《测试》ＡＢＣ公司与项目将于２０２６年１２月１０日上线！'),
            src('https://b.example.com/2',
                '《测试》 ABC 公司与项目将于 2026 年 12 月 10 日上线!'),
        ])
        self.assertEqual(merge['coverage']['corroborated_count'], 1)
        self.assertEqual(merge['corroborated'][0]['match'], 'normalized')

    def test_single_source_sentences_are_listed(self) -> None:
        merge = merge_sources([
            src('https://a.example.com/1', '第一句只出现在甲来源。'),
            src('https://b.example.com/2', '第二句只出现在乙来源。'),
        ])
        coverage = merge['coverage']
        self.assertEqual(coverage['corroborated_count'], 0)
        self.assertEqual(coverage['single_source_count'], 2)
        self.assertEqual(coverage['same_host_only_count'], 0)
        self.assertEqual({item['text'] for item in merge['single_source']},
                         {'第一句只出现在甲来源。', '第二句只出现在乙来源。'})

    def test_three_hosts_report_all_sources(self) -> None:
        text = '同一句面出现在三个不同来源，用于检查来源列表。'
        merge = merge_sources([
            src('https://a.example.com/1', text),
            src('https://b.example.com/2', text),
            src('https://c.example.com/3', text),
        ])
        item = merge['corroborated'][0]
        self.assertEqual(item['host_count'], 3)
        self.assertEqual(item['source_count'], 3)
        self.assertEqual(len(item['sources']), 3)


class ConflictTests(unittest.TestCase):
    def test_different_date_is_conflict_candidate(self) -> None:
        merge = merge_sources([
            src('https://a.example.com/1', '活动将于2026年12月10日开启报名。'),
            src('https://b.example.com/2', '活动将于2026年12月20日开启报名。'),
        ])
        self.assertEqual(merge['coverage']['conflict_candidate_count'], 1)
        item = merge['conflict_candidates'][0]
        self.assertEqual(item['kind'], 'date')
        self.assertEqual(item['source_count'], 2)
        dates = {date for value in item['values'] for date in value['dates']}
        self.assertEqual(dates, {'2026年12月10日', '2026年12月20日'})
        for value in item['values']:
            self.assertTrue(value['sources'])
            self.assertTrue(value['sources'][0]['text'])
            self.assertTrue(value['sources'][0]['url'])
        self.assertEqual(item['note'], CONFLICT_NOTE)
        self.assertIn('不是事实判断', item['note'])
        # 句式不同但日期不同，仍不是印证。
        self.assertEqual(merge['coverage']['corroborated_count'], 0)

    def test_different_number_is_conflict_candidate(self) -> None:
        merge = merge_sources([
            src('https://a.example.com/1', '本次更新补偿合成玉300。'),
            src('https://b.example.com/2', '本次更新补偿合成玉500。'),
        ])
        item = merge['conflict_candidates'][0]
        self.assertEqual(item['kind'], 'number')
        numbers = {number for value in item['values'] for number in value['numbers']}
        self.assertEqual(numbers, {'300', '500'})

    def test_same_values_are_not_conflict(self) -> None:
        text = '活动将于2026年12月10日开启报名。'
        merge = merge_sources([
            src('https://a.example.com/1', text),
            src('https://b.example.com/2', text),
        ])
        self.assertEqual(merge['coverage']['conflict_candidate_count'], 0)
        self.assertEqual(merge['coverage']['corroborated_count'], 1)

    def test_different_skeleton_is_not_conflict(self) -> None:
        merge = merge_sources([
            src('https://a.example.com/1', '活动将于2026年12月10日开启报名。'),
            src('https://b.example.com/2', '活动将于2026年12月20日结束报名。'),
        ])
        self.assertEqual(merge['coverage']['conflict_candidate_count'], 0)

    def test_richer_value_set_is_not_conflict(self) -> None:
        merge = merge_sources([
            src('https://a.example.com/1',
                '活动时间为2026年12月10日至2026年12月31日。'),
            src('https://b.example.com/2', '活动时间为2026年12月10日。'),
        ])
        self.assertEqual(merge['coverage']['conflict_candidate_count'], 0)


class ErrorTests(unittest.TestCase):
    def test_empty_or_single_input_rejected(self) -> None:
        with self.assertRaises(MultisourceError):
            merge_sources([])
        with self.assertRaises(MultisourceError):
            merge_sources([src('https://a.example.com/1', '这是一个足够长的句子。')])

    def test_non_mapping_input_rejected(self) -> None:
        with self.assertRaises(MultisourceError):
            merge_sources(['不是来源', '不是来源'])

    def test_duplicate_source_id_rejected(self) -> None:
        with self.assertRaises(MultisourceError):
            merge_sources([
                src('https://a.example.com/1', '这是一个足够长的句子。',
                    source_id='same'),
                src('https://b.example.com/2', '这是另一个足够长的句子。',
                    source_id='same'),
            ])


class OutputTests(unittest.TestCase):
    def _merge(self) -> dict:
        return merge_sources([
            src('https://a.example.com/1',
                '活动将于2026年12月10日开启报名。\n甲来源独有的一句话。'),
            src('https://b.example.com/2',
                '活动将于2026年12月10日开启报名。\n乙来源独有的一句话。'),
        ])

    def test_report_contains_sections_and_caveats(self) -> None:
        report = render_report(self._merge())
        for token in ('覆盖统计', '跨来源印证', '单来源句面', '冲突候选',
                      '不是语义等价判断', '不宣称跨来源真相', '人工核对'):
            self.assertIn(token, report)
        self.assertIn('a.example.com', report)
        self.assertIn('活动将于2026年12月10日开启报名。', report)

    def test_merge_json_is_serializable(self) -> None:
        merge = self._merge()
        payload = json.loads(json.dumps(merge, ensure_ascii=False))
        self.assertEqual(payload['schema'],
                         'research-multisource-merge-v0.1')
        self.assertEqual(payload['coverage']['corroborated_count'], 1)
        self.assertEqual(payload['coverage']['single_source_count'], 2)
        self.assertEqual(
            payload['coverage']['corroborated_count']
            + payload['coverage']['single_source_count'],
            payload['coverage']['sentence_count'])

    def test_write_merge_outputs_two_files(self) -> None:
        merge = self._merge()
        with tempfile.TemporaryDirectory() as tmp:
            merge_path, report_path = write_merge(merge, tmp)
            self.assertTrue(merge_path.is_file())
            self.assertTrue(report_path.is_file())
            self.assertEqual(merge_path.name, 'merge.json')
            self.assertEqual(report_path.name, 'report.md')
            loaded = json.loads(merge_path.read_text(encoding='utf-8'))
            self.assertEqual(loaded['fingerprint'], merge['fingerprint'])
            self.assertIn('# 多来源事件合并报告',
                          report_path.read_text(encoding='utf-8'))

    def test_same_input_same_output(self) -> None:
        first = self._merge()
        second = self._merge()
        self.assertEqual(first, second)


if __name__ == '__main__':
    unittest.main()
