<p align="center">
  <img src="docs/assets/readme-hero.svg" alt="TapTap Hotspot Agent V4.0 — 从热点线索到增长创意的自主研究系统" width="100%">
</p>

<p align="center">
  <a href="https://hccccc01333.github.io/taptap-hotspot-intel/"><b>打开网站</b></a> ·
  <a href="https://hccccc01333.github.io/taptap-hotspot-intel/?version=4"><b>V4.0 展示页</b></a> ·
  <a href="docs/V4.0-发布说明.md">发布说明</a> ·
  <a href="docs/V4_ARCHITECTURE.md">架构</a> ·
  <a href="CHANGELOG.md">更新日志</a>
</p>

<p align="center">
  <a href="CHANGELOG.md"><img alt="version" src="https://img.shields.io/badge/version-4.0.0-087f8c"></a>
  <a href="https://github.com/hccccc01333/taptap-hotspot-intel/actions/workflows/ci.yml"><img alt="CI" src="https://github.com/hccccc01333/taptap-hotspot-intel/actions/workflows/ci.yml/badge.svg"></a>
  <a href="https://github.com/hccccc01333/taptap-hotspot-intel/actions/workflows/pages.yml"><img alt="Pages" src="https://github.com/hccccc01333/taptap-hotspot-intel/actions/workflows/pages.yml/badge.svg"></a>
  <img alt="python" src="https://img.shields.io/badge/python-3.11%2B-3776AB">
  <img alt="license" src="https://img.shields.io/badge/license-MIT-2ea44f">
</p>

> **V4.0 已正式结项（2026-12-04，个人开源项目口径）**
>
> 架构冻结，端到端自主研究、事件引擎、动态上下文、业务知识、评测与展示页全部落地。
> `personal` 发布门禁 **8/8**（G4 真人评审 **waived**，保留未评估记录）；
> `production` 口径仍 **7/8**，**企业生产验收不适用**，生产默认仍是 V3。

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
| **版本** | `v4.0.0`（2026-12-04 结项，架构冻结） |
| **发布门禁** | personal **8/8**（G4 真人评审 waived / 未评估）；production **7/8** |
| **端到端** | 一条命令完成线索 → 研究 → 事件包 → 交付；真实跑通「制作组通讯#70期」：**14/14 事实核验** |
| **业务知识** | **51 条**知识单元，覆盖 **KB01–KB12 全部 12 个知识包**；4 个公开案例、10 条需求观察 |
| **V3/V4 对照** | **25 对**字段级对照（6 对生产历史 + 19 对 benchmark）；1 个官方公告完成 V3 同输入冻结重跑 |
| **真实裁判** | 12 条交付、DeepSeek 12 次调用、**10 条出分**、2 条解析失败原样保留；约 **¥0.085** |
| **运行底座** | 调度状态机、重试/退避、崩溃恢复、`metrics.json` / `health.md`；回滚演练 **9/9** |
| **前端** | V3 工作台 + **V4.0 证据展示页**（`?version=4`），静态快照，不冒充实时 |
| **测试** | knowledge **92** · scripts **340** · research **561** · release **24**；另有 acquisition **519** / agent_v3 **477** / ops_eval **299** |
| **生产默认** | **仍是 V3**；V4 交付全部 `draft / needs_review`，不自动发布、不迁移 |

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

## 界面预览

<p align="center">
  <img src="docs/assets/v3-growth-workspace.png" alt="V3 增长创意工作台" width="88%">
</p>

<p align="center">
  <sub>V3 增长创意工作台历史截图（2026-10-08）。数量与内容不代表今天的结果或质量结论。</sub>
</p>

<p align="center">
  <img src="docs/assets/v4-showcase.png" alt="V4.0 证据展示页：架构、知识、交付、评测与门禁" width="88%">
</p>

<p align="center">
  <sub>V4.0 证据展示页（<code>?version=4</code>，2026-12-04 部署快照）：模块状态、知识库、交付、评测与发布门禁。</sub>
</p>

<p align="center">
  <a href="https://hccccc01333.github.io/taptap-hotspot-intel/"><b>🖥️ 打开网站</b></a> ·
  <a href="https://hccccc01333.github.io/taptap-hotspot-intel/?version=4"><b>🧭 打开 V4.0 展示页</b></a>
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

打开 `http://127.0.0.1:5182/`；想看 V4.0 证据页，加 `?version=4`。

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

- 全量测试：`knowledge 92 / scripts 340 / research 561 / release 24`
- 分层测试：`acquisition 519 / agent_v3 477 / ops_eval 299`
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

- **个人验收 ≠ 企业生产验收**：G4 真人运营评审按 personal 口径 waived，记录为「未评估」；
  企业生产发布仍需 ≥10 条署名评审。
- **生产没有迁移**：默认仍是 V3；V4 只做研究与影子输出，所有交付为 `draft/needs_review`。
- **不宣称增长效果**：没有真实商业投放、用户增长或收入实验；创意与素材只是候选。
- **公开页面 ≠ 转载许可**：知识单元与参考库只做结构提炼，原文留在本地忽略目录，不随仓库分发。
- **Graph 默认关闭**：两组对照未证明图谱的边际价值，`V3_GRAPH_MODE=on` 才启用。
- **模型与来源波动**：免费模型窗口、动态页、登录墙与 OCR 都会造成失败；失败原样保留，不补造。
- **展示页是静态快照**：`?version=4` 展示生成时刻的仓库证据，不是线上实时状态。

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

## 版本生命周期

| 阶段 | 任务 | 状态 |
| :--- | :--- | :--- |
| **V4.0** | 冻结核心架构，个人口径正式结项 | ✅ 已完成（2026-12-04） |
| **V4.0.x** | Bug 修复、稳定性与 CI 抖动治理 | 进行中 |
| **V4.1** | 业务知识与交付质量优化 | 规划中 |
| **V4.2** | 新模型适配与能力对照 | 规划中 |
| **V4.3** | 自动化运行与策略优化 | 规划中 |
| **V5.0** | 只有出现重大架构创新时才考虑 | 不预设 |

> 后续版本号是生命周期建议，不是新的研发承诺；不再为「看起来没做完」无限追加 V4.28/V4.29。

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

## 文档地图

| 想了解 | 从这里开始 |
| :--- | :--- |
| 这次发布了什么 | [V4.0 发布说明](docs/V4.0-发布说明.md) · [CHANGELOG](CHANGELOG.md) |
| 架构与模块落点 | [V4 架构冻结稿](docs/V4_ARCHITECTURE.md) · [里程碑复核](docs/V4-里程碑复核.md) |
| 发布门禁与回滚 | [V4.14 发布门禁](docs/V4.14-发布门禁.md) |
| V3/V4 对照 | [V4.13 影子对照](docs/V4.13-V3V4影子对照.md) |
| 知识引擎 | [V4.05 业务知识引擎](docs/V4.05-业务知识引擎.md) · [V4.25 知识包补全](docs/V4.25-知识包补全与官方参考库.md) |
| 事件与时间线 | [V4.16 事件引擎](docs/V4.16-事件引擎.md) · [V4.11 跨平台追踪](docs/V4.11-跨平台事件追踪.md) |
| 上下文与评测 | [V4.17 动态上下文](docs/V4.17-动态上下文选择.md) · [V4.10 OpsEval](docs/V4.10-OpsEval四组实验.md) · [V4.12 Adaptive](docs/V4.12-AdaptiveLearning提案.md) |
| 运行与回滚 | [V4.27 调度与回滚](docs/V4.27-V4运行调度与回滚.md) |
| 展示页 | [V4.18 V4.0 展示页](docs/V4.18-V4.0展示页.md) |
| V3 技术与历史编排 | [V3 技术栈与历史编排](docs/V3-技术栈与历史编排.md) |
| 实验方法与复现 | [V3 可复现对照实验](docs/V3-可复现对照实验.md) |
| 仓库状态 | [REPOSITORY_STATUS](REPOSITORY_STATUS.md) |

<p align="right"><sub><a href="#目录">回到目录 ↑</a></sub></p>

---

<p align="center">
  <sub>代码许可见 <a href="LICENSE">LICENSE</a>（MIT）。第三方报道、游戏画面、商标与素材不因代码许可而获得转载或商业使用授权。</sub>
  <br>
  <sub>这是一个个人开源项目，不是 TapTap 官方项目。</sub>
</p>
