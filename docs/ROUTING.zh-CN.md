# 按子任务自动选模型与零 Token 协同分流（0.28）

0.28 在 0.24 能力／额度选型基础上，新增 **4×4 全平台互调矩阵**（Claude、Codex、Antigravity/Gemini、DSH/DeepSeek）与**零额外模型 Token 的确定性协同顾问（`advisory`）**。详见 [额度与智能一起编排](ORCHESTRATION.zh-CN.md)。

## 4×4 跨宿主角色分工与零 Token 规则（0.28）

任意主控（`claude`、`codex`、`antigravity`/`agy`、`dsh`）均可通过 MCP 或一行 CLI（`delegate-agent advise` / `delegate-agent ask`）调度四类后端：

| 协同场景（`workflow`） | 零 Token 调度规则 | 推荐角色 / 模型 / effort |
| --- | --- | --- |
| 小改动盈亏线（`estimated_lines<=40`） | `<=40` 行修改、修审查意见、前后端紧耦合联调、或主控本就是该领域最佳模型（如 Claude 做纯前端视觉）直接主控自做，避免交接成本倒挂 | `keep_inline`（0 worker） |
| 大方案独立盲审（`dual-plan`, `blind_context=true`） | 主控自己出一份，同时后台派 `agy-advisor`（若主控已是 Antigravity 则派 `claude-reviewer`/`codex-reviewer`）；**只传用户原话与核实过的代码事实，禁止传主控草稿**，合并前核验 `[speculative]` 项 | `agy-advisor`（只读，`--blind`） |
| 界面文案与交互润色（`copy-ux`） | 主控先实现一版，再请 `agy-advisor` 去 AI 腔润色，主控核对业务事实后采纳 | `agy-advisor`（只读） |
| 接口已定死的独立后端／算法（`backend-module`） | 仅派发接口与验收明确的独立模块；简单用 `gpt-6.1-terra` `low`，常规用 `gpt-6.2-sol`/`gpt-6.1-sol` `medium`/`high`，**`astra` 严格限真 `complex`（`escalate=true`）** | `codex-builder`（隔离 worktree） |
| 合并前门禁审查（`gate-review`, `review_gate=true`） | 优先 `gpt-6.2-sol` 默认 `high`（仅触及钱／账单／鉴权／权限／登录／外发消息／发布配置等敏感路径升 `xhigh`）；严格区分 `BLOCKING`（算错钱、丢数据、越权、错发外部消息、可复现崩溃）与 `ADVISORY`，**最多审 2 轮**（`>=2` 轮未过升级交由用户拍板） | `codex-reviewer`（`--review-gate`） |
| 批量低成本任务（`bulk-cheap`） | 明确机械整理、文档或探索任务默认使用 `deepseek-flash`（除非显式要求或复杂升级，不选 `v4-pro`）或 `claude-explorer`（`haiku`） | `deepseek-*` / `claude-explorer` |

一行命令速查（零 JSON heredoc 开销）：

```sh
delegate-agent advise "重构撮合结算模块" --host claude --workflow backend-module --lines 180
delegate-agent ask agy "独立给出缓存一致性架构方案" --host claude --blind
delegate-agent ask codex-review "合入前门禁审查" --host antigravity --review-gate --files plugins/delegate/scripts/service.py
```

你可以直接描述目标，让 Claude 在当前轮分析每个子任务后调用 delegate。
不需要你逐项指定模型，也不额外启动一个模型来做分类。新调用指引和 SessionStart
hook 都要求主 agent 先评估再分发；插件根据结构化评估执行选择，而不是数关键词、
按提示长度判断难度，或把整个项目的复杂程度复制给每个子任务。

## 当前分工

| 子任务特点 | 初始偏好 | 通常 effort |
| --- | --- | --- |
| 极小查找、一个直接回答 | 主会话完成 | 不启动 worker |
| 范围明确、低风险的执行、机械修改 | Terra；需要 shell 时使用有执行工具的角色 | low |
| 范围明确的文件整理、提供材料后的文档处理、有界只读检查/复现 | DeepSeek Flash／Terra | low |
| 信息缺口较大但低风险的调研、文档/配置核查 | Sol（不升级 Astra） | medium |
| 日常实现、常规评审、一般调试 | Sol（跨模块调试/评审或 replay 验证升至 high） | medium／high |
| 架构、高正确性风险、很高不确定性、系统层工作 | Astra | high |

这些是工作流偏好，不是本机跨模型跑分或速度排名。同档可行候选仍考虑观察到的
开销与额度；优先模型无容量时只考虑允许池内满足要求的候选，不开启手动账号。
新模型仍需目录支持、角色白名单及足够额度。显式指定模型／effort 时保留你的选择。

官方资料将 Terra 用于明确且可核查的工作，Sol 用于常规或成本敏感的工作，Astra
用于要求高的任务：[OpenAI 模型选择](https://developers.openai.com/api/docs/guides/model-selection)、
[Work／Codex 模型说明](https://learn.chatgpt.com/docs/models)。本插件中的 DeepSeek
分工来自用户工作流偏好，并未据此宣称与 Astra 等价或实测更快。

## Claude 在调用时分析什么

`task_profile` 包含以下必需字段，主 agent 在原有分析中填写即可：

- `kind`：lookup／documentation／mechanical／implementation／review／debugging／architecture／research。
- `scope`：bounded／cross-module／system。
- `uncertainty`：low／medium／high，指解决问题需要的推理与不确定性。
- `risk`：low／medium／high，指做错的影响与正确性要求。
- `validation`：inspection／tests／replay。

可选 `reasoning`（low／medium／high，深层权衡/算法推理可设为 `high` 触发 `high` effort 而不强制升高模型档位）、`requires_shell` 和最多 600 字符的 `reason` 解释该评估。如果缺少必要输入，
先澄清或复用已有证据，不要把缺信息的任务直接交给昂贵模型碰运气。

```json
{
  "agent": "auto", "model": "auto", "effort": "auto",
  "operation": "write", "work_item": "focused-fix",
  "task_profile": {
    "kind": "implementation", "scope": "bounded",
    "uncertainty": "medium", "risk": "medium", "validation": "tests",
    "reason": "修改范围已知，需要实现并运行回归"
  },
  "notify": true
}
```

这是加入原有 task／acceptance／cwd／rationale／session_id 等参数的片段；
模型通常会选 Sol／medium。无需再填复杂度，也可写 `complexity="auto"`。
显式复杂度是最低要求，高风险评估不能被一个 `simple` 标签压低。

清晰、低风险、范围明确的 lookup／documentation／mechanical 使用快档；
中等不确定性或风险、跨模块、常规实现／评审／调试／研究至少使用日常档；
例外是 bounded、低风险、低不确定性且 validation=tests 的明确小改动，可用快档执行并测试；
高风险、高不确定性、系统范围或架构工作使用复杂档。具体领域仍由主 agent
理解：例如核对几处文档链接不等于设计评分公式，运行已给定脚本也不等于推导算法。

复杂项目里的机械步骤可用快档，且不会改写主任务 ledger 的原复杂度。省略 profile
时兼容原有显式／继承复杂度，信息不足不会擅自降档。每个 work_item 有自己的评估；
重试会继承该 item 的 profile。显式新 profile 可以更新它，但不得借新 ID 绕过次数限制。

## 工具、额度和失败处理

hook 里的 `Quota routing` 提示只在建议变化时重发：模式、可用外部角色，或 Claude 额度跨过
低／危急阈值（或在已知与未知之间切换）。百分比的小幅变化不再触发重发。为避免采样间隙让
模式来回切换，路由建议（hook 提示、statusline 的模式、`delegate_control` 的路由和
`delegate_budget`）在样本过期后仍沿用最后一次已知的 Claude／Codex 额度最多 15 分钟；窗口重置后
的旧样本照常作废。沿用中的样本在 `delegate_budget` 结果里标为 `quota_held`。statusline 的额度
数字和 `delegate_control` 的额度查询仍按原有新鲜度显示，因此可能出现“模式 balanced、额度 unknown”。

`validation=tests/replay` 或 `requires_shell=true` 要求能执行命令的角色。未显式选择
`permissions="workspace-shell"` 时，Claude／Anthropic-compatible workers 仅保留文件工具，
因此默认自动路由会排除它们，不会把执行任务转成主 agent 的额外测试工作；显式传入
`permissions="workspace-shell"` 时，主 agent 可在隔离 worktree 内为这些角色开放 `Bash`
与 `bypassPermissions` 并参与路由或直接派发。固定选择了 `read-only`／`workspace-write`
file-only 角色时仍会提前解释能力不符，不悄悄切账号。它不授予 GPU／SSH／联网权限，
相关 requirements 仍需单独声明。

自动 effort 通常为 low／medium／high，最多 xhigh，不会因“自动”选择 max／ultra。
只有实际推理后的验收失败会触发质量升级；初始化、worktree、过载等基础设施／传输
问题本身不会增加 effort。已有推理任务的重试仍保留模型与 effort 下限，避免反复降档。
如果已有显式高 effort 的结果需要续跑，但自动上限无法满足，需明确决定后续选择。

模型目录顺序不再让 Terra 被 Sol 遮住；所有合格候选先计算预计工作量，再做额度和偏好比较；仅展示时限制候选数。真实耗用与验收证据仍用于原有统计，不能由路由规则推导出账单
节省保证。`delegate_control status` 的 `model_policy` 可查看偏好，计划／回执中的
`assessment`／`task_assessment`、`routing_lane` 和候选解释可用于核查选型。

分开的 plan／run 会绑定评估；明确改动 profile 后需新计划。接受结果的评估发生变化时，
必须先重新核验产物，不能直接复用旧结论。off／manual、账户、角色、提交、资源权限
仍独立生效；这项改进不会开启自动委派或更换主模型。

旧 MCP 会保留旧 schema／调用指引。重载或新会话后使用新版；也可通过当前
`delegate-agent call` 和原 session_id 调用。不要为应用升级中断正在运行的任务。

## 当前代模型优先

开启 `model_policy.latest_only=true` 后，自动规划和角色内自动选型都按系列过滤旧版本。Claude 选用 `claude-sonnet-5-6`、`claude-opus-5-6` 和 `claude-haiku-5-5`，已有账号和角色白名单需包含相应完整 ID。Codex 最低版本为 Astra 6.3、Sol 6.2、Terra 6.1、Luna 6，同系列有更新时优先最新一代。AGY 自动选择 Neon，日常用 medium，复杂复核用 high。DeepSeek 使用 `deepseek-flash`。旧型号或其他 AGY 系列可在账号、角色、额度和权限允许时显式指定。没有合格候选时重新规划。

## Claude 的推理档位

用 `delegate_catalog(agent_name="claude-reviewer")` 查看当前角色的 `model_details[].effort.supported_levels`。Opus 5.6、Sonnet 5.6、Haiku 5.5 的原生五档为 `low`、`medium`、`high`、`xhigh`、`max`。已有安装需同时核对提供方与角色的 `efforts` 白名单。独立账号和组织限制仍适用。

- 指定模型和档位可用 `delegate-agent ask claude-review "复核改动" --model claude-opus-5-6 --effort xhigh --request-id review-1`。也可以只指定 `--effort`。
- 自动选择时，简单任务通常用 low，日常任务用 medium，跨模块复核或复杂任务用 high。高风险、高不确定性且需要深度推理的复杂任务可用 xhigh。报告未通过验收后，下一次委派可以升级推理档位。max 仅供明确指定。
- 任务详情的 `effort_observation` 记录请求档位、传给 CLI 的参数和后端回报的档位。未返回档位时显示 unknown。mismatch 表示回报与请求不一致。

## 额度偏好

在使用同一 Delegate 状态目录的终端中设置。仅影响新的跨后端自动规划。建议使用 `agent=auto` 并说明任务、范围、验收和工具要求。指定角色、模型、effort、盲审或恢复任务时保留原选择。不同任务共用此策略，最后一次设置替换先前的临时策略。

```sh
delegate-agent preference status
delegate-agent preference prefer codex --hours 48 --floor 20
delegate-agent preference prefer codex --until-reset
delegate-agent preference preserve claude --hours 6
delegate-agent preference clear
```

- `balanced` 使用常规路由。默认 `shadow` 只记录盈余建议。选择 `surplus` 才按盈余实际分配。设置这三种基础策略会清除临时设置。临时设置到期或 clear 后恢复基础策略。
- `prefer` 在相同能力档位、主会话预计工作量和总工作量允许范围内优先选指定池。可选 codex、claude、agy-gemini、agy-third-party。所有已报告窗口均须高于阈值，默认 20%。这是偏好阈值，低于阈值仍可由常规路由选中。硬保留线由 quota_reserve_percent 管理。preserve 有其他合格订阅时优先让出该池。
- 周期至少七天的窗口按剩余百分比减去剩余时间比例计算，取最低盈余，每十个百分点分一档。五小时窗口只限制余量。未知、过期或已过重置点的样本不加分。尚未校准每个任务的未来百分比消耗，因此并发执行可能越过偏好阈值。
- 回执 `selection.quota_preference` 含原选择、建议、实际切换及策略版本。观察模式可对照同类任务的返工和主会话补充次数。计费 API 不参与订阅盈余评分。

### 外部消息提示提前重置

例如 `delegate-agent preference prefer codex --expected-reset 2027-01-02T09:00:00+08:00`，时间替换成你预期的时刻。只知道大致时段时，可用 `--hours 24`。两者均独立于官方周期，仍检查实际余量和权限。到点恢复基础策略，额度由服务商实际数据决定。只有 `--until-reset` 会查询官方重置时间来设置截止点。
