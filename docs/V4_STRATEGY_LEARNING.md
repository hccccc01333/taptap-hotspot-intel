# V4 策略学习记录

## 原则

- 冻结样本、模型、提示词、工具集和评测规则后再比较；留出任务不参与策略选择。
- 事实正确性、安全边界、数据权限和评测规则不可被奖励函数修改。
- 所有失败、拒绝、未执行、未核实和未发布结果保留；不得通过删样本或放宽门禁提高分数。
- 候选策略只有在固定开发/训练集显示增量，并在新的未见任务复测后才能晋升；每次晋升/回滚有版本记录。

## 学习轮次：holdout-short-body-v1（2026-11-25）

### 观察

冻结 6 个 TapTap 社区事件后，adaptive 与 legacy_v3 的 12 次策略执行全部成功，但只有 1 个事件正文达到 200 字业务门槛；5 个事件正文为 31–117 字。

### 归因

- 类型：`short_primary_body_lt_200`
- 不是浏览器执行失败，也不是模型输出失败。
- 当前事件包要求主帖正文至少 200 字；短帖不能靠混入评论、放宽引文或补写事实伪装成合格。

### 候选（未激活）

`short_post_comment_evidence_v1`

- 主帖、评论、作者、时间分别建证据；
- 评论只作为评论证据，不能替代主帖正文；
- 明确个例、多数意见和未知边界；
- 在独立开发集比较合格率、证据可定位性、人工可用率和成本；
- 通过后再用新的冻结留出集复测。

### 结论

- 业务合格率 1/6，未达到预注册 90% 门槛；
- 唯一合格事件引文 14/14，但样本量不足以证明整体质量；
- adaptive 成本 12 units 对 legacy_v3 66 units，成本优势保持；
- 晋升策略：0；生产默认仍为 V3。

完整数据保存在本地评测目录 `docs_local/evaluations/v4-holdout-20261125/`，该目录不作为公开内容发布。

## 学习轮次：short-post-comment-dev-v1（2026-11-25）

### 预注册比较

在不与冻结留出集重叠的 4 个 TapTap 短帖开发集上评估 `short_post_comment_evidence_v1`：

- 主帖与评论必须分别来自 `article_body` / `comments` 语义区域；
- 两者必须共享同一 `page_version`；
- 评论不得进入主帖引文，也不得替代 200 字业务门槛；
- 保留 article-only legacy_v3 成本对照、出网记录和全部失败；
- 运行前同时校验开发集与冻结留出集的 event_id/URL 不重叠；
- 主帖与评论通过规范化包含关系、共享文本行和最长公共子串检查，拒绝短行或带前后缀的部分混合；
- 不调用模型、不发布、不把机械通过当作人工批准。

### 结果

- 主帖 adaptive 4/4 成功，legacy_v3 4/4 成功；基线业务合格事件仍为 0/4。
- 评论 adaptive 0/4 成功，均以 `objectives_uncovered` 结束，评论字符为 0。
- 主帖 adaptive 8 units、legacy_v3 44 units、评论 adaptive 4 units；完整观察包 0/4。最终候选已移除未改善结果的额外滚动探针，成本均在 harness 预算内。
- 已知长帖 `yanyun_recent_revenue` 的额外评论探针也未取得评论区域，说明问题并非短帖长度独有。
- 侧栏推荐帖和“回复”计数没有被误当成本帖评论。

### 结论与下一候选

- `short_post_comment_evidence_v1`：失败，保持未激活；晋升策略 0。
- 本次公开页面评论不可定位，不能靠补写、放宽引文或混入推荐内容解决。
- 下一候选 `short_post_signal_only_v1` 只允许输出“信号卡”：作者原话、时间、页面版本、来源和未知项；明确“不足以形成事件事实包”，不得生成社区多数意见或发布事实。
- 新候选仍需独立开发集验证，之后用新的冻结留出集复测；本次留出集没有被重新用于挑选策略。

完整失败与中间运行保存在本地评测目录 `docs_local/evaluations/v4-short-post-dev-20261125/`、`docs_local/evaluations/v4-short-post-dev-20261125-before-reveal/`、`docs_local/evaluations/v4-short-post-dev-20261125-reveal-v1/`、`docs_local/evaluations/v4-short-post-dev-20261125-pre-review-fix/` 和 `docs_local/evaluations/v4-short-post-dev-20261125-pre-strict-gate/`。

## 学习轮次：short-post-signal-dev-v1（2026-11-25）

### 预注册候选

`short_post_signal_only_v1` 只消费已有主帖取证收据，不新增网络或模型调用：

- 仅保留主帖首行逐字摘录、来源、页面版本和未知项；主帖全文须与同 capture 的 trace evidence 完全一致，包内只保存正文哈希；
- 评论必须为空，不得混入评论、补写事实或形成三类型成果；
- 逐字引文支持率 100%、无支持数字 0、留出集重叠 0 才可进入本地人工审核；
- 开发集通过不等于生产晋升；仍需新的冻结留出集复测与人工审核。

### 结果

- 4/4 信号卡通过机械检查，引文支持 4/4，无支持数字 0；
- 复用 article_adaptive 取证 8 units；新增模型调用、事实生成均为 0；
- 4 张卡进入共享前端本地索引，全部 `needs_review`；人工批准 0；
- 业务事实包仍为 0，候选不生成情报、素材或增长创意；
- 公开静态导出默认跳过信号卡，公开交付仍为 9；未发布。

### 结论与下一验收

- `short_post_signal_only_v1`：开发集通过，仅允许本地人工审核；生产晋升策略仍为 0。
- 下一验收必须使用新的冻结留出事件，复测引文绑定、失败保留和本地/公开边界。
- 人工审核只确认原话摘录与边界，不得把信号卡改写成事件事实包或发布许可。

完整结果保存在 `docs_local/evaluations/v4-signal-card-dev-20261125/`。

## 学习轮次：short-post-signal-holdout-v1（2026-11-25）

### 预注册

- 冻结 4 个新 TapTap 事件，event_id/URL 与信号卡开发集及旧 6 事件留出集均不重叠。
- 只运行主帖 adaptive 与 legacy_v3 基线；不请求评论、不调用模型、不生成事实。
- 门槛：4/4 信号卡、逐字引文支持 100%、无支持数字 0、自动批准/发布/晋升 0。

### 结果

- 8 次策略执行全部 `open_failed`，未进入正文取证；信号卡 0/4，引文支持 0/4，legacy 基线失败 4/4。
- 当前 DNS 将 `www.taptap.cn` 解析到 fake-IP `198.18.0.34`；browser worker 在 `page.goto` 前
  以 `non_public_address` 拒绝。隔离代理已注入且会拒绝同类地址，但本轮没有实际 TapTap CONNECT。
- adaptive/legacy 成本均 0 units；模型调用、事实生成、本地合并、人工批准、公开交付、策略晋升均 0。
- 候选保持未激活；没有关闭代理、绕过 allowlist 或删除失败事件。

### 同清单复跑（2026-11-26）

- 保持事件、URL、候选和门槛完全不变；新增可选 `V4_DNS_SERVERS`，使用局域网 DNS
  `192.168.31.1:53` 取得公网 IP。worker 公网校验、allowlist CONNECT、代理 IP pinning 均未放宽。
- adaptive/legacy 8/8 成功，隔离代理实际建立 `www.taptap.cn` 的 allowlisted 公网连接；
  信号卡 4/4、引文支持 4/4、无支持数字 0、baseline 4/4。
- adaptive 8 units、legacy 44 units，比例 18.2%；模型调用、事实生成、人工批准、公开交付、策略晋升均 0。
- 候选通过本地留出机械验收并进入 `needs_review`，但仍未激活为生产策略：人工逐字核对、盲审与发布授权尚未完成。
- 首轮 DNS 失败记录见 `docs_local/evaluations/v4-signal-card-holdout-20261125/`；
  成功复跑见 `docs_local/evaluations/v4-signal-card-holdout-20261126-dnsfix/`。

### 时间稳定性复检（2026-11-26）

- 同一冻结清单约 39 分钟后复检，4/4 adaptive 与 legacy 成功；adaptive 8 units、legacy 44 units。
- 4/4 `content_drift`，页面版本/正文哈希均变化；逐行差异只有播放计数，首行摘录 4/4 不变。
- 4 张本地卡已刷新 page_version/capture，审核状态仍为 `needs_review`；未计作新的未见留出通过。
- 结论：动态计数会触发页面版本漂移，信号卡首行在本次时间窗口内稳定；不能据此推断长期稳定或事实正确。
- 证据见 `docs_local/evaluations/v4-signal-card-stability-20261126/`。

### 下一验收

- 由独立人工逐字核对 4 张留出信号卡与截图/页面版本，并保留批准或驳回记录。
- 在人工批准前不得改写成事实包、公开导出、替换 V3 默认或晋升生产策略。

## 系统评测轮次：candidate-lifecycle-v1（2026-11-26）

### 汇总口径

- 5 个取证目录（含同一 4 事件留出集的多次复跑）、20 个观察包、44 次策略执行：24 成功、20 失败；仅覆盖 8 个唯一事件/URL。
- `signal-card-dev` 复用短帖开发取证，不重复计成本；业务事实包的 token 成本不与 Harness units 混合。
- 不同任务不合并成单一成功率：业务事实包、评论证据、信号卡与稳定性分别报告。

### 结果

- 取证成本：adaptive 24 units、legacy_v3 132 units；评论 adaptive 另 4 units。
- 失败分类：`objectives_uncovered` 4、`non_public_address` 8、`dns_lookup_failed` 8；另有 5 个业务事实包事件因回放证据不存在而跳过。
- 候选决策：`holdout-short-body-v1` 1/6 未通过；`short_post_comment_evidence_v1` 0/4 失败；
  `short_post_signal_only_v1` 开发 4/4、留出 4/4、39 分钟首行稳定 4/4，但只允许本地人工审核。
- 本地索引 17（信号卡 8、批准 0），公开既有索引 9（信号卡 0、本轮新增公开 0）。
- 官方参考库仍 `pending_authorization`，来源/模式均为 0；策略日志无 V4 候选晋升，生产默认仍为 V3。

### 结论

- 系统评测已完成跨轮汇总，但没有候选满足生产晋升条件。
- 下一门禁仍是独立人工逐字审核；增长效果未验证，不以机械成功率或测试数量替代业务验收。

完整报告与来源 SHA-256 见 `docs_local/evaluations/v4-system-evaluation-20261126/`；复现入口为
`scripts/v4_system_evaluation.py`。

## 人工审核交接（2026-11-26）

- 4 张冻结留出信号卡已生成逐卡在线审核线索，包含当前交付、原始留出/稳定性 observation、legacy 通用帧、
  page_version、capture、正文哈希与 `expected_review_hash`，并独立复算开发集/旧留出集的 ID 与规范化 URL 隔离。
- legacy 帧不含事件标题、正文或 URL，不是事件证据；4 条摘文均等于事件标题，必须在线对照来源页面。
- 机器校验确认引文仍是当前正文首行、与原始留出首行一致，证据 `verified=false`，三类业务交付均为空，
  交付与索引仍为 `needs_review`。
- 未记录审核人、审核时间或审核决定；交接不是批准。批准范围仅限作者首行逐字摘录与未知边界，
  不等于事实核验、公开许可、增长效果或生产晋升。
- 最终验收状态仍为 `incomplete`：官方参考库等待授权，4 张信号卡等待独立人工决定。

交接说明见 `docs_local/evaluations/v4-system-evaluation-20261126/HUMAN_REVIEW_HANDOFF.md`；
复现入口为 `scripts/v4_acceptance_handoff.py`。

## 阶段4预注册自动晋升/回滚规则（2026-11-27）

### 规则归属与「不要人类裁决」

设计取舍已在本文件内固定，不再把门槛解释、取舍或晋升/回滚判断抛回给人。规则由代码在执行时自动判定；
上一轮遗留的人工审核交接记录只作为历史证据保留，不是本规则的输入门槛，也不被本规则改写。
本轮不联网、不调用模型、不修改交付、索引、公开页、生产配置或既有轮次记录。

### 预注册门槛（冻结于读取未见留出集之前）

规则集 `v4-preregistered-stage4-v0.1`，比较均为包含边界（达标率 1.0 与成本等于基线均算通过）：

- 开发集（`development`）与独立未见留出集（`holdout`）**分别**达标，目标完成率 ≥ 1.0、逐字引文支持率 ≥ 1.0；
- 无支持数字 = 0；自动批准 = 0；发布 = 0；既有生产晋升 = 0；
- 成本不高于基线：`adaptive_units <= legacy_units`（同时要求候选文件内成本对照不高于基线）；
- 留出集与开发集的 `event_id`、规范化 URL 不得重叠，集合内不得有重复事件；
- 缺少必需角色、来源摘要无法绑定、记录自身锚点摘要不符，均属于完整性失败。

### 判定与版本记录

- `rollback`：任一完整性/合规门槛失败（来源伪造、重复事件重叠、无支持数字非 0、自动批准/发布非 0、
  既有晋升非 0、缺失开发/留出角色）。含义是撤回候选并回到 V3，不修改 V3 本身。
- `keep_inactive`：不存在硬失败，但开发集或留出集的性能/成本门槛未达标。候选保持未激活。
- `promote`：全部预注册门槛通过；只登记学习层判定与版本记录。

版本记录包含候选名、判定、规则集指纹、来源摘要指纹、失败门槛列表与确定性 `version_id`
（`v4sl-` + 摘要前 12 位）；`holdout-failed-dns` 与 `temporal-stability` 行被保留在 `excluded_rows`，
不删除失败记录、不把稳定性复检冒充新留出。

### 来源绑定：候选不能自证

候选矩阵与 SHA-256 摘要从 `docs_local/evaluations/v4-system-evaluation-20261126/system-evaluation.json`
读取；每条候选证据路径都必须在 `sources` 中有对应摘要，并重新对磁盘字节计算 SHA-256。候选文件内部
自报的摘要字段不参与验证。评测记录自身再由 `human-review-handoff.json` 的 `source_sha256` 交叉锚定；
开发/留出事件清单由该锚点摘要绑定并复算 ID/URL 重叠。篡改任一被绑定文件都会触发 `rollback`。

### 本轮复测结论（只读）

- 对冻结记录 `system-evaluation.json` 的 `short_post_signal_only_v1` 复测：开发集 4/4、独立未见留出集
  （DNS 修复后）4/4；引文支持率 4/4；无支持数字、自动批准、发布、既有生产晋升均为 0；
  adaptive 8 units ≤ legacy 44 units；开发/留出 ID 与 URL 重叠均为 0；28/28 来源摘要与锚点均吻合。
- 自动判定：`promote`（学习层）。版本记录 `v4sl-749f85eba1e7`。
- 合规边界：该判定**不等于**生产晋升；`production_default` 仍为 V3、`production_config_modified=false`、
  `publication_performed=false`、`new_active_version=V3`。规则通过也不得自动发布或改 V3 默认，
  这是不可由规则或取舍放宽的边界。
- 失败保留：留出首轮 DNS 失败 0/4、约 39 分钟稳定性复检均原样保留，未用于凑通过率。

### 离线测试与复现

`scripts/tests/test_v4_strategy_recheck.py` 共 11 项离线测试全部通过，覆盖通过、性能/成本失败、
伪造来源（含候选自报摘要）、跨集事件重叠与集合内重复、缺失留出角色、失败行保留、门槛边界
（1.0/等于基线通过，略低/高于基线失败）、硬合规计数、CLI 只写 `--out` 目录，以及冻结真实记录复测。

复现（只读；不写 `--out` 时不产生任何文件）：

```powershell
python -X utf8 scripts/v4_strategy_recheck.py
python -X utf8 -m unittest scripts.tests.test_v4_strategy_recheck -v
```

实现入口：`context/strategy_learning.py`（纯函数规则）与 `scripts/v4_strategy_recheck.py`（离线 CLI）。
