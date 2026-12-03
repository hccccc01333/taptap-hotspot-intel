# V4 运营验收代理评审（LLM-as-a-Judge，2026-11-27）

## 目的

个人项目不是 TapTap 运营，无法做真实人工验收。本方案让 LLM **扮演社区运营验收助理**，对两份交付做盲评比较，产出**代理信号**——不是批准、发布或生产晋升。

## 偏差控制（每项都有cite与实现）

| 偏差 | 处理方式 | 实现位置 |
| --- | --- | --- |
| 位置偏差（position bias） | 同一对候选按 AB / BA 两种顺序各评一次；把位置胜负映射回候选身份，**两序不一致的评审直接作废** | `context/ops_judge.py` `resolve_order` / `aggregate` |
| 长度偏差（verbosity bias） | 两份材料截断到**等长**（取较短者长度），提示明确「不因篇幅加分」，报告保留原长与截断标记供复查 | `length_neutral` / `build_prompt` |
| 自增强偏差（self-enhancement） | 评审模型不得等于任一候选的生成模型，命中即拒绝 | `aggregate` 的 `self_enhancement_guard` |
| 推理能力有限 | 五个维度逐项 1-5 分并各附一句基于材料的理由； winner 只取 A/B/tie；JSON 严格解析，非法输出作废 | `CRITERIA` / `parse_verdict` |
| 单模型偶然性 | 至少两个不同评审模型、两序一致且 **≥2/3 多数**才给出方向；否则 `abstain` | `aggregate` |

参考依据：

- Zheng et al., *Judging LLM-as-a-Judge with MT-Bench and Chatbot Arena*, NeurIPS 2023 — 记录 position / verbosity / self-enhancement 三类偏差及双向交换缓解：<https://arxiv.org/abs/2306.05685>
- Gu et al., *A Survey on LLM-as-a-Judge*, 2024–2025 — 可靠性需从一致性、去偏与多评审设计共同保证：<https://arxiv.org/abs/2411.15594>

## 运行

```powershell
# 离线演示（不联网、无凭证、桩评审）
python -X utf8 scripts/v4_ops_judge.py --a data/v4/deliveries/A/delivery.json --b data/v4/deliveries/B/delivery.json --models judge-alpha,judge-beta --out report.json

# 真实评审（需 OPENCODE_API_KEY；评审模型不能等于生成模型）
python -X utf8 scripts/v4_ops_judge.py --a ... --b ... --live --models step-5-preview-free,longcat-2.5-free
```

默认离线，不会在没凭证时误触发联网。`--live` 走 OpenCode Go 接口，评审系统提示与业务稿草稿提示分离。

## 诚实边界

- 评审输出是**代理偏好**，不是事实核验；引文是否逐字支持、正文是否属实仍需证据链本身保证。
- `decision=A/B` **不等于**批准、发布、`needs_review` 放行或生产晋升；报告内 `authorization` 固定为未批准、`production_default=V3`。
- 当前环境无模型凭证，**只跑过离线演示桩**（`docs_local/evaluations/v4-ops-judge-demo-20261127/`）；真实模型评审尚未执行，不能声称「LLM 验收已通过」。
- 测试：`context/tests/test_ops_judge.py` 11 项；全量 118 + 138 项通过。

## 待办（有凭证时）

1. 用真实免费模型跑一次两候选盲评，记录一致率与被拒原因；
2. 若两模型分歧或位置不一致，按规则 `abstain`，不强行选边；
3. 把代理信号写入交付索引的 `proxy_judgment` 字段，与 `needs_review` 并列展示，不覆盖人工状态。
