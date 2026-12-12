# Antigravity（AGY）主会话与子任务

[中文首页](../README.zh-CN.md) · [完整安装手册](INSTALL.zh-CN.md)

| 你的目标 | 准备工作 | 命令示例 |
| --- | --- | --- |
| 在 AGY 中委派给 Codex | 克隆 Delegate，在仓库里执行 `python3 scripts/install-hosts.py antigravity`，重新加载 AGY 的 MCP 配置 | `delegate-agent ask codex-review "检查 README.md" --host agy --request-id agy-review-1 --files README.md` |
| 在 Codex 中委派给 AGY | 在 Codex 安装 Delegate，登录 AGY 并运行 `agy models` | `delegate-agent ask agy "检查 README.md" --host codex --request-id codex-review-1 --files README.md` |

安装脚本使用全名 `antigravity`。命令行的 `--host agy` 指当前主会话，`ask agy` 指由 AGY 执行。只把 AGY 用作执行端时，在发起委派的宿主配置 Delegate 即可。先在相应宿主中运行 `delegate-agent advise "检查 README.md" --host agy --files README.md` 可预览 AGY 主会话的选型建议。

## 选择执行账号

已有 Claude Switch Bridge 且本机安装目录为 `~/cc-switch` 时，用 `claude-switch antigravity-list` 核对扩展账号及其 CLI 登录状态。配置示例：

```text
delegate_configure(section="providers", name="antigravity", value={"agy_account":"extension"})
```

- `extension` 跟随 Bridge 核实的 Cursor 扩展当前登录。新任务使用新身份，已登记任务在身份变化时拒绝跨账号启动。
- `alias:NAME` 固定使用 Bridge 中名为 NAME 的独立账号。
- `cli` 使用原生默认 CLI，也是未配置此字段时的兼容行为。

可在 `delegate_catalog(provider_name="antigravity", refresh=true)` 查看 `account_alias`。跟随和固定模式复用 Bridge 选定的官方 CLI 与隔离目录，账号无法核实时停止派发。原生续跑要求同一账号和归档目录。此设置仅影响 Delegate 的 AGY 执行端。

## 只使用订阅额度

Delegate 0.35.6 起，AGY 子任务使用会话级 `--settings '{"useG1Credits":false}'`，禁止订阅耗尽后回退到 AI credits。个人交互会话沿用自己的设置。使用 `agy usage` 查看当前 CLI 账号的额度和重置时间，`agy models` 只列模型。Gemini 的 Carbon、Neon、Hydrogen 和编排器共享 Gemini 窗口，Claude/GPT 另计。

自动计划跳过达到保留线的模型组，显式指定的任务会返回受限窗口和重置时间。等待重置后再检查，避免同组内重复尝试。启动前重新读取原生额度。原生用量未知时仍强制关闭积分回退；需要支持该设置的 AGY CLI。[原生设置说明](https://antigravity.google/docs/settings/)

## 原生 CLI 与账号

2026-12-01 核对。Google 额外条款第 6 条及 FAQ 明确允许其他 harness 通过受支持的原生接口调用未经修改的 Antigravity，包括 `agy -p`。Delegate 让原生 CLI 完成整个子任务并返回结果。凭证留在官方运行时。直接使用 Antigravity 凭证接原始推理端点、将其用作裸模型代理、多人池化或转售个人权益，仍在条款禁止范围内。企业账号另受管理员接受的条款约束。[Google 额外服务条款](https://antigravity.google/terms) · [Google FAQ](https://antigravity.google/docs/faq/#can-i-use-antigravity-cli-headless-mode-from-another-harness-or-share-accounts)

## 建议从只读开始

先用 `agy models` 确认可用模型，再设置角色。Gemini 4 Hydrogen 是轻量档，适合边界清晰的维护、整理和文案。Carbon Medium 适合一般文案与方案复核，Neon High 留给真正复杂的独立第二意见。Carbon 和 Neon 取决于账号方案。[Google 模型文档](https://antigravity.google/docs/models/)

将下面的字段用于 `delegate_configure(section="agents", name="agy-advisor", value=...)`。新安装默认仍保留手动 AGY 角色。已有配置可保留自己的模型 allowlist，按实际目录调整下面的值。

```json
{
  "enabled": true,
  "automatic": true,
  "automatic_workflows": ["copy-ux", "dual-plan"],
  "models": ["gemini-4-hydrogen-medium", "gemini-4-carbon-medium", "gemini-4-neon-high"],
  "efforts": ["medium", "high"],
  "default_model": "gemini-4-carbon-medium"
}
```

只有这两个工作流且工作区为只读时，该角色才参加自动计划。Antigravity 宿主的自动计划会用其他后端提供互补视角。缺少原生可用模型目录时，规划和启动会跳过该账户。配额百分比未知时按未知处理。确认后回执的 `selection` 会解释实际选择。

```sh
delegate-agent ask auto "复核这段提示文案是否容易理解" --workflow copy-ux --operation read --request-id copy-review-1 --files docs/subject.md
delegate-agent ask agy "就下面的已知事实提出独立方案" --blind --request-id plan-review-1 --model gemini-4-neon-high --effort high
```

写任务可显式选择 `agy-builder`，从 Hydrogen Medium、隔离 worktree 和最小写入范围开始。仓库测试、回放、合并前风险复核继续按任务能力选 Codex 或原配置中的后端。有价值的评审发现应记录为报告 `accepted`，再单独写 `subject_verdict`。

状态保留原生 AGY 用量。输入与缓存重叠口径不明确时，常规用量及 AM 覆盖率保留未知。用 AM「最近 7 天」对照已验收工作项数、非缓存用量和耗时，按相近风险和任务类型比较。

Carbon Medium 对应 `gemini-4-carbon-medium` 和 `effort=medium`。CLI 省略 effort 时会采用该变体的档位。只读评审的 `cwd` 应覆盖需要读取的文件，并在 `required_files` 中列出必读材料。简报引用其他目录中的文件时，可把获准分享的关键摘录直接放进简报，或选择能覆盖所需文件的项目目录。若 AGY 返回空正文，Delegate 会将任务标记为失败，保留会话 ID、可用的用量和被拒操作，便于主会话判断是否值得再派。
