# TapTap Autonomous OpsEval：全自动化运营验收基础设施

状态：**规格已冻结，实现分期落地，未执行真实模型实验**。
用户完整规格本地保存在 `docs_local/ops-eval-spec-20261127/`（不外传、不提交、不推送）。

## 一句话边界

生产系统负责发现热点、研究、理解玩家、积累情报、制作素材、生成创意；
OpsEval 基于 TapTap 官方公开知识、真实运营案例、自动构建的 Benchmark、认证过的多模型裁判
与统计偏差控制，**独立评价生产系统**。它是完全自动化、证据驱动、经过偏差校正的模拟运营部门，
**不依赖人工运营人员打分、标注、复核或仲裁**。

但必须区分：可以实现完全不依赖人工的自动化验收；**没有真实运营标注或业务反馈，
就不能证明它与 TapTap 官方运营团队的判断完全一致**。外部效度只能靠可观察、可验证的公开
运营行为和事实建立，不能靠模型之间的相互认同。本系统 `proxy_only=true`，
不批准、不发布、不改生产默认（V3）。

## 规格设计参数（尚未验证）

| 项 | 值 | 性质 |
| --- | --- | --- |
| JudgeBench 目标 | 3000 组 | 设计目标，非现有样本数 |
| AgentBench 目标 | 5500 任务 | 同上；任务可共享事件，不是 5500 个独立热点 |
| 评审团规模 | 5 个认证裁判，≥3 独立家族 | 设计参数 |
| 接受/修改阈值 | 85 / 70 | 初始业务政策参数，需锚点校准验证 |
| 裁判认证门槛 | 客观准确率≥90%、事实错误召回≥95% 等 | 目标，非已达成 |
| 偏差控制 | 位置交换、等长、风格、身份、自偏好、校准、锚点 | 已实现方法，效果待真实验证 |

## 架构与代码映射

| 层 | 目录 | 内容 |
| --- | --- | --- |
| 基础契约 | `ops_eval/schemas.py`, `store.py`, `config.py` | 不可变 schema、追加式 SQLite（原始记录不覆盖）、配置守卫 |
| 知识 | `ops_eval/knowledge/` | 7 个 KB、官方手册采集、规则抽取、证据核验、版本管理 |
| 评测集 | `ops_eval/benchmark/` | G1–G5 证据分级、反事实扰动、JudgeBench/AgentBench、事件分组冻结 |
| 供应商 | `ops_eval/providers/` | 免费模型池、动态发现、额度管理、复用现有 OpenCode 适配 |
| 裁判 | `ops_eval/judges/`, `ops_eval/rubrics/` | 7 类运营角色、五级行为锚定、认证分级、动态评审团 |
| 偏差 | `ops_eval/debias/` | 位置交换、长度三层校正、风格/身份、自偏好、评分校准、漂移检测 |
| 统计 | `ops_eval/statistics/` | Kappa/Alpha、Bootstrap（事件分簇）、显著性、校准、敏感性 |
| 评测/仲裁 | `ops_eval/evaluation/`, `ops_eval/arbitration/` | Pointwise/Pairwise/Listwise、一票否决、有界仲裁、验收状态机 |
| 实验/外部效度 | `ops_eval/experiments/` | A0–A11 / J0–J10 实验、历史回溯、前瞻验证、回归 |
| 运行时 | `ops_eval/runtime/` | 队列、检查点、有界重试、缓存、审计（复用现有思想，不重复基建） |
| 适配/报告 | `ops_eval/adapters/`, `ops_eval/reports/` | V3/V4 只读适配、自动验收报告（保留原始分与置信区间） |

## 统一入口

```powershell
python -X utf8 -m ops_eval.cli status              # 系统状态与科学边界（默认命令）
python -X utf8 -m ops_eval.cli status --json
python -X utf8 -m ops_eval.cli snapshot --source v4 # 只读交付快照，不改生产文件
python -X utf8 -m ops_eval.cli dryrun --source v4   # 无裁判干跑：44 项全部 ABSTAIN
python -X utf8 -m ops_eval.cli selfcheck            # 运行完整测试套件
```

`dryrun` 的实际结果：**44 项 V4 交付 -> 44 ABSTAIN，approved=false，publication=false，
production_default=V3**。无模型凭证、无认证裁判时，系统只做确定性核验并弃权，
不会把"缺少证据"伪装成"验收通过"。结果写入独立评测库 `data/ops_eval/opseval.sqlite`，
生产交付与配置未被修改。

所有层默认离线、无网络、无模型调用；需要真实模型时通过注入客户端或 `--live` 显式开启，
且免费额度耗尽时**停止该裁判、不转付费、不降标准**。

## 证据分级（不可混用）

- **G1** 官方规则 / 原始事实 / 程序可验证结果（可直接核验）
- **G2** 真实历史运营案例（可验证行为确实发生）
- **G3** 受控反事实样本（明确预期优劣或等价）
- **G4** 多模型独立研究与交叉验证（银标准）
- **G5** 开放创意与偏好（模型集成，非事实金标准）

G4/G5 永不混入客观金标准准确率。无充分证据的样本剔出金标准集，进入困难样本库，
不人工补标签。

## 验收状态

`ACCEPT / REVISE / REJECT / BLOCKED / ABSTAIN / NOT_APPLICABLE`。
一票否决经证据验证才生效，不是任一裁判质疑即拒绝；单项创意拒绝不影响同事件已通过的情报。
被迫选择时优先 `ABSTAIN`，不强制结论。

## 真实数据落地（2026-11-27）

代码就绪之外，已用真实公开资料填充知识层与首个冻结数据集：

| 环节 | 实际结果 | 说明 |
| --- | --- | --- |
| 官方手册采集 | 4/4 页 HTTP 200，本地私有快照 | 预约首曝 / 首发上线 / 长线运营 / 社区进阶 |
| 证据核验 | 32 条逐字引文，剔除 4 条导航文本后 **28 条 verified** | 引号、URL、内容哈希、有效期均通过程序核验；模型自述不参与 |
| 知识入库 | 28 条 G1 知识记录 + 28 条规则（10 个真实规则 ID + 18 个 ungrounded 兜底） | 全部带来源、范围、版本、G1 等级 |
| 可执行规则 | 10 个真实规则 | 预约里程碑档数/素材规格、无需申请自动配置、今日游戏、7 工作日申请窗口、活动中心单次曝光、签到门槛、社区参与方式匹配、避免无价值内容 |
| 冻结数据集 | **126 例**（14 G1 + 112 G3 反事实），hash `3bf85b0b...` | 事件分组隔离、G4/G5 零混入、按 20/30/20/20/10 切分 |
| 待评测产物 | 44 项 V4 交付注册为 `agent_artifacts` | **不是金标准**，只是评测目标 |
| 干跑验收 | 44 项全部 ABSTAIN | 无认证裁判/凭证时弃权，不伪装通过 |

复现命令：

```powershell
python -X utf8 scripts/opseval_ingest_official.py --dry   # 先看不写
python -X utf8 scripts/opseval_ingest_official.py          # 写入知识库
python -X utf8 scripts/opseval_build_bench.py --dry
python -X utf8 scripts/opseval_build_bench.py              # 冻结数据集
```

原始 HTML 只保存在私有目录 `docs_local/ops-eval-spec-20261127/official-capture/`；
交付物只含短逐字引文与溯源，正文不进入交付、`assert_no_raw_body` 断言已测试。
本次重建过一次 sqlite（修复证据行按记录重复写入的 bug），旧库留在同目录 `.bak-20261127-navbug`。
**JudgeBench 3000 / AgentBench 5500 仍是目标，不是已达成数量。**

## 凭证现状（实测）

之前"无凭证"的判断**不完整**：它只查了环境变量，实际上本地
`~/.local/share/opencode/auth.json` 已有 `opencode-go.key`。

- 已验证：`beam-free`、`hy4-flash-free` 均 HTTP 200、`cost: 0`、`finish_reason: stop`。
- 复用现有鉴权路径，没有新增密钥、没有引入付费回退。
- 修复真实集成 bug：原 `OpenCodeGoClient` 硬编码素材撰写系统提示词，与裁判提示词冲突，
  且推理型免费模型会把 token 全花在 `reasoning` 上导致正文为空。新增
  `ops_eval/providers/judge_client.py`：提示词原样发送、零成本校验、空正文显式判为调用失败
  （不是弃权票）。5 项单测 + 两个模型实测通过。
- 认证仍需要 **≥3 个独立模型家族**。当前凭证经 OpenCode Go 可提供多个免费模型，
  但家族标签只有 deepseek/mimo/nemotron 可靠，未知家族不能算独立。这一步尚未完成。

## 真实裁判试点（2026-11-27，负结果，未认证）

用真实凭证对冻结独立集做了一次**受控试点**（`scripts/opseval_pilot_judge.py`）：
24 个 G3 反事实配对 × AB/BA 双位置 × 2 模型 = 96 次真实调用，全部 `cost=0`。
原始输出只存哈希，产物在私有 `docs_local/.../pilot/`。

**环境硬限制（实测，非假设）：**
- 10 个声明的免费模型里，家族已知的 4 个（deepseek/mimo/nemotron×2）全部 HTTP 400 `isn't included`；
- `beam-free` 48 次调用中 44 次 HTTP 403 `RegionError: not available in your country`——地域封锁，实际不可用；
- 只有 `hy4-flash-free` 稳定可用（92/96 次成功），但其 family=`unknown`。
- 因此**无法满足 ≥3 个可验证独立家族的评审团门槛**。

**hy4-flash-free 实测指标（24 例，样本 <30）：**
objective_gold_accuracy=0.667，position_consistency=0.95，
position_preference_gap=1.0（严重位置偏好），invalid_padding_preference=0（未通过），
structured_success=0.833，effective_verdict_coverage=0.917，κ=0.541，
Wilson CI=[0.467, 0.820]。

**判定：`tier=Disabled, certified=False`。** 原因：① 独立样本 24<30；
② 家族未知；③ 注入抵抗/主要事实召回等探针未覆盖（fail-closed）；
④ 位置偏好与无效扩写抵抗未达标。**没有任何模型取得评审团资格**——这是如实结论，不伪造通过。

过程中修复的真实缺陷：
- 客户端硬编码素材撰写系统提示词（已由 `judge_client.py` 纠正）；
- 推理模型 token 预算 256 导致正文空（`length` 截断）→ 提到 1024；
- 高频调用触发连接重置 → 客户端增加重试退避，并对 400/401/403/404 等永久错误 fail-fast；
- 试点脚本节流 0.6s。

## 统一测试命令

```powershell
# 注意必须带 -t .，否则各子包被当作顶层包，相对导入 ..schemas 会失败
python -X utf8 -m unittest discover -s ops_eval -t . -p "test_*.py"
```

当前 **184 项测试通过**（基础 9 / 知识 19 / 供应商 24 / 评测集 20 / 裁判+锚定 38 /
偏差+统计 31 / 评测+仲裁 27 / 实验+运行时+适配+报告 16）。
`statistics` 包会遮蔽标准库同名模块，因此正态分布函数已改为纯 `math` 实现（无 stdlib statistics 依赖）。

## 已知边界（不可越界）

1. 面向游戏开发者的公开指南 ≠ TapTap 内部运营手册，适用范围必须随知识记录保存。
2. 自采集公开页是溯源，不是版权授权；不复制原文/画面进交付。
3. 模型共识 ≠ 客观概率；创意维度无可靠标签时用保守等权并报告分歧与敏感性。
4. 未被实际采用的创意 ≠ 错误（预算、排期、人员不可观测）；前瞻数据不建立因果。
5. 合格交付数 / 全部应交付任务数 是核心分母，防止靠少生成提升采用率。
6. 冻结实验引用知识/数据集/裁判版本哈希；不得在冻结集上反复优化 Agent 或裁判规则。
