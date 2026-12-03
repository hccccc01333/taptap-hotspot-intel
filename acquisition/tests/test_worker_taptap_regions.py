"""TapTap moment 动态正文区域的真实浏览器回归测试。

只使用本地合成 HTML 与真实 ``PlaywrightDriver`` fixture 会话，不访问真实站点。
本机缺少 Node / Playwright / Edge 等资源时整组 skip，不用 FakeTransport 伪造通过。
"""
from __future__ import annotations

import base64
import tempfile
import unittest
from pathlib import Path

from acquisition import live_driver, model
from acquisition.policy import AdaptiveObservationPolicy

_REAL_BROWSER_OK, _REAL_BROWSER_REASON = live_driver.available()

BODY_TEXT = '本地合成 moment 正文：报名截止 2026年11月30日 23:59。'
BODY_DETAIL = '参与方式：完成合成任务后领取徽章。'
SIDEBAR_TEXT = '侧栏推荐：另一条合成 moment，不是当前正文。'
COMMENT_TEXT = '评论区噪声：这不是当前帖子的正文。'
SEMANTIC_TEXT = '通用 article 语义容器中的标题与附言。'

_IMAGE_URL = 'data:image/svg+xml;base64,' + base64.b64encode(
    b'<svg xmlns="http://www.w3.org/2000/svg" width="960" height="540">'
    b'<rect width="960" height="540" fill="#dbeafe"/></svg>'
).decode('ascii')
_POSTERS = ''.join(
    f'<figure class="poster"><img width="960" height="540" '
    f'alt="前置海报 {index}" src="{_IMAGE_URL}"></figure>'
    for index in range(6)
)
_BODY_MARKUP = f'<p>{BODY_TEXT}</p><p>{BODY_DETAIL}</p>'
_ASIDE_RECOMMENDATION = (
    '<aside class="moment-detail__recommendations">'
    f'<div class="tap-rich-content__wrapper"><p>{SIDEBAR_TEXT}</p></div>'
    '</aside>'
)
_DIV_RECOMMENDATION = (
    '<div class="moment-detail__recommendations">'
    f'<div class="tap-rich-content__wrapper"><p>{SIDEBAR_TEXT}</p></div>'
    '</div>'
)


def fixture_html(body_markup: str, recommendation_markup: str) -> str:
    """正文前放多张大图，并带一个同样含 rich-content class 的推荐侧栏。"""
    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>TapTap moment 正文本地合成场景</title>
<style>
 body{{margin:0;font-family:"Microsoft YaHei",sans-serif;color:#222}}
 .moment-detail__gallery{{display:grid;gap:12px;padding:12px}}
 figure{{margin:0}} img{{display:block;max-width:100%;height:auto}}
 .moment-detail__main,.moment-detail__recommendations{{max-width:900px;padding:24px}}
 .tap-rich-content__wrapper p{{line-height:1.8}}
</style></head><body>
<div class="moment-detail">
  <div class="moment-detail__gallery">{_POSTERS}</div>
  <div class="moment-detail__main">{body_markup}</div>
  {recommendation_markup}
</div>
</body></html>"""


def moment_goal() -> model.ResearchGoal:
    objective = model.Objective(
        objective_id='deadline',
        question='确认合成 moment 正文中的报名截止日期',
        answer_kind='date',
        region_hints=('article_body',),
    )
    return model.ResearchGoal(
        task_id='taptap_region_fixture',
        question=objective.question,
        objectives=(objective,),
        allowed_hosts=('www.taptap.cn',),
    )


@unittest.skipUnless(_REAL_BROWSER_OK, f'真实浏览器资源不可用: {_REAL_BROWSER_REASON}')
class TapTapRegionBrowserTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix='acq-taptap-region-')
        self.addCleanup(self._tmp.cleanup)
        self.artifact_dir = Path(self._tmp.name)

    def _driver(self, html: str) -> live_driver.PlaywrightDriver:
        driver = live_driver.PlaywrightDriver(
            fixture_html=html,
            artifact_dir=self.artifact_dir,
            timeout=90,
        )
        self.addCleanup(lambda: driver.close())
        return driver

    def _assert_body_located_and_extracted(self, html: str, *, extra_text: str = '') -> None:
        goal = moment_goal()
        driver = self._driver(html)
        view = driver.open(goal)

        self.assertEqual(driver.backend, 'playwright')
        self.assertIs(driver.launch_info.get('fixture_mode'), True)
        self.assertTrue(any(region.role == 'poster' for region in view.regions),
                        '合成页面应先产生 poster 候选，覆盖真实页面的优先级问题')
        bodies = [region for region in view.regions if region.role == 'article_body']
        self.assertEqual(len(bodies), 1, f'应只有一个正文区域: {view.roles()}')
        body = bodies[0]
        self.assertIn(BODY_TEXT, body.text)
        self.assertNotIn(SIDEBAR_TEXT, body.text,
                         '推荐侧栏不得因为复用 rich-content class 被当作正文')
        self.assertNotIn(COMMENT_TEXT, body.text,
                         '评论区域不得因为复用 rich-content class 被当作正文')
        if extra_text:
            self.assertIn(extra_text, body.text,
                          '通用语义标签仍应优先于其内部的 TapTap 动态容器')

        located = driver.locate(view, goal)
        self.assertEqual(located.candidates[0], body.region_id,
                         'article_body 先验应把正文排在大量 poster 之前')
        state = model.PolicyState(goal=goal, budgets=model.Budget(),
                                  page_version=view.page_version)
        action = AdaptiveObservationPolicy().next_action(goal, view, state)
        self.assertEqual((action.kind, action.region_id, action.method),
                         ('extract', body.region_id, 'dom'),
                         'adaptive 应首先低成本提取正文，而不是先处理 poster')

        extracted = driver.extract(view, body, 'dom')
        self.assertEqual(extracted.extraction, 'dom')
        self.assertIn(BODY_TEXT, extracted.text)
        self.assertIn(BODY_DETAIL, extracted.text)
        self.assertNotIn('前置海报', extracted.text)
        self.assertNotIn(SIDEBAR_TEXT, extracted.text)
        self.assertNotIn(COMMENT_TEXT, extracted.text)
        self.assertEqual(driver.session_launches, 1)

    def test_nested_taptap_containers_are_article_body(self):
        body = (
            '<div class="moment-detail__main-inner">'
            f'<div class="tap-rich-content__wrapper">{_BODY_MARKUP}</div>'
            '</div>'
        )
        self._assert_body_located_and_extracted(
            fixture_html(body, _ASIDE_RECOMMENDATION))

    def test_standalone_rich_content_wrapper_ignores_div_recommendations(self):
        body = f'<div class="tap-rich-content__wrapper">{_BODY_MARKUP}</div>'
        self._assert_body_located_and_extracted(
            fixture_html(body, _DIV_RECOMMENDATION))

    def test_comment_rich_content_before_body_is_not_article_body(self):
        body = (
            '<section class="comments">'
            f'<div class="tap-rich-content__wrapper"><p>{COMMENT_TEXT}</p></div>'
            '</section>'
            f'<div class="tap-rich-content__wrapper">{_BODY_MARKUP}</div>'
        )
        self._assert_body_located_and_extracted(
            fixture_html(body, _ASIDE_RECOMMENDATION))

    def test_aria_recommendation_ancestor_is_not_article_body(self):
        recommendation = (
            '<div aria-label="推荐内容">'
            f'<div class="tap-rich-content__wrapper"><p>{SIDEBAR_TEXT}</p></div>'
            '</div>'
        )
        body = f'<div class="tap-rich-content__wrapper">{_BODY_MARKUP}</div>'
        self._assert_body_located_and_extracted(fixture_html(body, recommendation))

    def test_generic_article_remains_preferred_over_nested_taptap_container(self):
        body = (
            '<article id="semantic-moment">'
            f'<h2>{SEMANTIC_TEXT}</h2>'
            '<div class="moment-detail__main-inner">'
            f'<div class="tap-rich-content__wrapper">{_BODY_MARKUP}</div>'
            '</div>'
            '<section class="comments">'
            f'<div class="tap-rich-content__wrapper"><p>{COMMENT_TEXT}</p></div>'
            '</section>'
            '</article>'
        )
        self._assert_body_located_and_extracted(
            fixture_html(body, _ASIDE_RECOMMENDATION),
            extra_text=SEMANTIC_TEXT,
        )


if __name__ == '__main__':
    unittest.main()
