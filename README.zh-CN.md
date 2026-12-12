# Delegate 中文指南

[English](README.md) · [完整安装手册](docs/INSTALL.zh-CN.md) · [AGY 配置](docs/ANTIGRAVITY.zh-CN.md) · [更新记录](docs/CHANGELOG.md)

Delegate 让 **Claude Code、Codex、Antigravity（AGY）和 DeepSeek Harness（DSH）** 的主会话把任务交给其他模型执行。主会话负责确定目标、补充要求和验收。子任务可以独立运行，报告和验收证据保存在本机，方便稍后继续。

## 先选主会话

在 Linux 上准备 Python 3.12+，登录准备使用的执行端。首次安装时，只需选择你发起任务的那一行。

| 主会话 | 首次安装 |
| --- | --- |
| Claude Code | 在终端运行下方两条插件命令 |
| Codex | 在仓库内运行 `python3 scripts/install-hosts.py codex` |
| Antigravity（AGY） | 在仓库内运行 `python3 scripts/install-hosts.py antigravity` |
| DeepSeek Harness（DSH） | 初始化对应配置后，在仓库内运行 `python3 scripts/install-hosts.py dsh --dsh-profile web` |

Claude Code 用户运行以下命令，再打开新会话。

```sh
claude plugin marketplace add LianguangXue/delegate
claude plugin install delegate@local-delegation --scope user
```

其他三个宿主先克隆仓库，再执行表中对应命令。安装后保留仓库，让宿主重新加载 MCP 配置。

```sh
git clone https://github.com/LianguangXue/delegate.git
cd delegate
```

Claude Code 中用 `/delegate status` 查看状态，`/delegate on` 开启自动委派，`/delegate off` 关闭。新安装默认关闭自动委派。只想试一次时可以直接使用 `/delegate run`。其他宿主通过 `delegate_host` 注册一次，后续沿用返回的 `session_id`。[各宿主配置与升级](docs/INSTALL.zh-CN.md)

## 第一次委派

在装好插件的 Claude Code 会话中，可以直接输入一条只读任务。

```text
/delegate run agy-advisor 阅读 README.md，从新用户视角找出三个安装障碍，给出对应章节和改写建议。
```

在已安装 Delegate 的 AGY 会话中，也可以用自然语言派发任务。

```text
请用 Delegate 的 codex-reviewer 只读复核当前改动，按严重程度列出问题和文件行号。完成后请收取报告并核对证据。
```

### 在命令行区分两个方向

`--host` 指发起任务的主会话，`ask` 后的第一个参数指定执行端。在有对应宿主会话身份的终端中，从项目根目录执行。下面的两条命令各自会启动一次真实任务。

```sh
# AGY 主会话请 Codex 复核
delegate-agent ask codex-review "检查 README.md 的安装步骤是否完整" \
  --host agy --operation read --request-id install-review-1 --files README.md

# Codex 主会话请 AGY 复核
delegate-agent ask agy "从新用户视角检查 README.md 的中文说明" \
  --host codex --operation read --request-id chinese-review-1 --files README.md
```

只看选型建议时用 `delegate-agent advise "复核安装说明" --host agy --files README.md`。主会话可以用 `delegate_catalog` 查已启用角色和可用模型。AGY 作为执行端需要已登录的 `agy` CLI，用 `agy models` 核对当前账号的模型。默认手动角色为只读的 `agy-advisor` 和使用隔离工作树的 `agy-builder`。[AGY 双向用法与自动分发](docs/ANTIGRAVITY.zh-CN.md)

## 怎样控制额度与权限

- **模型选择**。使用 `auto` 时说明任务范围、风险、是否要运行测试。Codex 可用 Terra 处理简单任务，Sol 处理日常工作，符合升级条件的复杂任务可选 `gpt-6.3-astra`。指定模型和 effort 时仍需符合账号目录与角色限制。[路由策略](docs/ROUTING.zh-CN.md)
- **额度归属**。Codex 子任务使用对应的 ChatGPT 账号，AGY 使用原生登录账号，Claude 或 DeepSeek 使用配置的账号。主会话收取、阅读与验收也会消耗额度。不同服务的 token 数不能直接换算成订阅额度。
- **未提交文件**。写任务默认在隔离工作树执行。用 `required_files` 声明必读文件，用 `source_inputs` 指定需要带入的草稿，或按需启用 `snapshot_required_files`。提交权限需单独授权。[输入与快照](docs/INPUTS.zh-CN.md)
- **避免重复派发**。回执丢失时沿用相同的 `request_id` 和任务参数。新任务换新 ID。用 `delegate-agent doctor` 查看版本以及近七天建单前校验拒绝的分类和覆盖数。

## 收取、验收和继续工作

1. 长任务可指定 `notify=true`。收到 `arm_background_wait` 时，在宿主后台执行回执中的 `wait_command`，把 `wait_stdin` 作为 JSON 标准输入。等待器已运行时等通知即可。
2. 完成后按 `next_result_call` 收取结果。长报告可读 `result_file`，分页时跟随返回的下一页调用。核对证据后用 `delegate_job(action="verify")` 记录验收。报告正确指出缺陷时，可接受报告并将被评对象标为 `needs-work`。[结果交付](docs/RESULTS.md)
3. 配置持久调度后，可使用 `resume_job`、新的 `request_id` 和 `wake_mode="auto"` 继续原任务。原生会话无法核实时可用检查点继续。用 `delegate-agent history-repair` 预览待归档的子对话。[持久调度、唤醒与归档](docs/LIFECYCLE.zh-CN.md)
4. 要让子任务按多轮验收推进，参阅[持续任务与循环](docs/PERSISTENT.zh-CN.md)。需要在不同主会话间复用证据、提问和接收回复时，可接入 [AM 跨会话协作](docs/CONSULTATION.zh-CN.md)。
