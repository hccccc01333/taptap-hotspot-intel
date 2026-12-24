<p align="center"><img src=".github/readme/hero.svg" alt="TapTap Hotspot: Signal to evidence" width="100%"></p>

# TapTap Hotspot · 游戏热点情报

从公开讨论中发现游戏热点，核对来源，再把时间线、证据和疑点做成可以直接阅读的情报页。适合想快速判断一条游戏社区消息值不值得跟进的读者。

**TL;DR**：从公开讨论里发现值得跟的游戏热点，把来源、时间线、证据和疑点整理成可核对的情报页，再决定要不要做内容或增长。

**[打开在线演示](https://hccccc01333.github.io/taptap-hotspot-intel/)** · [直接看证据页](https://hccccc01333.github.io/taptap-hotspot-intel/?version=4&view=evidence) · [本地运行](#快速开始)

<img src="docs/assets/v4-showcase.png" alt="V4 证据展示页：来源、交付与评测" width="820">

先在证据页找一条情报，打开引用，分别看**原帖说了什么、哪些说法有其他来源支持、哪些还不能确认**。这里展示的是公开来源研究，不是 TapTap 官方数据，也不是已验证的增长收益。

<p align="center">
  <a href="https://github.com/hccccc01333/taptap-hotspot-intel/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/hccccc01333/taptap-hotspot-intel/ci.yml?style=flat-square&label=tests" alt="Tests CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-2ea44f?style=flat-square" alt="License: MIT"></a>
  <a href="https://hccccc01333.github.io/taptap-hotspot-intel/"><img src="https://img.shields.io/badge/demo-GitHub%20Pages-222?style=flat-square&logo=githubpages&logoColor=white" alt="Demo: GitHub Pages"></a>
  <a href="https://github.com/hccccc01333/taptap-hotspot-intel/releases"><img src="https://img.shields.io/github/v/release/hccccc01333/taptap-hotspot-intel?style=flat-square&label=latest%20release" alt="Latest release"></a>
</p>

<p align="center">
  <a href="requirements.txt"><img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+"></a>
  <a href="requirements.txt"><img src="https://img.shields.io/badge/FastAPI-0.110%2B-009688?style=flat-square&logo=fastapi&logoColor=white" alt="FastAPI 0.110+"></a>
  <a href="spatial/package.json"><img src="https://img.shields.io/badge/TypeScript-React%2019%20%C2%B7%20Vite%205-3178C6?style=flat-square&logo=typescript&logoColor=white" alt="TypeScript: React 19 + Vite 5"></a>
</p>

<p align="center">
  <a href="https://github.com/hccccc01333/taptap-hotspot-intel/stargazers"><img src="https://img.shields.io/github/stars/hccccc01333/taptap-hotspot-intel?style=flat-square&logo=github" alt="GitHub stars"></a>
  <a href="https://github.com/hccccc01333/taptap-hotspot-intel/forks"><img src="https://img.shields.io/github/forks/hccccc01333/taptap-hotspot-intel?style=flat-square&logo=github" alt="GitHub forks"></a>
  <a href="https://github.com/hccccc01333/taptap-hotspot-intel/issues"><img src="https://img.shields.io/github/issues/hccccc01333/taptap-hotspot-intel?style=flat-square&logo=github" alt="Open issues"></a>
  <a href="https://github.com/hccccc01333/taptap-hotspot-intel/pulls"><img src="https://img.shields.io/badge/PRs-welcome-brightgreen?style=flat-square&logo=git&logoColor=white" alt="PRs welcome"></a>
</p>

---

<a name="目录"></a>

<details>
<summary><b>目录</b>（点击展开）</summary>

- [这是什么](#这是什么)
- [五个交付入口](#五个交付入口)
- [架构一览](#架构一览)
- [V4.0 现在能做什么](#v40-现在能做什么)
- [界面预览](#界面预览)
- [快速开始](#快速开始)
- [验证与证据](#验证与证据)
- [项目结构](#项目结构)
- [边界与诚实说明](#边界与诚实说明)
- [版本生命周期](#版本生命周期)
- [文档地图](#文档地图)
- [贡献与反馈](#贡献与反馈)
- [Star History](#star-history)

</details>

---

## 这是什么

**一个面向 TapTap 内容与运营场景的个人开源 Agent 系统。**

它从公开热点线索出发，自主完成「发现来源 → 多来源取证 → 事件包 → 业务判断 → 情报 / 素材 / 增长创意交付 → 评测 → 策略提案」，并把每一步的证据、缺口与边界留在页面上。

- **不是** TapTap 官方项目，不使用任何内部业务数据；
- **不是** 一个只会写文案的 LLM 壳：研究、引用核验、交付检查、评测与回滚都是真实链路；
- **不宣称** 商业增长效果；它首先是一个可复现、可审计的 Agent 工程作品。

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

## 五个交付入口

| 入口 | 你会读到什么 |
| :--- | :--- |
| 🔥 **热点发现** | 谁发生了什么、一句话概括、近期传播依据；原帖标题不会自动变成结论 |
| 🧵 **事件跟踪** | 背景、时间线、讨论焦点、质疑与后续进展，附来源和待确认事项 |
| 🗂️ **情报档案** | 游戏变化、玩家问题、社区创作、市场动向与中立风险观察 |
| 🧰 **素材库** | 可编辑文案、脚本、表达模板或游戏改编，附使用场景、来源和边界 |
| 🌱 **增长创意** | 目标人群、创意切口、传播方法、TapTap 承接、用户动作与执行条件 |

> 情报、素材、创意**分别判断**：一个事件可以只有中立情报；负面、争议或关键风险未确认的事件，
> 不生成推广素材与增长创意，也不为了填满页面强行包装成机会。

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

## 架构一览

```mermaid
flowchart LR
    subgraph P["01 · 感知与获取"]
        A["热点 / 线索"] --> B["DeepSeek Search · Fetch · OCR"]
        B --> B2["Tool Router / 降级与恢复"]
    end

    subgraph R["02 · 自主研究"]
        C["问题规划"] --> D["缺口驱动 · 多来源取证"]
        D --> E["确定性引文核验"]
        E --> F["事件包 · 时间线 · 冲突候选"]
    end

    subgraph K["03 · 业务与交付"]
        G["业务知识 51 条 · KB01–KB12"] --> H["动态上下文选择"]
        F --> H
        H --> I["业务主 Agent：判断 / 委派"]
        I --> J["情报 · 素材 · 增长创意"]
    end

    subgraph Q["04 · 评测与学习"]
        J --> K2["OpsEval · 多裁判仲裁"]
        K2 --> L["失败归因 · 策略提案"]
        L --> M["受控实验 · 留出验证 · 回滚"]
    end

    B2 --> C
    M -. "只提案，不自动改生产" .-> H

    classDef sense fill:#0b3a4a,stroke:#4fd1c5,color:#d9fbff;
    classDef research fill:#0d2f52,stroke:#63b3ed,color:#e3f2ff;
    classDef business fill:#2b1f4a,stroke:#b794f4,color:#f0e7ff;
    classDef eval fill:#3a2c12,stroke:#f6e05e,color:#fff8d6;
    class A,B,B2 sense;
    class C,D,E,F research;
    class G,H,I,J business;
    class K2,L,M eval;
```

**一句话链路**：线索 → 研究 → 事件包 → 业务上下文 → 三类交付 → 评测 → 提案。
每一段都有独立的测试、证据目录与边界声明；失败原样保留，不补造。

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

## V4.0 现在能做什么

| 维度 | 实测状态 |
| :--- | :--- |
| 🏷️ **版本** | `v4.0.0`（2026-12-04 结项，架构冻结） |
| 🚦 **发布门禁** | personal **8/8**（G4 真人评审 waived / 未评估）；production **7/8** |
| 🔁 **端到端** | 一条命令完成线索 → 研究 → 事件包 → 交付；真实跑通「制作组通讯#70期」：**14/14 事实核验** |
| 📚 **业务知识** | **51 条**知识单元，覆盖 **KB01–KB12 全部 12 个知识包**；4 个公开案例、10 条需求观察 |
| 🧪 **V3/V4 对照** | **25 对**字段级对照（6 对生产历史 + 19 对 benchmark）；1 个官方公告完成 V3 同输入冻结重跑 |
| ⚖️ **真实裁判** | 12 条交付、DeepSeek 12 次调用、**10 条出分**、2 条解析失败原样保留；约 **¥0.085** |
| 🧱 **运行底座** | 调度状态机、重试/退避、崩溃恢复、`metrics.json` / `health.md`；回滚演练 **9/9** |
| 🌐 **网站默认入口** | **V4 交付首页（V4Home）**（2026-12-04 切换）；证据页 `?view=evidence`；V3 通过 `?version=3` 回滚 |
| ⏰ **每日运行** | `ArkIntelV4Daily` 已注册（每日 09:00，首次自动触发 2026-12-05）；V3 调度任务已停用，可回滚 |
| ✅ **测试** | knowledge **92** · scripts **420** · research **583** · release **24**；另有 acquisition **519** / agent_v3 **481** / ops_eval **299** / migration **123** |
| 🖥️ **生产后台** | **仍是 V3**（本地生产入口与 V3 数据库未迁移）；V4 交付全部 `draft / needs_review`，不自动发布、不迁移 |

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

## 界面预览

<p align="center">
  <img src="docs/assets/v3-growth-workspace.png" alt="V3 增长创意工作台" width="88%">
</p>

<p align="center">
  <sub>V3 增长创意工作台历史截图（2026-10-08），现通过 <code>?version=3</code> 回滚访问。数量与内容不代表今天的结果或质量结论。</sub>
</p>

<p align="center">
  <a href="docs/assets/v4-showcase.png">查看 V4 证据展示原图</a>
</p>

<p align="center">
  <sub>V4.0 证据页（<code>?version=4&amp;view=evidence</code>，2026-12-04 部署快照）：模块状态、知识库、交付、评测与发布门禁；网站默认入口是 V4 交付首页（V4Home），不是这张证据页。</sub>
</p>

<p align="center">
  <a href="https://hccccc01333.github.io/taptap-hotspot-intel/"><b>🖥️ 打开网站（默认 V4）</b></a> ·
  <a href="https://hccccc01333.github.io/taptap-hotspot-intel/?version=3"><b>↩️ V3 回滚入口</b></a>
</p>

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

## 快速开始

**环境**：Python 3.11+、Node.js 与 npm。浏览器工具与 Windows 中文 OCR 需另行配置；OCR 是本地识别，不是多模态大模型识图。

```bash
git clone https://github.com/hccccc01333/taptap-hotspot-intel.git
cd taptap-hotspot-intel
python -m pip install -r requirements.txt
cd spatial
npm ci
cd ..
```

在本机配置模型供应商密钥（支持 OpenAI / Claude / Gemini / Grok / DeepSeek / 千问 / GLM / Kimi / MiniMax / 豆包 / 硅基流动 / OpenRouter / Ollama 与自定义接口）。密钥只留本机，不填入前端、不提交仓库。

```bash
# 终端 1：本地后台（默认 8202）
python -m uvicorn webapp.main:app --host 127.0.0.1 --port 8202

# 终端 2：前端开发服务器（PowerShell）
cd spatial
$env:VITE_DEV_API_TARGET = 'http://127.0.0.1:8202'
npm run dev -- --host 127.0.0.1 --port 5182 --strictPort
```

打开 `http://127.0.0.1:5182/`（默认进入 V4 证据页）；需要回滚时加 `?version=3`。

<details>
<summary><b>V4 端到端运行与展示数据（可选）</b></summary>

```powershell
# 端到端研究（联网，需 DeepSeek 凭证）
python -X utf8 scripts/v4_e2e_run.py `
  --title "《明日方舟》制作组通讯#70期" `
  --urls https://ak.hypergryph.com/news/0799 `
  --event-type patch --event-id e2e_ark70 `
  --out data/v4/e2e/20261204

# 重新生成 V4 展示页 JSON
python -X utf8 scripts/export_v4_showcase.py
```

</details>

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

## 验证与证据

<table>
<tr>
<td width="50%" valign="top">

**工程验证**

- 全量测试：`knowledge 92 / scripts 420 / research 583 / release 24`
- 分层测试：`acquisition 519 / agent_v3 481 / ops_eval 299 / migration 123`
- CI 与 Pages 全绿；干净 worktree 复跑通过
- 发布清单：`release/v4.0.0-manifest.json`

</td>
<td width="50%" valign="top">

**质量与对照**

- A/B/C/D 四组：20 条 × 4 组、80 次调用
- V3/V4 影子对照：25 对字段级比较
- V3 官方公告冻结重跑：11 次调用，产出真实 event/creative/material
- 真实 DeepSeek 裁判：12 次调用、10 条出分

</td>
</tr>
</table>

```bash
# 门禁（个人口径 / 企业口径）
python -X utf8 scripts/v4_release_gate.py --profile personal     # 8/8，ready=true
python -X utf8 scripts/v4_release_gate.py --profile production   # 7/8，G4 阻断

# 测试
python -m unittest discover -s business_knowledge/tests -p "test_*.py"
python -m unittest discover -s scripts/tests -p "test_*.py"
python -m unittest discover -s research/tests -p "test_*.py"
python -m unittest discover -s release/tests -p "test_*.py"
```

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

## 项目结构

```text
agent_v3/            V3 业务主 Agent、研究子 Agent 与生产编排
acquisition/         V4 Acquisition Harness：工具路由、降级恢复、浏览器与出网隔离
research/            V4 自主研究：规划、取证、核验、事件包、上下文选择、策略提案
business_knowledge/  业务知识引擎：51 条单元 / 4 案例 / 10 需求观察
context/             事件版本、交付契约、参考库、审核状态
ops_eval/            OpsEval：评测、裁判运行器与多裁判仲裁
release/             发布门禁（personal / production）、人工评审与发布清单
scripts/             端到端、展示页、采集、评测与运维脚本
spatial/             React + TypeScript 工作台（V1/V2/V3/V4 展示页）
webapp/              FastAPI 查询接口与本地后台
runtime/             运行底座与调度
docs/                架构、实验、门禁、边界与逐版本记录
```

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

## 边界与诚实说明

> 这一节和上面的成果同样重要。项目刻意保留失败、缺口与未评估项。

**个人项目三条硬规则**（2026-12-04 起，页面与文档按此口径）：

1. **不造假**：展示页只读 `scripts/export_v4_showcase.py` 聚合的仓库证据；失败、缺口、0 条人工评审原样保留，不用占位数据补齐，不把「未跑」写成「通过」。
2. **标注未人工审核**：V4 交付全部 `draft / needs_review`，G4 为 0 条署名评审；页面常驻「机器检查，未人工审核」，文档不宣称业务有效或验收通过。
3. **可回滚**：网站默认入口 V4 保留 `?version=3` 一键回滚；代码回滚恢复 `spatial/src/main.tsx` 默认分支即可，无数据库迁移。

> 企业生产发布仍需 G4（≥10 条署名评审）；个人站点迁移不等于企业生产替换。

其余边界：

- **生产没有迁移**：本地生产后台与 V3 数据库仍是默认；V4 只做研究与影子输出，所有交付为 `draft/needs_review`。
- **不宣称增长效果**：没有真实商业投放、用户增长或收入实验；创意与素材只是候选。
- **公开页面 ≠ 转载许可**：知识单元与参考库只做结构提炼，原文留在本地忽略目录，不随仓库分发。
- **Graph 默认关闭**：两组对照未证明图谱的边际价值，`V3_GRAPH_MODE=on` 才启用。
- **模型与来源波动**：免费模型窗口、动态页、登录墙与 OCR 都会造成失败；失败原样保留，不补造。
- **展示页是静态快照**：默认入口 `V4Home` 只展示生成时刻的仓库证据，不是线上实时状态；V3 通过 `?version=3` 访问。

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

## 版本生命周期

<details>
<summary>展开 V3 / V4 回滚、迁移和验收状态</summary>

> **V4 为网站默认入口（2026-12-04 切换），V3 通过 `?version=3` 回滚**
>
> 打开网站即进入 **V4 交付首页**；证据页在 `?version=4&view=evidence`，V3 保留 `?version=3` 随时回滚。
> 本地生产后台与 V3 数据库**未迁移**，生产默认仍是 V3。
> `personal` 发布门禁 **8/8**（G4 真人评审 **waived**，保留未评估记录）；
> `production` 口径仍 **7/8**，**企业生产验收不适用**，企业生产发布仍需 G4。
>
> **统一迁移（V4 Unified Integration & Migration）进行中**：10 项迁移清单当前 **6 通过 / 4 部分 / 0 未完成**（只接管文本资产；TapTap 真人审批未进行），
> 逐项证据见 [V4.40 迁移验收复核](docs/V4.40-迁移验收复核.md) · [V4.41 第一阶段收尾](docs/V4.41-迁移第一阶段收尾.md)，审计底稿见 [V4.30 统一迁移审计](docs/V4.30-统一迁移审计.md)。

</details>

| 阶段 | 任务 | 状态 |
| :--- | :--- | :--- |
| **V4.0** | 冻结核心架构，个人口径正式结项 | ✅ 已完成（2026-12-04） |
| **V4.0.x** | Bug 修复、稳定性与 CI 抖动治理 | 进行中 |
| **V4.1** | 业务知识与交付质量优化 | 规划中 |
| **V4.2** | 新模型适配与能力对照 | 规划中 |
| **V4.3** | 自动化运行与策略优化 | 规划中 |
| **V5.0** | 只有出现重大架构创新时才考虑 | 不预设 |

> 后续版本号是生命周期建议，不是新的研发承诺；`V4.28` 是站点迁移的文档编号，不是新版本发布。

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

## 文档地图

| 想了解 | 从这里开始 |
| :--- | :--- |
| 这次发布了什么 | [V4.0 发布说明](docs/V4.0-发布说明.md) · [CHANGELOG](CHANGELOG.md) |
| 架构与模块落点 | [V4 架构冻结稿](docs/V4_ARCHITECTURE.md) · [里程碑复核](docs/V4-里程碑复核.md) |
| 发布门禁与回滚 | [V4.14 发布门禁](docs/V4.14-发布门禁.md) |
| 网站默认入口与回滚 | [V4.28 个人站点迁移与回滚](docs/V4.28-个人站点迁移与回滚.md) |
| V3/V4 对照 | [V4.13 影子对照](docs/V4.13-V3V4影子对照.md) |
| 知识引擎 | [V4.05 业务知识引擎](docs/V4.05-业务知识引擎.md) · [V4.25 知识包补全](docs/V4.25-知识包补全与官方参考库.md) |
| 事件与时间线 | [V4.16 事件引擎](docs/V4.16-事件引擎.md) · [V4.11 跨平台追踪](docs/V4.11-跨平台事件追踪.md) |
| 上下文与评测 | [V4.17 动态上下文](docs/V4.17-动态上下文选择.md) · [V4.10 OpsEval](docs/V4.10-OpsEval四组实验.md) · [V4.12 Adaptive](docs/V4.12-AdaptiveLearning提案.md) |
| 运行与回滚 | [V4.27 调度与回滚](docs/V4.27-V4运行调度与回滚.md) |
| V4 交付首页 | [V4.32 V4 业务首页](docs/V4.32-V4业务首页.md) |
| 迁移验收（10 项清单） | [V4.40 迁移验收复核](docs/V4.40-迁移验收复核.md) · [V4.41 第一阶段收尾](docs/V4.41-迁移第一阶段收尾.md) · [V4.30 统一迁移审计](docs/V4.30-统一迁移审计.md) |
| 迁移审计与 V3 接管 | [V4.30 统一迁移审计](docs/V4.30-统一迁移审计.md) · [V4.31 V3 资产接管](docs/V4.31-V3资产接管入口.md) |
| 评测主链与迁移轮 | [V4.33 评测主链与迁移轮](docs/V4.33-评测主链与迁移轮.md) |
| 重复链路冻结 | [V4.34 冻结计划](docs/V4.34-重复链路冻结计划.md) · [V4.39 冻结状态](docs/V4.39-旧链路冻结状态.md) |
| V3 继承台账 | [V4.36 V3继承台账](docs/V4.36-V3继承台账.md) |
| 上下文与事件主链 | [V4.37 上下文与事件主链接线](docs/V4.37-上下文与事件主链接线.md) |
| 人工晋升闭环 | [V4.38 人工晋升闭环](docs/V4.38-人工晋升闭环.md) |
| 人工审批门禁 | [V4.35 人工审批门禁](docs/V4.35-人工审批门禁.md) |
| V4 证据页 | [V4.18 V4.0 展示页](docs/V4.18-V4.0展示页.md) |
| V3 技术与历史编排 | [V3 技术栈与历史编排](docs/V3-技术栈与历史编排.md) |
| 实验方法与复现 | [V3 可复现对照实验](docs/V3-可复现对照实验.md) |
| 仓库状态 | [REPOSITORY_STATUS](REPOSITORY_STATUS.md) |

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

## 贡献与反馈

- **报问题 / 纠错 / 补证据**：开 [Issue](https://github.com/hccccc01333/taptap-hotspot-intel/issues)，写清页面地址与参数（如 `?version=4&view=evidence`）、实际结果和期望结果；有来源链接直接附上。
- **提改进**：欢迎直接发 [Pull Request](https://github.com/hccccc01333/taptap-hotspot-intel/pulls)。先开 Issue 对齐范围；Python 改动跑[验证与证据](#验证与证据)里对应层的 `unittest`，`spatial/` 改动跑 `npm run typecheck` 和 `npm run build`。
- **点个 Star**：如果这个项目帮你少翻了几条谣言，或更快看清一个热点，给个 ⭐ [Star](https://github.com/hccccc01333/taptap-hotspot-intel) 就是最直接的鼓励。
- **提交边界**：只提交公开来源与可复核材料；不要附带内部数据、个人信息或未授权转载的内容。

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

## Star History

<p align="center">
  <a href="https://star-history.com/#hccccc01333/taptap-hotspot-intel&amp;Date">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="https://api.star-history.com/svg?repos=hccccc01333/taptap-hotspot-intel&amp;type=Date&amp;theme=dark">
      <source media="(prefers-color-scheme: light)" srcset="https://api.star-history.com/svg?repos=hccccc01333/taptap-hotspot-intel&amp;type=Date">
      <img alt="hccccc01333/taptap-hotspot-intel Star History" src="https://api.star-history.com/svg?repos=hccccc01333/taptap-hotspot-intel&amp;type=Date" width="720">
    </picture>
  </a>
</p>

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

<p align="center">
  <sub>代码许可见 <a href="LICENSE">LICENSE</a>（MIT）。第三方报道、游戏画面、商标与素材不因代码许可而获得转载或商业使用授权。</sub>
  <br>
  <sub>这是一个个人开源项目，不是 TapTap 官方项目。</sub>
</p>

<sub>[Project icon · SVG](.github/readme/icon.svg)</sub>
