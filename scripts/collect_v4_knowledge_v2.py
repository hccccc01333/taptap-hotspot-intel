"""V4.25 KB07–KB10 官方公开页采集 + 知识单元生成（联网，手动运行）。

用途：补齐 KB07（热点传播）、KB08（增长创意与案例）、KB09（玩家需求与画像）、
KB10（品类与行业）四个知识包，并把同一批官方页面交给
``scripts/build_official_reference_library.py`` 生成结构参考库。

做四件事，正文只写 ``--out-dir``（``docs_local``，不入库）：

1. 用 DeepSeek Search 记录候选（默认执行，``--skip-discovery`` 可跳过）；
2. 用 DeepSeek Fetch 抓取**官方公开页**（``developer.taptap.cn`` / ``www.taptap.cn``），
   每页记录 URL、抓取时间、正文字符数与正文 SHA-256；抓不到就如实记失败；
3. 把人工撰写的「知识单元蓝图」与抓到的正文做绑定校验：
   每条蓝图必须自带若干 ``anchors``（正文中必须出现的短事实串），
   且单元文本与正文的最长连续重合不得超过 ``MAX_VERBATIM_RUN`` 字——
   这是「只学结构、不复制原文」的机械下限，不能替代人工语义复核；
4. 写出新 seed（``business_knowledge/seeds/taptap-v4.05.6-kb07-10.jsonl``）
   与采集审计（``collection.json``）。

设计约束：

- **不改旧 seed**：只写 ``--seed`` 指定的新文件，默认拒绝覆盖已存在的旧文件；
- **不编造**：抓取失败、锚点缺失、疑似照抄、条数不足都只会让对应单元被跳过并记录原因，
  不会生成「看起来对」的内容；
- ``--offline`` 复用 ``raw/`` 里既有证据重建产物（不联网、不计费），供复核与测试。

用法::

    python -X utf8 scripts/collect_v4_knowledge_v2.py --discover
    python -X utf8 scripts/collect_v4_knowledge_v2.py --offline
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from business_knowledge.schema import KnowledgeError, KnowledgeUnit, validate_units
from business_knowledge.store import save_units
from context.file_io import atomic_write_json, output_lock

TZ = timezone(timedelta(hours=8))
COLLECTION_SCHEMA = 'v4.25-kb07-10-collection-v0.1'
EVIDENCE_SCHEMA = 'provider-sample-v0.1'
DEFAULT_OUT = 'docs_local/evaluations/v4.25-kb07-10-20261204'
DEFAULT_SEED = 'business_knowledge/seeds/taptap-v4.05.6-kb07-10.jsonl'
OLD_SEED = 'business_knowledge/seeds/taptap-v4.05.1.jsonl'

#: 只登记这两个官方站点；子域/仿冒域一律拒绝（v4.05.2 已抓过仿冒域）。
ALLOWED_HOSTS = ('developer.taptap.cn', 'www.taptap.cn')
OFFICIAL_SOURCE_TYPES = ('official_document', 'official_skill', 'official_manifest')

REVIEW_DATE = '2026-12-04'
MAX_VERBATIM_RUN = 16
MIN_UNITS = 12
MIN_PER_KB = 3
MAX_PER_KB = 5
KB_TARGETS = ('KB07', 'KB08', 'KB09', 'KB10')
MAX_ANCHOR_CHARS = 40

#: 发现候选用的查询（真实网络调用，结果落盘为 discovery/*.json）。
DISCOVERY_QUERIES = (
    'TapTap 官方信息 触达 玩家 运营技巧 developer',
    'TapTap 社区 话题 活动 热点 运营 官方 文档',
    'TapTap 增长 活动 创意 案例 官方 developer 运营',
    'TapTap 玩家 评价 评分 规则 官方 说明',
    'TapTap 用户 画像 数据 报告 官方',
    'TapTap 游戏 品类 分类 标签 官方 页面',
    'TapTap 行业 报告 品类 趋势 官方',
    'TapTap 移动游戏行业白皮书 官方 品类 数据 发布',
)

#: 官方页面登记表。``page_shape`` 供结构库派生结构说明，不含正文。
SOURCES: tuple[dict[str, Any], ...] = (
    {
        'key': 'doc-info-dissemination',
        'url': 'https://developer.taptap.cn/docs/store/operation/advanced-guide/op-skills/information-dissemination/',
        'title': '如何让官方信息更好地触达到玩家｜TapTap 开发者文档',
        'source_type': 'official_document',
        'library_source_type': 'official_guideline',
        'page_shape': '开发者文档：目标陈述 + 编号小节 + 后台路径',
        'source_account': 'TapTap 开发者中心（developer.taptap.cn）',
        'kbs': ('KB07',),
    },
    {
        'key': 'doc-community-stages',
        'url': 'https://developer.taptap.cn/docs/store/operation/advanced-guide/community/stages/',
        'title': '区分运营阶段，解决宣发难点｜TapTap 开发者文档',
        'source_type': 'official_document',
        'library_source_type': 'official_guideline',
        'page_shape': '开发者文档：四个运营阶段 + 事项/说明两列表格',
        'source_account': 'TapTap 开发者中心（developer.taptap.cn）',
        'kbs': ('KB07',),
    },
    {
        'key': 'doc-community-advanced',
        'url': 'https://developer.taptap.cn/docs/store/operation/advanced-guide/community/advanced/',
        'title': '挑战进阶操作，玩转社区运营｜TapTap 开发者文档',
        'source_type': 'official_document',
        'library_source_type': 'official_guideline',
        'page_shape': '开发者文档：活动设计 + 玩家互动 + 舆情处置 + 阶段问题表',
        'source_account': 'TapTap 开发者中心（developer.taptap.cn）',
        'kbs': ('KB07', 'KB08'),
    },
    {
        'key': 'doc-community-features',
        'url': 'https://developer.taptap.cn/docs/store/operation/advanced-guide/community/features/',
        'title': '学习社区模块，掌握基本操作｜TapTap 开发者文档',
        'source_type': 'official_document',
        'library_source_type': 'official_guideline',
        'page_shape': '开发者文档：功能模块逐项讲解，模块内带操作位与使用建议',
        'source_account': 'TapTap 开发者中心（developer.taptap.cn）',
        'kbs': ('KB07',),
    },
    {
        'key': 'doc-op-suggestions',
        'url': 'https://developer.taptap.cn/docs/store/operation/advanced-guide/op-skills/suggestions/',
        'title': '如何在不同运营节点提高运营效率｜TapTap 开发者文档',
        'source_type': 'official_document',
        'library_source_type': 'official_guideline',
        'page_shape': '开发者文档：按运营节点分章，含数据表与后台路径',
        'source_account': 'TapTap 开发者中心（developer.taptap.cn）',
        'kbs': ('KB08',),
    },
    {
        'key': 'doc-in-game-events',
        'url': 'https://developer.taptap.cn/docs/store/operation/long-term/in-game-events/',
        'title': '如何更好运营游戏更新和游戏内活动｜TapTap 开发者文档',
        'source_type': 'official_document',
        'library_source_type': 'official_guideline',
        'page_shape': '开发者文档：概念说明 + 字段级填写指南 + 模板 + Q&A',
        'source_account': 'TapTap 开发者中心（developer.taptap.cn）',
        'kbs': ('KB08',),
    },
    {
        'key': 'doc-review-management',
        'url': 'https://developer.taptap.cn/docs/store/operation/advanced-guide/review/review-management/',
        'title': '如何运营游戏的评分评价｜TapTap 开发者文档',
        'source_type': 'official_document',
        'library_source_type': 'official_guideline',
        'page_shape': '开发者文档：编号策略小节 + 处理明细 + 申请须知',
        'source_account': 'TapTap 开发者中心（developer.taptap.cn）',
        'kbs': ('KB09',),
    },
    {
        'key': 'doc-review-astroturfers',
        'url': 'https://developer.taptap.cn/docs/store/operation/advanced-guide/review/astroturfers/',
        'title': 'TapTap 诱导好评定义及处理规则｜TapTap 开发者文档',
        'source_type': 'official_document',
        'library_source_type': 'official_guideline',
        'page_shape': '规则页：定义 + 违规类型清单 + 错误示范/合规做法对照表 + 处理流程 + 生效说明',
        'source_account': 'TapTap 开发者中心（developer.taptap.cn）',
        'kbs': ('KB09',),
    },
    {
        'key': 'doc-embedded-moments',
        'url': 'https://developer.taptap.cn/docs/sdk/embedded-moments/bestpractice/',
        'title': '内嵌动态最佳实践｜TapTap 开发者文档',
        'source_type': 'official_document',
        'library_source_type': 'official_guideline',
        'page_shape': '开发者文档：价值拆解 + 工具模块讲解 + 实战技巧',
        'source_account': 'TapTap 开发者中心（developer.taptap.cn）',
        'kbs': ('KB07',),
    },
    {
        'key': 'moment-whitepaper-2024',
        'url': 'https://www.taptap.cn/moment/616667162962038759',
        'title': '首本！《2024 TapTap 移动游戏行业白皮书》现已发布｜TapTap 开发者服务',
        'source_type': 'official_document',
        'library_source_type': 'official_article',
        'page_shape': '站内官方长帖：标题 + 结论要点列表 + 分区小节（行业/营销/运营/独游/服务）',
        'source_account': 'TapTap 开发者服务（www.taptap.cn 官方账号）',
        'kbs': ('KB09', 'KB10'),
    },
)

#: 只用于「尝试并记录」的候选页，即使抓取成功也不直接产出知识单元。
CANDIDATE_PROBES: tuple[dict[str, str], ...] = (
    {
        'key': 'operation-hub',
        'url': 'https://developer.taptap.cn/docs/store/operation/',
        'note': '开发者文档运营总览页；本轮仅用于发现与失败留痕，不直接产出单元。',
    },
)

#: 已否决的候选来源（不抓取或不采用），原因必须具体。
REJECTED_CANDIDATES: tuple[dict[str, str], ...] = (
    {
        'url': 'https://www.tpp315.com/moment/197745683095093946',
        'reason': '仿冒域：挂着 TapTap 公告标题的站群页面，非 taptap.cn 官方站点。',
    },
    {
        'url': 'https://www.taptap.cn/moment/15205438425400396',
        'reason': '站内个人动态（作者为普通用户），不是官方规则或官方文档。',
    },
    {
        'url': 'https://www.taptap.cn/moment/252836942280918424',
        'reason': '用户帖讨论标签功能，作者身份不可核验为官方，未采用。',
    },
    {
        'url': 'https://www.taptap.cn/moment/274232457853665892',
        'reason': 'TapTap 常见问题聚合页：正文可用但作者归属不可核验（同页混入用户评论），本轮不采用。',
    },
    {
        'url': 'https://developer.taptap.io/docs/zh-Hans/operations/manual/',
        'reason': 'TapTap 海外开发者站：与中国区运营口径未必一致，仅候选不采用。',
    },
    {
        'url': 'http://www.gamelook.com.cn/2024/12/560277/',
        'reason': '行业媒体对白皮书的二手转述，非官方页面。',
    },
    {
        'url': 'https://www.jiemian.com/article/12125098.html',
        'reason': '媒体编译的行业数据，不能替代官方白皮书页面。',
    },
    {
        'url': 'https://mp.weixin.qq.com/s?__biz=MzkzNDA5NzIxMA==&mid=2247599916&idx=4&sn=9377c416f6168e33d53d279247fcc615',
        'reason': '微信公众号文章：非官方站内页面，且带查询参数、链接不可长期复核。',
    },
)

#: 知识单元蓝图：mechanism/constraints 由人工据抓取正文压缩撰写，
#: ``anchors`` 是正文中必须出现的短事实串（只做事实绑定校验，不进入知识库）。
BLUEPRINTS: tuple[dict[str, Any], ...] = (
    # ------------------------------------------------------------------ KB07
    {
        'knowledge_id': 'TAP-SPREAD-001',
        'kb': 'KB07',
        'domain': '内容传播',
        'topic': '官方帖推送的频次与时窗',
        'applicable_stage': ('first_launch', 'long_term'),
        'business_goal': '在关键节点用最少次数触达关注玩家',
        'mechanism': (
            '官方把「官方帖推送」作为站内强感知的信息通道：推送进入玩家消息中心，靠红点提醒获得注意，'
            '入口在开发者后台的游戏运营-内容管理-官方帖消息推送。因为次数稀缺，推送要留给真正需要强提醒的'
            '节点（测试定档、上线、版本更新、重大活动），日常进展走普通官方帖即可。'
        ),
        'constraints': (
            '推送时间不得落在凌晨 1:00-7:00',
            '每个自然周最多推送 1 次，下个自然周重置',
            '定时发送只能选 5 分钟后、今明两天内的时刻',
            '定时推送一旦创建就不能改，发送前可以取消，取消不占用当周次数',
        ),
        'source_key': 'doc-info-dissemination',
        'anchors': ('官方帖消息推送', '不可为凌晨 1:00 - 7:00', '每个自然周最多可发送 1 次推送',
                    '5 分钟后的今、明两天内任意时刻', '不占用本周发送次数'),
        'notes': ('站内「官方帖推送」（内容管理入口）与 CLI 的 taptap-official-message-push'
                  '（面向关注用户的官方消息推送）是不同入口，本条只描述文档给出的时窗与次数限制。'),
    },
    {
        'knowledge_id': 'TAP-SPREAD-002',
        'kb': 'KB07',
        'domain': '内容传播',
        'topic': '按运营阶段安排宣发动作',
        'applicable_stage': ('reservation', 'testing', 'first_launch', 'long_term'),
        'business_goal': '让每个节点的社区内容赶在玩家关注之前就位',
        'mechanism': (
            '官方把社区宣发拆成四个阶段并给出配套动作：首次曝光期搭社区框架、发品宣帖、建玩家群；'
            '阶段测试期备测试公告、炸服/补偿公告、FAQ 与 bug 收集帖；上线期按公测前三天宣发、'
            '开服前三到四天放出基础攻略并预设舆情预案；版本更新期用推荐位配合社区活动承接攻略与创作需求。'
        ),
        'constraints': (
            '公测前 3 天被视为最佳宣发期，官方称首日进入论坛率可达 70%',
            '测试期需提前准备炸服、补偿与调试进度公告，不能等事故发生再写',
            '上线期需备好炸服、充值、恶性 bug、多平台差异的舆情预案',
            '四阶段是官方运营建议，不是平台强制流程，节点定义以最新文档为准',
        ),
        'source_key': 'doc-community-stages',
        'anchors': ('首次曝光', '阶段测试', '游戏上线', '版本更新',
                    '公测前 3 天是最佳的宣发期', '首日进入论坛率高达 70%',
                    '炸服公告、补偿公告、调试进度公告', '开服前 3-4 天'),
        'notes': '阶段划分与 v4.05.1 的 reservation/testing/first_launch/long_term 对应，但文档用的是运营叙述口径。',
    },
    {
        'knowledge_id': 'TAP-SPREAD-003',
        'kb': 'KB07',
        'domain': '内容传播',
        'topic': '突发舆情的响应窗口',
        'applicable_stage': ('first_launch', 'long_term'),
        'business_goal': '在舆情扩散前把官方立场送达玩家',
        'mechanism': (
            '官方把突发舆情处置收敛成两个动作：快，以及态度真诚、正面回应问题；并建议在状况发生后一小时内'
            '发布公告。文档用《弈剑行》做示例：开服炸服后第一时间说明原因并给补偿，次日遭黑客攻击后'
            '说明情况、承担玩家损失并全额退款，评分由 8.8 升到 9.4。'
        ),
        'constraints': (
            '「一小时内发布公告」是官方建议时限，不是平台可承诺的 SLA',
            '案例评分变化来自官方自述，未做第三方核验，不能当作通用增益',
            '删帖、禁言会通知玩家，处理不当可能引发舆情反弹，宜慎用',
            '先承认问题再给方案，回避或冷处理会放大负面传播',
        ),
        'source_key': 'doc-community-advanced',
        'anchors': ('一小时内发布公告', '态度真诚且正面回应问题', '弈剑行', '8.8', '9.4'),
        'notes': '案例评分数字是官方页面自述；本条只取「响应窗口 + 态度」这一层，不复制案例叙述。',
    },
    {
        'knowledge_id': 'TAP-SPREAD-004',
        'kb': 'KB07',
        'domain': '内容传播',
        'topic': '内嵌动态入口与关注分发',
        'applicable_stage': ('first_launch', 'long_term'),
        'business_goal': '把站内社区入口接进游戏内，放大官方内容触达',
        'mechanism': (
            '官方建议在游戏内放内嵌动态入口：入口红点与社区内「关注」红点同逻辑，玩家关注的账号发新内容'
            '即触发通知；官方内容包括关注流分发、运营位轮播、推荐位导航与索引块（可做图鉴/资料库），'
            '并按场景绘制入口落地到攻略、反馈或赛事页。'
        ),
        'constraints': (
            '红点分发依赖玩家主动关注，不是全量推送，未关注玩家不会收到提醒',
            '入口建议放在游戏内显眼位置，否则社区容易无人问津',
            '效果描述是官方最佳实践，未给出可复现的提升比例',
            '该页含截图 OCR 失败段落，采集证据不完整，细节需回原页核对',
        ),
        'source_key': 'doc-embedded-moments',
        'anchors': ('入口红点', '关注流', '运营位', '推荐位', '索引块', '内嵌动态'),
        'notes': '本页正文含图片 OCR 失败标记（[--- 第 N 部分 OCR 解析失败 ---]），已在 constraints 标注证据不完整。',
    },
    # ------------------------------------------------------------------ KB08
    {
        'knowledge_id': 'TAP-GROW-001',
        'kb': 'KB08',
        'domain': '用户增长',
        'topic': '社区活动参与方式与热度匹配',
        'applicable_stage': ('reservation', 'testing', 'first_launch', 'long_term'),
        'business_goal': '用匹配热度的活动形式换取参与率与内容沉淀',
        'mechanism': (
            '官方把社区活动参与方式分为回复、转发、发帖、视频与共创几类：回复与转发门槛低、参与率高，'
            '适合热度表现一般的游戏先攒互动；发帖与视频投稿门槛高、参与率低，更适合热度较高的游戏，'
            '长期看对社区内容沉淀价值更高。活动还要按预约、测试、开服、长尾各阶段分别设计题目。'
        ),
        'constraints': (
            '多平台截图转发活动容易造成论坛刷屏，应设子版块且不上首页，或用集合帖把分享收进评论区',
            '标题设计可借版本节点、奖品与玩法来抓注意力，但不得用奖励换评价',
            '发帖类活动需要较大奖品池，奖品与参与方式要匹配',
            '「门槛低参与率高」是官方经验表述，未给出可复现的转化数据',
        ),
        'source_key': 'doc-community-advanced',
        'anchors': ('回复类、转发类、发帖类、视频类、共创类', '游戏热度表现一般时比较适合',
                    '发帖、视频投稿活动门槛高参与率低', '截图转发'),
        'notes': '与 TAP-KOL-002（站外创作者激励）分工：本条只讲站内社区活动形式与热度匹配。',
    },
    {
        'knowledge_id': 'TAP-GROW-002',
        'kb': 'KB08',
        'domain': '用户增长',
        'topic': '流量高峰时段投放',
        'applicable_stage': ('first_launch', 'long_term'),
        'business_goal': '用同样预算换更多自然曝光',
        'mechanism': (
            '官方给出的经验是：同样的内容或等额流量包，放到站内高峰时段，自然曝光通常比平时更多；'
            '工作日高峰为 10:00-24:00，周末高峰为 10:00-次日 1:00。因此活动发布与流量包投放的时间点本身就是'
            '一个可优化的增长变量。'
        ),
        'constraints': (
            '时段是官方文档给出的经验区间，不是曝光量承诺',
            '未说明节假日、寒暑假与跨时区口径，需按实际数据校准',
            '投放仍受审核时效与资源位额度约束，抢时点不能替代素材质量',
        ),
        'source_key': 'doc-op-suggestions',
        'anchors': ('工作日流量高峰', '周末流量高峰', '10:00-24', '次日 1:00', '高峰'),
        'notes': '原文时段用全角冒号书写，本条统一为半角；时段边界以官方最新文档为准。',
    },
    {
        'knowledge_id': 'TAP-GROW-003',
        'kb': 'KB08',
        'domain': '用户增长',
        'topic': '包体体积与下载完成率',
        'applicable_stage': ('testing', 'first_launch'),
        'business_goal': '用更小的包体换更高的下载完成率',
        'mechanism': (
            '官方给出包体体积与下载完成率的对照：500-800MB 约 80.1%、800-1000MB 约 70.3%、'
            '1000-1200MB 约 63.2%、1200-1400MB 约 58.3%、1400-1600MB 约 54.2%、1600-1800MB 约 50.7%；'
            '体积越大完成率越低，因此首发前缩小包体被视为提升下载完成率的手段。'
        ),
        'constraints': (
            '数据是官方文档的区间统计，不是单个游戏的保证值',
            '只覆盖体积与完成率一个维度，未控制网络、机型与素材质量',
            '压缩包体需评估玩法完整性与后续更新成本，不能只看完成率',
        ),
        'source_key': 'doc-op-suggestions',
        'anchors': ('500-800', '80.10%', '1600-1800', '50.70%', '下载完成率'),
        'notes': '区间与百分比是官方页面原表数值，本条按区间重述，不含原表排版。',
    },
    {
        'knowledge_id': 'TAP-GROW-004',
        'kb': 'KB08',
        'domain': '用户增长',
        'topic': '首发福利打包与资源位',
        'applicable_stage': ('first_launch',),
        'business_goal': '把分散的首发福利合并成一个可曝光的入口',
        'mechanism': (
            '官方建议首发阶段把普发礼包、签到活动与社区活动组合成福利合集一起上线，把合集放到论坛版块的推荐位置顶，'
            '并为福利板块申请活动中心资源位，让同一批福利从论坛、推荐位与活动中心多个入口被看到。'
        ),
        'constraints': (
            '组合里的每个活动仍需各自过审，打包不替代审核',
            '推荐位置顶与活动中心资源位都有数量与审核限制，需提前排期',
            '福利一旦公布必须可兑现，补偿或缩水会直接转成口碑风险',
        ),
        'source_key': 'doc-op-suggestions',
        'anchors': ('普发礼包、签到活动、社区活动', '福利合集', '推荐位', '活动中心'),
        'notes': '与 TAP-LAUNCH-001（首发首页推荐扶持）互补：本条只讲站内福利打包与资源位组合。',
    },
    {
        'knowledge_id': 'TAP-GROW-005',
        'kb': 'KB08',
        'domain': '用户增长',
        'topic': '评分健康区间与推荐权重',
        'applicable_stage': ('testing', 'first_launch'),
        'business_goal': '把评分维护纳入增长动作而不是事后公关',
        'mechanism': (
            '官方文档把 7 分以上视为健康评分区间，并称评分越高，在首页推荐算法中的分发权重越高；'
            '因此测试与首发阶段的评分维护被列为运营重点，手段是及时处理舆情、日常社区维护与对长评的'
            '真人回复，而不是刷分。'
        ),
        'constraints': (
            '权重关系是官方文档表述，未给出系数，不能据此推算曝光量',
            '刷评分、刷榜零容忍，确认后可能全站限制露出甚至下架',
            '单条评价仅能投诉一次，投诉结果会以通知与界面状态展示',
            '「客服式」复制粘贴回复会削弱玩家认可，官方明确不推荐',
        ),
        'source_key': 'doc-op-suggestions',
        'anchors': ('7 分以上', '算法分发权重', '刷评分', '全站限制露出', '首页推荐'),
        'notes': '与 TAP-METRIC-002（聚合指标边界）不同：本条讲评分与推荐权重的关系，不涉及后台指标查询。',
    },
    # ------------------------------------------------------------------ KB09
    {
        'knowledge_id': 'TAP-PLAYER-001',
        'kb': 'KB09',
        'domain': '玩家洞察',
        'topic': '开发者身份评价投诉的响应与结果',
        'applicable_stage': ('testing', 'first_launch', 'long_term'),
        'business_goal': '在不删除真实差评的前提下处理违规评价',
        'mechanism': (
            '开发者可在开发者中心的评价处理与投诉入口，用开发者身份提交评价投诉；被投诉的评价会在 60 分钟内'
            '得到响应并展示处理结果。处理成立时内容从评价列表移除或折叠、不计入评分，并以站内信通知开发者；'
            '处理不成立则展示未处理状态。'
        ),
        'constraints': (
            '只有被移除或折叠的内容才不计入评分，投诉本身不改分',
            '处理结果有已处理/未处理两态，界面用绿勾与红叉区分',
            '投诉入口是治理通道，不能用来清除真实负面评价，诱导好评会被单独处罚',
            '后台路径与响应时限随产品迭代可能变化，引用前需回官方页核对',
        ),
        'source_key': 'doc-review-management',
        'anchors': ('60 分钟内得到响应', '评价处理和投诉', '不计入评分', '站内信通知', '绿色对勾'),
        'notes': '本条只写投诉通道与结果呈现；诱导好评的判定与处罚见 TAP-PLAYER-003/004。',
    },
    {
        'knowledge_id': 'TAP-PLAYER-002',
        'kb': 'KB09',
        'domain': '玩家洞察',
        'topic': '异常事件评价处理的申请门槛',
        'applicable_stage': ('first_launch', 'long_term'),
        'business_goal': '在被集中差评时把事故期评价与常态口碑分开',
        'mechanism': (
            '游戏被异常事件集中轰炸评价后，可走开发者中心的异常事件评价处理入口：先圈定受影响的评价时段、'
            '写清来龙去脉，审核人员 7 个工作日内逐条核对，把符合条件的那部分评价标记出来，使其不再计入评分。'
        ),
        'constraints': (
            '申请前 30 天内确有异常事件造成的评价轰炸，且事故处理完、风波平息',
            '往前 90 天内不能有刷好评或违规引导好评的记录',
            '冷却原则上为 30 天一次，特殊情形需与对应运营再评估',
            '标记只覆盖事件影响区间，不等于删除评价或改写口碑',
        ),
        'source_key': 'doc-review-management',
        'anchors': ('异常事件评价处理', '7 个工作日内', '最近 30 天内', '最近 90 天内', '30 天一次', '前因后果'),
        'notes': '申请条件与冷却期是官方页面口径；本条不承诺一定能通过审核。',
    },
    {
        'knowledge_id': 'TAP-PLAYER-003',
        'kb': 'KB09',
        'domain': '玩家洞察',
        'topic': '诱导好评的判定口径',
        'applicable_stage': ('testing', 'first_launch', 'long_term'),
        'business_goal': '避免用奖励换评价把真实口碑变成违规数据',
        'mechanism': (
            '平台把诱导好评定义为一切违规引导评价：直接要好评或五星、把礼包兑换码等任何收益与评价行为挂钩、'
            '设置尚未达到的评分里程碑奖励、以及先问满意度再只对正向用户展示评价入口，都属于违规；'
            '奖励无论前置后置、针对好评还是任意评价，一律算有奖评价。'
        ),
        'constraints': (
            '只有平台自己确认并发布的征集活动可例外，规则由平台主导',
            '开发者自行组织的「评价+奖励」活动，即便声称与平台合作，也按有奖评价处理',
            '干预手段包括游戏内弹窗、QQ 群、论坛与社交媒体公告',
            '判定看行为是否把收益与评价绑定，不看文案是否出现「好评」字样',
        ),
        'source_key': 'doc-review-astroturfers',
        'anchors': ('直球好评', '有奖评价', '有奖评分', '选择性引导（满意度预筛）',
                    '均属有奖评价，一律违规'),
        'notes': '规则更新自 2026-07-15 生效；本条只写判定口径，处置流程见 TAP-PLAYER-004。',
    },
    {
        'knowledge_id': 'TAP-PLAYER-004',
        'kb': 'KB09',
        'domain': '玩家洞察',
        'topic': '诱导好评的处置与评分回溯',
        'applicable_stage': ('first_launch', 'long_term'),
        'business_goal': '预判违规引导的后果，评估口碑修复成本',
        'mechanism': (
            '一旦违规引导被核实，平台会清掉引导期内产生的评价（好评差评都一样处理）并重算游戏评分；'
            '每周三在后台下发上周的违规通报，收到整改通知即表示该游戏的评价已被列入重点审核名单。'
        ),
        'constraints': (
            '重点审核名单本身不直接影响流量与分发，影响来自后续评级与处罚',
            '多次违规且拒不整改会按频次升级，包括降低流量、停止分发、详情页标注',
            '处罚通知通过开发者后台下发，需主动查看',
            '规则自 2026-07-15 生效，此前活动按原规则或新口径分别处理',
        ),
        'source_key': 'doc-review-astroturfers',
        'anchors': ('每周三', '重点审核名单', '回溯游戏评分', '降低流量，停止分发',
                    '2026 年 7 月 15 日生效'),
        'notes': '「名单不直接影响流量」与「多次违规升级处罚」是两件事，本条分开表述，避免混读。',
    },
    {
        'knowledge_id': 'TAP-PLAYER-005',
        'kb': 'KB09',
        'domain': '玩家洞察',
        'topic': '玩家口碑与付费偏好的公开基线',
        'applicable_stage': ('long_term',),
        'business_goal': '用公开基线判断口碑与付费假设是否离谱',
        'mechanism': (
            '平台白皮书给出的用户侧基线：2024 年站内游戏正面评价占 61%、负面占 29%；「氪」的讨论度在 2023 年'
            '冲到 27.64% 的峰值后仍处高位，「肝」长期在 5% 以上；付费主要受游戏内物品价值感驱动，'
            '80.9% 的受访者接受广告解锁，远高于付费解锁的 32.21%；公平性、操作性与付费被约半数玩家'
            '视为影响体验的关键。'
        ),
        'constraints': (
            '数据来自平台联合伽马数据的白皮书，样本为千份级玩家调研，不是全量统计',
            '口径为 2024 年，之后的变化需重新核对，不能当长期常数',
            '比例描述平台整体，不能外推为单个游戏的用户结构',
            '「讨论度」「偏好」是文本与问卷口径，不等于付费转化率',
        ),
        'source_key': 'moment-whitepaper-2024',
        'anchors': ('正面评价占 61%', '负面占 29%', '27.64%', '5% 以上', '80.9%', '32.21%',
                    '公平性、操作性和付费', '价值感'),
        'notes': '与 TAP-NEED-001..010（公开需求观察）不同：本条是平台自述的量化基线，不是需求归纳。',
    },
    # ------------------------------------------------------------------ KB10
    {
        'knowledge_id': 'TAP-CAT-001',
        'kb': 'KB10',
        'domain': '品类与行业',
        'topic': '品类新增结构与新增下载表现',
        'applicable_stage': ('unknown',),
        'business_goal': '判断哪些品类在站内还有新增空间',
        'mechanism': (
            '按平台白皮书，近三年新增产品数量最多的是角色扮演、策略与模拟三类，它们的新增下载同样靠前；'
            '射击与竞技的新增下载占比不到一成，白皮书归因于市场成熟、头部大 DAU 产品吃满玩家时长，'
            '新品不易抢到人，但准备充分的新品仍有突围案例。'
        ),
        'constraints': (
            '口径是近三年新增与新增下载，不等于存量份额或收入份额',
            '结论来自平台与伽马数据的联合报告，逐项方法未公开',
            '不能外推为其他渠道或全行业的品类结构',
            '「新品难突围」是概率描述，不构成对具体品类的否定',
        ),
        'source_key': 'moment-whitepaper-2024',
        'anchors': ('角色扮演、策略和模拟类游戏新增最多', '射击、竞技类游戏新增下载量占比不到 10%',
                    '大 DAU', '三角洲行动'),
        'notes': '白皮书正文与评论区混排，本条只采信正文小节；评论区用户质疑未采纳。',
    },
    {
        'knowledge_id': 'TAP-CAT-002',
        'kb': 'KB10',
        'domain': '品类与行业',
        'topic': '题材结构：二次元主导与国风增长',
        'applicable_stage': ('unknown',),
        'business_goal': '判断题材选择与站内用户偏好的匹配度',
        'mechanism': (
            '白皮书称二次元题材在 TapTap 的游戏分发中占据绝对主导，新增产品也较多；修仙、国风、武侠等'
            '中国元素题材受政策支持与低成本转化影响增长显著，反映开发者对细分用户需求的持续挖掘。'
        ),
        'constraints': (
            '题材归类由报告方界定，跨报告不可直接对比',
            '「增长显著」未给出具体增幅，不能量化',
            '题材热度不等于单个产品成功率，玩法与品质仍是主因',
        ),
        'source_key': 'moment-whitepaper-2024',
        'anchors': ('二次元题材占据绝对主导优势', '国风、修仙、武侠', '低成本转化', '题材'),
        'notes': '与 TAP-CAT-001 同源同页，按「品类」与「题材」两个维度拆开，避免单条机制混写。',
    },
    {
        'knowledge_id': 'TAP-CAT-003',
        'kb': 'KB10',
        'domain': '品类与行业',
        'topic': '独立游戏在站内的位置',
        'applicable_stage': ('unknown',),
        'business_goal': '判断独立团队是否需要依赖买量',
        'mechanism': (
            '白皮书给出的站内位置是：下载榜前 500 名里独立游戏有 177 款（占 35.4%），贡献了 24.65% 的下载量；'
            '从 2019 年起，头部独立产品的平均预约量就在 10 万以上，平台把这一表现归因于推荐、资源扶持与'
            '用户搜索，因此独立团队更依赖站内内容与推荐承接，而非买量。'
        ),
        'constraints': (
            '数字为平台自述的站内口径，未独立核验',
            '「独立游戏」的范围由报告方界定，不同报告差异大',
            '预约量与下载量不代表收入、留存或口碑',
            '推荐与资源扶持不是自动获得，需按规则申请与审核',
        ),
        'source_key': 'moment-whitepaper-2024',
        'anchors': ('177 款独立游戏下载量位于 TOP500', '35.4%', '24.65%',
                    '平均预约量超 10 万', '推荐、资源扶持及用户搜索'),
        'notes': '本条只写站内位置与分发依赖，不写「独立游戏一定要做买量/不做买量」这类绝对结论。',
    },
    {
        'knowledge_id': 'TAP-CAT-004',
        'kb': 'KB10',
        'domain': '品类与行业',
        'topic': '买断制的规模与价格带',
        'applicable_stage': ('unknown',),
        'business_goal': '判断买断制定价假设是否贴近站内现实',
        'mechanism': (
            '白皮书称 2024 年站内买断制产品卖出 400 多万份、付费用户 300 万以上，近五年合计 2500 多万份；'
            '这类产品的平均售价约 10 元，价格受内容深度与移动端消费习惯双重制约；同期限时免费领到的'
            '用户也有百万级。'
        ),
        'constraints': (
            '销量与均价是平台统计口径，未拆分到单款游戏',
            '限免用户不计入付费用户，两者不能相加当收入',
            '平均售价受内容深度与国产 PC 买断低定价影响，不是定价建议',
            '五年累计与年度数据口径不同，引用需标注区间',
        ),
        'source_key': 'moment-whitepaper-2024',
        'anchors': ('买断制游戏售出 400 余万份', '付费用户超 300 万', '2500 余万份',
                    '平均价格约 10 元', '限时免费'),
        'notes': '价格带是平台统计均值，不能直接套到单款产品；本条不提供定价结论。',
    },
    {
        'knowledge_id': 'TAP-CAT-005',
        'kb': 'KB10',
        'domain': '品类与行业',
        'topic': '行业盘子与获客成本背景',
        'applicable_stage': ('unknown',),
        'business_goal': '在预算与渠道谈判前先有行业基线',
        'mechanism': (
            '白皮书给出行业背景：2024 年中国游戏市场实际销售收入预计 3257.83 亿元、增速超过 7%；'
            '每月投放的广告创意素材在 2500 万条以上，上市游戏公司的销售费用率平均已达 23.8%；'
            '选渠道时 51.6% 的企业会看分成比例，低分成渠道因此被当成利润空间。'
        ),
        'constraints': (
            '行业数据为 2024 年口径，来自平台与伽马数据联合报告',
            '「0 分成」是平台模式表述，不等于零成本获客，买量与素材成本仍需自付',
            '行业总量不能用于推断单一品类或单一产品的机会',
            '销售费用率是上市企业均值，中小团队结构可能显著不同',
        ),
        'source_key': 'moment-whitepaper-2024',
        'anchors': ('3257.83 亿元', '2500 万条', '23.8%', '51.6%', '分成比例'),
        'notes': '与 TAP-BIZ-001（零分成模式）互补：本条只写行业成本与渠道选择背景，不重复商业模式结论。',
    },
)

SOURCE_BY_KEY = {source['key']: source for source in SOURCES}


# --------------------------------------------------------------------------- 基础工具
def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec='seconds')


def digest_text(text: str) -> str:
    return hashlib.sha256(str(text).encode('utf-8')).hexdigest()


def normalize_ws(text: str) -> str:
    """去掉所有空白，供锚点与重合度比对（不改变字符本身）。"""
    return re.sub(r'\s+', '', str(text))


def normalize_url(url: str) -> str:
    """校验并规范化官方公开 URL：https、允许的官方域、无查询参数/片段/用户信息。"""
    text = str(url or '').strip()
    if not text:
        raise ValueError('url 不能为空')
    if any(char.isspace() for char in text):
        raise ValueError(f'url 不能含空白字符：{text!r}')
    parts = urlsplit(text)
    if parts.scheme != 'https':
        raise ValueError(f'url 必须是 https：{text!r}')
    host = (parts.hostname or '').lower()
    if host not in ALLOWED_HOSTS:
        raise ValueError(f'url 不是允许的官方站点（{"/".join(ALLOWED_HOSTS)}）：{host!r}')
    if parts.query or parts.fragment:
        raise ValueError(f'url 不允许携带查询参数或片段：{text!r}')
    if parts.username is not None or parts.password is not None:
        raise ValueError(f'url 不能携带用户信息：{text!r}')
    if parts.port not in (None, 443):
        raise ValueError(f'url 端口非法：{text!r}')
    return text


def longest_shared_run(text: str, body: str, *, min_k: int = 4, max_k: int = 80) -> int:
    """最长连续重合字数（空白不计），用于给「不复制原文」一个机械下限。

    单调性：若存在长度为 k 的公共子串，则长度为 k-1 的一定也存在，因此可二分。
    """
    left = normalize_ws(text)
    right = normalize_ws(body)
    if not left or not right:
        return 0

    def has_common(k: int) -> bool:
        if k <= 0:
            return True
        if len(right) < k or len(left) < k:
            return False
        grams = {right[i:i + k] for i in range(len(right) - k + 1)}
        return any(left[i:i + k] in grams for i in range(len(left) - k + 1))

    if not has_common(min_k):
        return 0
    best, low, high = min_k, min_k, max_k
    while low <= high:
        middle = (low + high) // 2
        if has_common(middle):
            best, low = middle, middle + 1
        else:
            high = middle - 1
    return best


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(path, value)


# --------------------------------------------------------------------------- 采集
def _provider():
    """延迟导入 provider：离线模式与测试不需要 requests 之外的任何因素。"""
    from acquisition.providers.deepseek import DeepSeekProvider

    return DeepSeekProvider(fetch_timeout=90)


def run_discovery(provider, out_dir: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """记录候选；返回 (calls, per-query 结果)。失败如实记录，不伪造候选。"""
    calls: list[dict[str, Any]] = []
    discovery: list[dict[str, Any]] = []
    target = out_dir / 'discovery'
    target.mkdir(parents=True, exist_ok=True)
    for index, query in enumerate(DISCOVERY_QUERIES, start=1):
        started = time.monotonic()
        result = provider.search(query, limit=8)
        elapsed = int((time.monotonic() - started) * 1000)
        record = {
            'query': query,
            'status': result.status,
            'error': result.error,
            'elapsed_ms': elapsed,
            'items': [{'title': item['title'], 'url': item['url'],
                       'authority': item['authority']} for item in result.items],
        }
        _write_json(target / f'q{index:02d}.json', record)
        calls.append({'call_no': len(calls) + 1, 'capability': 'search', 'target': query,
                      'status': result.status, 'chars': 0, 'elapsed_ms': elapsed,
                      'error': result.error})
        discovery.append(record)
    return calls, discovery


def fetch_sources(provider, out_dir: Path, *, refetch: bool = False,
                  keys: Iterable[str] | None = None) -> tuple[dict[str, dict[str, Any]],
                                                              list[dict[str, Any]],
                                                              list[dict[str, Any]]]:
    """抓取官方页面，正文落 ``raw/<key>.json``；返回 (records, calls, failures)。"""
    raw_dir = out_dir / 'raw'
    raw_dir.mkdir(parents=True, exist_ok=True)
    wanted = list(keys) if keys is not None else [source['key'] for source in SOURCES]
    records: dict[str, dict[str, Any]] = {}
    calls: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    for key in wanted:
        source = SOURCE_BY_KEY[key]
        path = raw_dir / f'{key}.json'
        if path.is_file() and not refetch:
            record = json.loads(path.read_text(encoding='utf-8'))
            records[key] = record
            if record.get('status') != 'ok':
                failures.append({'key': key, 'url': source['url'],
                                 'reason': record.get('error') or '既有证据为失败记录',
                                 'source': 'cached'})
            continue
        started = time.monotonic()
        result = provider.fetch(source['url'])
        elapsed = int((time.monotonic() - started) * 1000)
        fetched_at = now_iso()
        record = {
            'schema': EVIDENCE_SCHEMA,
            'at': fetched_at,
            'provider': 'deepseek',
            'capability': 'fetch',
            'key': key,
            'url': source['url'],
            'request': {'url': source['url']},
            'status': result.status,
            'error': result.error,
            'elapsed_ms': elapsed,
            'title': result.title,
            'chars': len(result.text),
            'text_sha256': digest_text(result.text),
            'fetched_at': fetched_at,
            'text': result.text,
        }
        _write_json(path, record)
        records[key] = record
        calls.append({'call_no': len(calls) + 1, 'capability': 'fetch', 'target': source['url'],
                      'status': result.status, 'chars': len(result.text),
                      'elapsed_ms': elapsed, 'error': result.error})
        if result.status != 'ok' or not result.text.strip():
            failures.append({'key': key, 'url': source['url'],
                             'reason': result.error or '返回正文为空', 'source': 'live'})
    return records, calls, failures


def probe_candidates(provider, out_dir: Path, *, refetch: bool = False) -> tuple[list[dict[str, Any]],
                                                                               list[dict[str, Any]]]:
    """尝试候选页并留痕（抓取成功也只记录，不产出单元）。"""
    records: list[dict[str, Any]] = []
    calls: list[dict[str, Any]] = []
    target = out_dir / 'raw'
    target.mkdir(parents=True, exist_ok=True)
    for probe in CANDIDATE_PROBES:
        path = target / f"probe-{probe['key']}.json"
        if path.is_file() and not refetch:
            records.append(json.loads(path.read_text(encoding='utf-8')))
            continue
        started = time.monotonic()
        result = provider.fetch(probe['url'])
        elapsed = int((time.monotonic() - started) * 1000)
        record = {
            'schema': EVIDENCE_SCHEMA,
            'at': now_iso(),
            'provider': 'deepseek',
            'capability': 'fetch',
            'key': f"probe-{probe['key']}",
            'url': probe['url'],
            'note': probe['note'],
            'status': result.status,
            'error': result.error,
            'elapsed_ms': elapsed,
            'title': result.title,
            'chars': len(result.text),
            'text_sha256': digest_text(result.text),
            'fetched_at': now_iso(),
            'text': result.text,
        }
        _write_json(path, record)
        records.append(record)
        calls.append({'call_no': len(calls) + 1, 'capability': 'fetch', 'target': probe['url'],
                      'status': result.status, 'chars': len(result.text),
                      'elapsed_ms': elapsed, 'error': result.error})
    return records, calls


def load_evidence(out_dir: Path, *, evidence_dir: Path | None = None) -> dict[str, dict[str, Any]]:
    """离线读取既有证据；缺失或结构不合法直接报错（不静默降级）。"""
    root = Path(evidence_dir) if evidence_dir is not None else Path(out_dir) / 'raw'
    records: dict[str, dict[str, Any]] = {}
    for source in SOURCES:
        path = root / f"{source['key']}.json"
        if not path.is_file():
            continue
        record = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(record, dict) or not isinstance(record.get('text'), str):
            raise ValueError(f'证据文件结构非法：{path}')  # noqa: TRY004
        if not record.get('fetched_at'):
            stamp = datetime.fromtimestamp(path.stat().st_mtime, TZ)
            record['fetched_at'] = stamp.isoformat(timespec='seconds')
        if not record.get('text_sha256'):
            record['text_sha256'] = digest_text(record['text'])
        records[source['key']] = record
    return records


# --------------------------------------------------------------------------- 单元生成
def _check_anchors(blueprint: dict[str, Any], body: str) -> list[str]:
    measured = normalize_ws(body)
    missing = []
    for anchor in blueprint['anchors']:
        if not isinstance(anchor, str) or not anchor.strip():
            raise ValueError(f"{blueprint['knowledge_id']} 的锚点必须是非空字符串")
        if len(anchor) > MAX_ANCHOR_CHARS:
            raise ValueError(f"{blueprint['knowledge_id']} 的锚点过长：{anchor!r}")
        if normalize_ws(anchor) not in measured:
            missing.append(anchor)
    return missing


def build_units(records: dict[str, dict[str, Any]], *,
                blueprints: Sequence[dict[str, Any]] | None = None,
                sources: Sequence[dict[str, Any]] | None = None) -> tuple[list[dict[str, Any]],
                                                                          list[dict[str, Any]]]:
    """按蓝图生成单元；返回 (单元字典列表, 审计列表)，被跳过的写入审计 ``skipped``。"""
    blueprints = tuple(blueprints if blueprints is not None else BLUEPRINTS)
    sources = tuple(sources if sources is not None else SOURCES)
    source_map = {source['key']: source for source in sources}
    seen_ids: set[str] = set()
    units: list[dict[str, Any]] = []
    audit: list[dict[str, Any]] = []
    for blueprint in blueprints:
        kid = blueprint.get('knowledge_id', '')
        entry: dict[str, Any] = {'knowledge_id': kid, 'kb': blueprint.get('kb'),
                                 'source_key': blueprint.get('source_key')}
        # 蓝图自身一致性（与证据无关），必须直接报错而不是跳过。
        if not re.fullmatch(r'TAP-[A-Z]{2,6}-\d{3}', str(kid)):
            raise ValueError(f'knowledge_id 不合法：{kid!r}')
        if kid in seen_ids:
            raise ValueError(f'knowledge_id 重复：{kid}')
        seen_ids.add(kid)
        if blueprint.get('kb') not in KB_TARGETS:
            raise ValueError(f'{kid} 的 kb 必须是 {KB_TARGETS}：{blueprint.get("kb")!r}')
        if blueprint.get('source_key') not in source_map:
            raise ValueError(f'{kid} 引用了未登记的来源：{blueprint.get("source_key")!r}')
        source = source_map[blueprint['source_key']]
        record = records.get(blueprint['source_key'])
        if not isinstance(record, dict) or record.get('status') != 'ok':
            entry['skipped'] = '来源未成功抓取'
            audit.append(entry)
            continue
        body = record.get('text') or ''
        if not body.strip():
            entry['skipped'] = '来源正文为空'
            audit.append(entry)
            continue
        if record.get('url') != source['url']:
            entry['skipped'] = '证据 URL 与登记表不一致'
            audit.append(entry)
            continue
        missing = _check_anchors(blueprint, body)
        if missing:
            entry['skipped'] = f'锚点未在正文中出现：{missing}'
            audit.append(entry)
            continue
        payload = {
            'knowledge_id': kid,
            'kb': blueprint['kb'],
            'domain': blueprint['domain'],
            'topic': blueprint['topic'],
            'applicable_stage': list(blueprint['applicable_stage']),
            'business_goal': blueprint['business_goal'],
            'mechanism': blueprint['mechanism'],
            'constraints': list(blueprint['constraints']),
            'source_type': source['source_type'],
            'evidence_status': 'source_supported',
            'source_ref': f"{source['title']}（{source['url']}）",
            'source_url': source['url'],
            'source_digest': record['text_sha256'],
            'retrieved_at': record['fetched_at'],
            'review_date': REVIEW_DATE,
            'notes': blueprint.get('notes', ''),
        }
        try:
            unit = KnowledgeUnit.from_dict(payload)
        except KnowledgeError as exc:
            entry['skipped'] = f'不满足知识单元契约：{exc}'
            audit.append(entry)
            continue
        copy_run = longest_shared_run(
            ' '.join([unit.mechanism, *unit.constraints]), body)
        entry.update({
            'digest_prefix': unit.source_digest[:12],
            'max_verbatim_run': copy_run,
            'mechanism_chars': len(unit.mechanism),
        })
        if copy_run > MAX_VERBATIM_RUN:
            entry['skipped'] = f'与正文最长连续重合 {copy_run} 字（上限 {MAX_VERBATIM_RUN}），疑似照抄'
            audit.append(entry)
            continue
        units.append(unit.as_dict())
        audit.append(entry)
    return units, audit


def validate_coverage(units: Sequence[dict[str, Any]]) -> dict[str, int]:
    """条数与知识包覆盖检查；不达标直接抛错，避免写出「半成品」seed。"""
    counts: dict[str, int] = {}
    for unit in units:
        counts[unit['kb']] = counts.get(unit['kb'], 0) + 1
    if len(units) < MIN_UNITS:
        raise ValueError(f'知识单元不足 {MIN_UNITS} 条（当前 {len(units)}）')
    for kb in KB_TARGETS:
        got = counts.get(kb, 0)
        if not MIN_PER_KB <= got <= MAX_PER_KB:
            raise ValueError(f'{kb} 需要 {MIN_PER_KB}-{MAX_PER_KB} 条，当前 {got}')
    extra = set(counts) - set(KB_TARGETS)
    if extra:
        raise ValueError(f'出现了 KB07-KB10 之外的知识包：{sorted(extra)}')
    return counts


def build_collection(*, out_dir: Path, records: dict[str, dict[str, Any]],
                     calls: Sequence[dict[str, Any]], discovery: Sequence[dict[str, Any]],
                     failures: Sequence[dict[str, Any]], units: Sequence[dict[str, Any]],
                     audit: Sequence[dict[str, Any]], probes: Sequence[dict[str, Any]],
                     seed_path: Path | None) -> dict[str, Any]:
    sources = []
    for source in SOURCES:
        record = records.get(source['key'])
        ok = isinstance(record, dict) and record.get('status') == 'ok'
        sources.append({
            'key': source['key'],
            'url': source['url'],
            'title': source['title'],
            'source_type': source['source_type'],
            'library_source_type': source['library_source_type'],
            'source_account': source['source_account'],
            'page_shape': source['page_shape'],
            'kbs': list(source['kbs']),
            'status': 'ok' if ok else 'failed',
            'fetched_at': (record or {}).get('fetched_at', ''),
            'chars': (record or {}).get('chars', 0),
            'text_sha256': (record or {}).get('text_sha256', ''),
            'error': (record or {}).get('error', ''),
            'evidence_path': f"raw/{source['key']}.json" if ok else '',
        })
    kb_counts = {}
    for unit in units:
        kb_counts[unit['kb']] = kb_counts.get(unit['kb'], 0) + 1
    return {
        'schema': COLLECTION_SCHEMA,
        'generated_at': now_iso(),
        'task': 'V4.25 KB07-KB10 官方公开页采集与知识单元生成',
        'policy': {
            'official_hosts': list(ALLOWED_HOSTS),
            'official_source_types': list(OFFICIAL_SOURCE_TYPES),
            'source_url': 'https 且无查询参数/片段/用户信息',
            'source_digest': '抓取正文的 SHA-256（UTF-8）',
            'max_verbatim_run': MAX_VERBATIM_RUN,
            'raw_text_location': '仅 docs_local 证据文件；seed 与参考库不含原文/图片',
            'no_fabrication': '抓取失败、锚点缺失、疑似照抄的单元一律跳过并记录原因',
        },
        'calls': list(calls),
        'call_summary': {
            'search': sum(1 for call in calls if call['capability'] == 'search'),
            'fetch': sum(1 for call in calls if call['capability'] == 'fetch'),
            'failed': sum(1 for call in calls if call['status'] != 'ok'),
        },
        'discovery': list(discovery),
        'sources': sources,
        'failures': list(failures),
        'probe_candidates': [
            {'key': probe.get('key'), 'url': probe.get('url'), 'note': probe.get('note'),
             'status': probe.get('status'), 'chars': probe.get('chars', 0),
             'error': probe.get('error', '')}
            for probe in probes
        ],
        'rejected_candidates': list(REJECTED_CANDIDATES),
        'units': [
            {'knowledge_id': unit['knowledge_id'], 'kb': unit['kb'],
             'topic': unit['topic'], 'source_url': unit['source_url'],
             'digest_prefix': unit['source_digest'][:12]}
            for unit in units
        ],
        'unit_audit': list(audit),
        'kb_coverage': kb_counts,
        'summary': {
            'sources_registered': len(SOURCES),
            'sources_ok': sum(1 for source in sources if source['status'] == 'ok'),
            'sources_failed': sum(1 for source in sources if source['status'] != 'ok'),
            'units_written': len(units),
            'units_skipped': len(audit) - len(units),
            'rejected_candidates': len(REJECTED_CANDIDATES),
            'seed_path': str(seed_path) if seed_path is not None else '',
        },
    }


def _check_seed_path(seed_path: Path) -> None:
    legacy = (ROOT / OLD_SEED).resolve()
    if seed_path.resolve() == legacy:
        raise ValueError(f'拒绝写入旧 seed：{legacy}')
    if seed_path.suffix != '.jsonl':
        raise ValueError('seed 必须是 .jsonl')


def _summarise_assistant(units: Sequence[dict[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for unit in units:
        counts[unit['kb']] = counts.get(unit['kb'], 0) + 1
    parts = ', '.join(f'{kb}={counts.get(kb, 0)}' for kb in KB_TARGETS)
    return f'{len(units)} 条（{parts}）'


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='V4.25 KB07-KB10 官方页面采集（联网）')
    parser.add_argument('--out-dir', default=DEFAULT_OUT, help='采集与审计输出目录（docs_local）')
    parser.add_argument('--seed', default=DEFAULT_SEED, help='新 seed 路径（不得是旧 seed）')
    parser.add_argument('--discover', action='store_true', help='先跑一遍 Search 记录候选（计费）')
    parser.add_argument('--skip-discovery', action='store_true', help='显式跳过候选发现')
    parser.add_argument('--offline', action='store_true', help='复用 raw/ 既有证据，不联网')
    parser.add_argument('--evidence-dir', default='', help='离线模式下的证据目录（默认 out-dir/raw）')
    parser.add_argument('--refetch', action='store_true', help='忽略已有证据重新抓取（计费）')
    parser.add_argument('--dry-run', action='store_true', help='只校验与打印，不写 seed 与 collection')
    args = parser.parse_args(argv)

    out_dir = Path(args.out_dir)
    if not out_dir.is_absolute():
        out_dir = ROOT / out_dir
    seed_path = Path(args.seed)
    if not seed_path.is_absolute():
        seed_path = ROOT / seed_path
    _check_seed_path(seed_path)
    evidence_dir = None
    if args.evidence_dir:
        evidence_dir = Path(args.evidence_dir)
        if not evidence_dir.is_absolute():
            evidence_dir = ROOT / evidence_dir

    calls: list[dict[str, Any]] = []
    discovery: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    probes: list[dict[str, Any]] = []

    if args.offline:
        evidence_root = evidence_dir if evidence_dir is not None else out_dir / 'raw'
        if not evidence_root.is_dir():
            print(f'离线模式找不到证据目录：{evidence_root}'
                  '（先联网采集，或用 --evidence-dir 指定既有证据）', file=sys.stderr)
            return 2
        records = load_evidence(out_dir, evidence_dir=evidence_dir)
        if not records:
            print(f'离线模式没有读到任何证据：{evidence_root}', file=sys.stderr)
            return 2
        for key, record in records.items():
            if record.get('status') != 'ok':
                failures.append({'key': key, 'url': record.get('url', ''),
                                 'reason': record.get('error') or '既有证据为失败记录',
                                 'source': 'cached'})
    else:
        provider = _provider()
        available, reason = provider.available()
        if not available:
            print(f'未配置 DeepSeek 凭证，无法联网采集：{reason}', file=sys.stderr)
            return 2
        if args.discover and not args.skip_discovery:
            search_calls, discovery = run_discovery(provider, out_dir)
            calls.extend(search_calls)
        fetched, fetch_calls, failures = fetch_sources(
            provider, out_dir, refetch=args.refetch)
        for call in fetch_calls:
            call['call_no'] = len(calls) + 1
            calls.append(call)
        probes, probe_calls = probe_candidates(provider, out_dir, refetch=args.refetch)
        for call in probe_calls:
            call['call_no'] = len(calls) + 1
            calls.append(call)
        records = fetched

    units, audit = build_units(records)
    counts = validate_coverage(units)
    validate_units(KnowledgeUnit.from_dict(unit) for unit in units)

    collection = build_collection(
        out_dir=out_dir, records=records, calls=calls, discovery=discovery,
        failures=failures, units=units, audit=audit, probes=probes,
        seed_path=None if args.dry_run else seed_path)

    if args.dry_run:
        print(json.dumps({'dry_run': True, 'summary': collection['summary'],
                          'kb_coverage': counts,
                          'skipped': [item for item in audit if item.get('skipped')]},
                         ensure_ascii=False, indent=2))
        return 0

    out_dir.mkdir(parents=True, exist_ok=True)
    with output_lock(out_dir):
        save_units(seed_path, [KnowledgeUnit.from_dict(unit) for unit in units])
        _write_json(out_dir / 'collection.json', collection)
    print(json.dumps({'seed': str(seed_path), 'collection': str(out_dir / 'collection.json'),
                      'summary': collection['summary'], 'kb_coverage': counts,
                      'units': _summarise_assistant(units)}, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
