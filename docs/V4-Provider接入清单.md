# Provider 真实接入清单（2026-12-03 更新）

## 当前状态

- **DeepSeek：已按官方文档接入 Search / Fetch / OCR**，2026-12-03 完成一次真实冒烟：

  | 能力 | 本次实测 | 结果 |
  | --- | --- | --- |
  | Search | `明日方舟 新活动`，count=3 | HTTP 200，3 条候选，4.6 s |
  | Fetch | `https://arknights.jp/news/4977` | HTTP 200，1,960 字符正文，证据 `verified=False`，0.7 s |
  | OCR | 1 页合成 PNG（中英文），`text_recognition` | HTTP 200，63 字符，`finish_reason=stop`，2.9 s |

- 样本与运行记录：`docs_local/evaluations/deepseek-provider-20261203/`（不入库，只作本地回放）；
  可重复的冒烟脚本：`scripts/deepseek_provider_smoke.py`（联网，手动运行）。
- **其余供应商仍未接入**：本地 HTTP、Playwright 等仍是骨架；fake provider 只用于测试。
- **已接入 ≠ 可用性结论**：一次冒烟只证明链路与参数对齐，不证明游戏站点读取成功率、内容质量或
  「DeepSeek 是最优供应商」。

## 1. 前置条件（缺一不可）

| 条件 | DeepSeek 现状 |
| --- | --- |
| 官方文档 | ✅ 2026-12-03 按官方 Search / Fetch / OCR 文档实现（端点、字段、错误码、计费口径） |
| 可用凭证 | ✅ `DEEPSEEK_API_KEY`（环境变量或 Windows 注册表；不写进代码、不提交仓库） |
| 可直连公网 | ✅ 2026-12-03 实测 `api.deepseek.com` 可达 |
| 录制样本 | ✅ 3 组成功样本已录制；四类失败响应仍用合成载荷测试，**尚未录制真实失败样本** |

## 2. 端点核对项（DeepSeek 已填写）

| 能力 | 方法与完整路径 | 鉴权 | 必需参数 |
| --- | --- | --- | --- |
| Search | `POST /v1/tools/search` | `Authorization: Bearer <key>` + `Content-Type: application/json` | `query`（1–128 字符，不能全空白） |
| Fetch | `POST /v1/tools/fetch` | 同上 | `url`（≤8192，HTTP/HTTPS，含 host，不带用户名密码） |
| OCR | `POST /v1/tools/ocr` | `Authorization: Bearer <key>`，`multipart/form-data` | `file`（带文件名）、`purpose`（`text_recognition` / `rich_layout_recognition`） |

- **Search 可选参数**：`count`（1–50，默认 10）、`ori_question`、`localization`、`need_content`。
- **返回结构**：Search → `results[]`（`title`、`url`、`snippet`、`summary`、`content`、`site_name`、
  `site_icon`、`date`、`authority`、`rerank_score`）；Fetch → `{title, content}`；
  OCR → `{object: "ocr.result", page_count, pages[{index, text, finish_reason}], usage}`。
- **错误结构**：OpenAI 兼容 `{error: {message, type, param, code}}`；OCR 在识别开始后（HTTP 200）
  也可能返回 error 对象，必须继续检查。
- **限额与计费**：Search QPS 100、Fetch QPS 25、OCR 账号级并发 15；Search / Fetch 各 5 元 / 1000 次
  成功请求，OCR 1.5 元 / 1000 页；失败、无结果、超时不计费。OCR 单文件 ≤100 MiB、≤1000 页。
- **内容政策**：只读接口；不绕过站点策略，不自动登录，不规避限流。

## 3. 录制样本要求

已录制（`docs_local/evaluations/deepseek-provider-20261203/`）：

```
search_ok.json    # 3 条真实候选（公开页面 URL）
fetch_ok.json     # 完整 Markdown 正文 + 标题
ocr_ok.json       # ocr.result，1 页，含 usage
summary.json      # 本次运行状态、耗时、成本口径与尝试链
```

仍缺：`search_empty.json`、`fetch_too_long.json`、`error_auth.json`、`error_rate_limit.json`、
`error_timeout.json` 的真实响应。失败分支目前由合成载荷覆盖（`acquisition/providers/tests/test_providers.py`），
不能把它当作真实失败样本已经录制。

## 4. 解析与错误映射（已实现）

1. **不猜字段**：`title` / `url` / `content` / `pages[].index` 等缺失或类型不符即 `failed`，
   不用 `get(...) or ''` 静默吞掉；
2. **错误映射到统一状态**：鉴权失败/限流/超时/额度不足 → `failed`（附 HTTP 状态、供应商 code 与 message）；
   凭证缺失 → `unavailable`；搜索无结果 → `ok` 且 `items=()`；Fetch 正文为空 → `failed`；
3. **429 不重试**：直接返回失败并记录，不自动 sleep 重试（避免拖垮批次）；
4. **OCR 截断**：`finish_reason=length` 的页仍返回 `ok`，但 `error` 带「文本不完整」提示、
   `cost.truncated_pages` 计数——调用方不得把它当完整正文；
5. **不绕过限制**：不自动登录、不绕过验证码、不规避限流。

## 5. 证据与核验约束（不可协商）

- 供应商返回正文 → `Evidence(verified=False)`，版本为 `sha256:` 内容哈希；
- 搜索候选不产出证据，只作为来源，由调用方逐条 fetch；
- 原生深度搜索/摘要类结果**只作待核实线索**，必须回到原始证据才能进入交付；
- 供应商成本进入账本，但不参与质量评分。

## 6. 接入后的验证步骤（DeepSeek 按顺序完成）

1. **离线回放**：✅ 用录制的真实样本回放 Search / Fetch / OCR 解析，并断言证据契约；
2. **fake 对照**：✅ 路由/降级测试仍走 `FakeProvider`，与真实 Provider 行为对齐；
3. **真实冒烟**：✅ 1 次 search + 1 次 fetch + 1 次 OCR，记录延迟、字符数、状态码；
4. **证据链检查**：✅ Fetch 结果转证据后 `verified=False`、版本为内容哈希、note 含 provider；
5. **失败留痕**：✅ 首轮 Fetch 以 30 s 超时失败（`ReadTimeout`），已放宽默认 fetch 超时到 90 s
   并在 `summary.json` 保留尝试链；不挑选样本；
6. **不晋升**：✅ 接入成功不等于策略有效；V4 仍是实验层，未替换任何生产职责。

## 7. 文档与代码落点

| 事项 | 位置 |
| --- | --- |
| 协议与结果结构 | `acquisition/providers/base.py` |
| 注册与可用性 | `acquisition/providers/registry.py` |
| 路由/降级/预算 | `acquisition/providers/tool_router.py` |
| 证据适配 | `acquisition/providers/evidence_adapter.py` |
| 真实供应商实现 | `acquisition/providers/deepseek.py` |
| 真实冒烟脚本 | `scripts/deepseek_provider_smoke.py` |
| 研究循环接入 | `research/provider_source.py` |
| 来源发现 | `research/discovery.py` |

## 8. 不能说的（当前）

- 不能说任何供应商在游戏网站上的读取成功率——只有一次冒烟，没有抽样与对照；
- 不能说 DeepSeek 是最优供应商——没有对照实验；
- 不能说 OCR 识别准确率——只有 1 张合成图、1 页；
- 不能把 fake provider 的测试通过当作接入完成；
- 不能把「账户充值 9 元」当成长效额度结论，余额与限额以供应商接口为准。
