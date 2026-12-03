# V4 官方参考库：双路径（自采集溯源登记 / 授权签名）与空库现状

## 当前状态（2026-11-27）

- 官方参考库有**两条合规路径**：① 运营方自采集公开官方页面 + 溯源登记
  （`self_collected_public` / `active_self_collected`）；② 权利方授权 + 独立签名 grant registry
  （`authorized_*` / `active`）。两条路径都只参考结构与节奏；**公开页面不是版权授权**，
  两条路径都禁止原文与图片。
- **自采集路径已实现，但真实库仍为空**：契约、构建脚本与单测已通过（task-1）；
  全项目 **88 份 `evidence.json`** 中合格官方账号/公告页面 **0 个**（task-2），未创建
  `data/v4/reference_libraries/official.self.json`，真实 `active_self_collected` 库没有建成。
  详见[自采集筛选与 dry-run 报告](<../docs_local/evaluations/v4-official-self-collect-20261127/README.md>)。
- 授权路径未启用：用户明确说明当前**没有授权**，`data/v4/reference_libraries/official.pending.json`
  仍是 `pending_authorization`、0 来源、0 模式，未被改动。
- 仓库中已有的 TapTap 公开观察样本仍只是公开观察，不是官方规范，也不会被任一路径自动升级为官方来源。
- 当前实现只提供元数据与溯源校验、自采集库构建、独立签名授权门控和结构模式登记；不包含官方文章、
  活动页、原文、图片或抓取结果。**不得据「路径已实现」宣称官方参考库内容已建成。**

## 路径一：自采集公开官方页面 + 溯源登记（已实现，真实来源为 0）

运营方用项目既有浏览器采集层自行采集**公开**官方账号/公告页面，由脚本从真实 `evidence.json`
派生溯源与纯结构描述。这条路径不需要授权签名，但公开可见不等于获得版权授权或批量采集许可；
仍受平台访问规则约束，不绕过登录/验证码，也不把社区帖、媒体编译页冒充官方来源。

契约（`context/official_reference_library.py`）：

- 库状态 `active_self_collected`，来源 `rights_status=self_collected_public`；必须同时有来源与结构模式。
- 来源 `provenance` 必须含 `page_version`、`capture_id`、`body_sha256`、`collected_at`、
  `collection_method`、`verified=false`、`source_account`；`verified` 只能是 false，采集溯源不是事实核验。
- `usage_boundary` 必须明确「仅参考结构」且「不得复制原文」；`active_self_collected` **不接受**
  grant registry 或 grant key 输入，不能靠签名把自采集页面升级为授权来源。
- 只登记 URL、标题、时间、结构与溯源；禁止 `raw_text`/`body`/`excerpt`/图片字段/令牌字段，
  模式禁止 `example_copy`/`sample_text` 等可复用成稿。

构建脚本 `scripts/v4_collect_official_references.py`（manifest schema `v4-official-collection-manifest-v0.1`）：

- `pages` 必须是非空数组；每项提供 `ref_id`、`source_type`、公开 HTTPS `url`、`source_account`、
  指向真实 `evidence.json` 的 `evidence_path` 与 `collection_method`
  （`public_browser_observation` / `public_http_observation`）。
- 脚本强制 manifest URL 与 `event.url`、`article.url` 一致，必须有
  `acquisition.captures[0].capture_id` 与非空正文；结构说明只派生行数、首行形式、标签行、
  数字行等**非逐字**描述；正文、原文句子与图片不写入库文件。
- 输出默认不覆盖（`--force` 才允许），在输出锁内原子写入；失败不改原输出，不联网、不抓取。
- 单测 `context/tests/test_self_collected_reference.py::test_collect_script_builds_library_without_raw_text`
  用合成样本覆盖「生成库不含原文」；与旧授权路径的兼容测试全部通过。

本次真实运行：88 份 evidence 中 0 个合格官方页面，manifest 的 `pages` 故意为空，dry-run 退出码 2
（`manifest.pages 必须是非空数组`），未生成任何库文件。社区帖、测试夹具、游戏档案里的
`official_account` 备注都不能充当真实自采集来源。

仅在人工确认官方身份并取得合格 evidence 后，才可构建自采集库：

```powershell
python -X utf8 scripts/v4_collect_official_references.py `
  --manifest <含合格页面的 manifest.json> `
  --output data/v4/reference_libraries/official.self.json
```

## 路径二：授权签名门控（当前未启用）

授权路径下，非空候选库不能仅靠自填 `rights_status` 或 `authorization_ref` 获得授权。导入时必须同时提供：

1. 候选来源 JSON；
2. 由运营方独立签名、且当前版本 SHA-256 被环境变量固定的 grant registry；
3. 仅存在于环境变量中的 HMAC 密钥。

候选来源的 `ref_id`、来源类型、URL、权限状态、授权方、授权时间、scope、授权证据 SHA-256 与到期时间必须逐字段匹配已签名 grant。registry 签名无效、grant 缺失、字段不匹配或授权过期，都会在写输出前拒绝。

HMAC 密钥要求：

- 至少 32 字节，由运营方独立保管；
- 只通过 `V4_OFFICIAL_REFERENCE_GRANT_KEY` 读取；
- 不写入仓库、候选 JSON、registry 或命令行参数；
- `V4_OFFICIAL_REFERENCE_REGISTRY_SHA256` 固定运营方当前 registry 文件摘要，旧版本不能用于绕过撤销；
- 直接调用 Python 校验 API 的可信调用方必须自行固定当前 registry；CLI 已强制文件摘要固定；
- 当前仓库不包含任何真实密钥、registry 摘要或真实授权。

## 允许与禁止

允许登记：

- 两条路径共同的：官方文章、官方活动、品牌内容、官方规范的公开 HTTPS 页面元数据（标题、URL、时间），
  人工撰写或由脚本派生的**非逐字**结构/节奏说明、适用关键词、不得复制项；
- 路径一（自采集）：`self_collected_public` 状态与 `provenance`（`page_version`、`capture_id`、
  `body_sha256`、`collection_method`、`collected_at`、`verified=false`、`source_account`）；
  公开页面只作结构参考，**不构成版权授权**；
- 路径二（授权签名）：授权证明编号、授权方、授权时间、用途范围、到期时间与授权证据 SHA-256；
- 仅结构授权的来源，其 `scope` 必须恰好为 `["structure_only"]`；被模式引用的来源还必须具有 `structure_only` 或 `derivative_work` 权限，仅 `quote`/`internal_reference` 不能派生模式。

禁止登记：

- `raw_text`、`raw_html`、`excerpt`、`content`、`body` 等原文字段；
- `image_data`、`image_base64`、`images`、`image_urls` 等图片字段；
- 本地文件路径、访问令牌、Cookie、原始授权响应或未声明嵌套字段；
- 模式中的 `example_copy`、`sample_text` 或任何可复用成稿；
- 带查询参数/片段的 URL，以及疑似 `access_token=`、`cookie:`、私钥头等标记；
- 把自采集公开页面标记为 `authorized_*`、伪造 grant，或把 `self_collected_public` 当作版权/复制授权；
- 把社区帖、媒体编译页、单元测试夹具或游戏档案里的人工备注冒充官方账号/公告页。

schema 采用字段白名单与长度上限。自由文本仍可能被人为写入复制内容，因此机械校验**不能证明语义上没有抄袭**；两条路径导入后都必须人工复核结构与实际用途。摘要只声明 `raw_content_fields_allowed=false`，不宣称已完成语义查重。

参考只迁移结构与节奏，不迁移原文、标题措辞、画面或活动奖励表述。生成内容仍须独立事实核查和人工审核。

## 路径二授权导入流程（当前未启用）

1. 权利方明确授权，并保留可审计的授权证明。
2. 运营方计算授权证明文件的 SHA-256，准备独立 grant registry。
3. 使用[授权清单签名 CLI](<../scripts/sign_official_reference_grants.py>)和独立环境密钥签名。
4. 人工填写候选来源元数据与结构说明；不要粘贴原文或图片。
5. 使用[官方参考库导入 CLI](<../scripts/import_official_references.py>)同时传入候选库、签名 registry 和环境密钥校验。
6. 人工复核授权范围、证据摘要和实际用途，之后才可把模式用于创意草稿。

初始化空骨架：

```powershell
python -X utf8 scripts/import_official_references.py --init data/v4/reference_libraries/official.pending.json
```

签名运营方授权清单（密钥不进入命令行）：

```powershell
$env:V4_OFFICIAL_REFERENCE_GRANT_KEY = '<独立运营方密钥>'
python -X utf8 scripts/sign_official_reference_grants.py --input grants.unsigned.json --output grants.signed.json
$env:V4_OFFICIAL_REFERENCE_REGISTRY_SHA256 = '<签名 CLI 输出的 registry_sha256>'
```

校验候选库：

```powershell
python -X utf8 scripts/import_official_references.py --check candidate.json --grants grants.signed.json
```

导入候选库：

```powershell
python -X utf8 scripts/import_official_references.py --input candidate.json --output data/v4/reference_libraries/official.json --grants grants.signed.json
```

输出文件默认不覆盖，并在输出锁内完成存在性检查与原子替换，避免并发覆盖；确需覆盖时显式加 `--force`。无效输入即使带 `--force` 也不会改动原输出。两个 CLI 都不访问网络，也不抓取页面。

## 最小授权元数据示例

以下是字段形状示例，不是真实授权，也不包含可用于导入的签名 registry：

```json
{
  "ref_id": "official_example",
  "source_type": "official_article",
  "title": "官方页面标题（仅元数据）",
  "url": "https://example.com/official/page",
  "observed_at": "2026-11-25T09:00:00+08:00",
  "rights_status": "authorized_structure_only",
  "authorization": {
    "authorization_ref": "AUTH-EXAMPLE-001",
    "granted_by": "权利方授权联系人",
    "granted_at": "2026-11-24T09:00:00+08:00",
    "scope": ["structure_only"],
    "evidence_sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  },
  "structure_notes": ["先给结论，再列要点，最后说明边界"],
  "usage_boundary": "仅内部参考结构；不得复制原文、标题或图片。"
}
```

签名 registry 中的 grant 还必须包含 `source_ref_id`、同一 URL、同一权限状态和同一证据摘要。授权路径下，模式必须引用库内已授权来源的 `ref_id`，`active` 库必须同时有来源与模式；自采集路径下，模式引用自采集来源，`active_self_collected` 必须同时有来源与模式且不接受签名输入。两条路径都没有真实来源时保持 `pending_authorization`（当前状态）。

## 验收边界

两条路径的契约、脚本、测试与空骨架可以完成代码验收，但**不能据此宣称官方参考库内容建设完成**：
当前真实库仍为空，`official.pending.json` 是 `pending_authorization`、0 来源/0 模式，
`official.self.json` 未创建。阶段 3 的正式退出仍需要至少一批真实、经人工确认官方身份的公开自采集页面
（带采集溯源）或经独立签名授权、并经人工复核的官方来源与模式；公开页面不构成版权授权，
原文与图片仍禁止入库。
