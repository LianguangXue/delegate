# 额度与智能一起编排（0.24）

目标是在达到验收标准的前提下，减少完成整个任务所需的模型工作、返工和主会话协调。
不能从模型名或 API 标价推出订阅额度的最优解。下面是已应用的路由规则和主 agent 的
执行指引；它没有新增一个付费分类模型，也没有另起一个自动 DAG 调度器。

## 主 agent 工作量优先

默认目标为 `routing.objective="parent-work"`，已有配置缺少该字段时同样生效。父会话明确目标、权限、验收标准，适合独立完成的实现、验证和修复交给同一个 worker 做到可验收；父会话保留决定权。简单查询、小修订和必须来回同步的工作可以就地完成。改动行数较少、但需要测试或回放的任务仍按实际验证工作量比较。

自动规划先满足能力、授权、预算和额度保留要求。就地执行用父侧预计 token；委派用预计交接及验收 token，有足够同宿主同类历史时使用父会话分摊样本，并按报告验收率调整。保留预计父侧工作量最低值 115% 内的路线；如果这些路线都有足够的同宿主交互记录，再比较每份合格交付预计需要的父侧工具调用轮数。剩余候选继续按总工作量、已有额度和模型策略比较。父侧估算是代理指标，同宿主分摊值也包含任务协调以外的上下文。没有父侧计量的宿主可用 `delegate_task report` 的通信覆盖和工具调用数评估。匹配且验收通过的冻结案例可通过 `delegate_task compare` 查看实测 `parent_token_reduction_percent`。

`delegate_control(action="status")` 显示 `optimization_objective`。需要恢复原有总量排序时使用 `delegate_configure(section="routing", value={"objective":"total-work"})`。会话开关、显式模型和 `preserve-parent` 等额度策略单独控制。默认目标允许同一提供商的子 agent 分担工作。

## 低风险评审与额度观测

只读文案可直接运行 `delegate-agent ask "复核文案是否清楚" --workflow copy-ux --operation read --files README.md`。文档核对和简单评审可用 `--task-profile '{"kind":"review","scope":"bounded","risk":"low","uncertainty":"low","validation":"inspection"}'`。MCP 的 `delegate_run` 同样支持在这些任务上省略 agent、model 和 effort。显式目标或模型继续约束选型。读取真实服务、运行测试和写入工作树要声明实际能力。比较只在已获授权的角色、相同能力档和预计用量接近的候选中进行，保留内联选项。回执列出选中路线、资金来源与备选；API 账户按各自身份和可观测余额处理。

日常读取默认用精简回执。`delegate_job(action="status", since=上一次的status_cursor)` 只回报有意义的变化。`watcher_active` 表示实际有活跃等待器；`arm_background_wait` 需要在宿主后台执行给出的命令和标准输入。`detail=true` 可查完整状态和验收记录。结构化报告的首段为 `## Delegate summary`，附件为 `## Details`。默认收取将长报告以完整文件和 SHA-256 交付，自动生成的私有副本随已结算任务按 GC 保留期回收，自选导出路径继续由父会话管理。检查证据后再验收；`result_view=summary` 只预览，`page` 读取正文。

15–59 分钟任务在剩余 20% 时给父会话一次临期提醒；一小时及以上保留提前 15 分钟提醒。极短或不限时任务保持安静。原生 Codex 如需一次性预授权延时，可在 run 中传 `auto_extend={"seconds":300,"max_observed_tokens":500000}`（CLI 对应 `--auto-extend`）。这是**本次任务累计已观测输入加输出**的闸门，包括缓存输入；原生事件按批次上报，实际用量可能跨过阈值。缺少近期计量或有效进度、已人工改时限、或新总时限超过配置上限时，沿用原时限。有共享账本或 loop 预算时还会取可核对剩余额度与本次上限的较小值；并行消耗或账本不可核实时不开启延时。默认关闭；需要严格账单硬上限时请保持关闭。

评估使用自然任务。AM 七天统计提供每个已验收工作项非缓存用量、首次通过情况和耗时。`delegate_task(action="report")` 的 `parent_communication` 提供已观测任务调用数与 UTF-8 回执正文大小，`by_job` 中的 `through_delivery` 是首次完整交付时的累计值。旧记录显示覆盖缺口；字节数不能直接换算订阅额度。

## 满载等待与孤儿回收

终态任务释放并发槽，报告继续供父会话收取。确认本机 worker 已退出、其独立进程组仍可验证时，派单清理发送 TERM；至少五秒后的再次清理可对仍可验证的成员发送 KILL。远端或身份不明的存活组保留供原宿主检查。机制在派单或检查孤儿任务时运行。

满载默认在程序内等 20 秒，释放调度锁后检查空位，获得空位时重新校验并派单。长时间后台提交可传 `capacity_wait_seconds=600` 或 CLI `--capacity-wait-seconds 600`。等待使用当前提交连接，未注册作业时没有模型推理。到期返回 `wait_capacity`、上限、占用数和本会话任务 ID。重试沿用同一 `request_id`；容量等待独立于 worker 的执行时限。

## 派单与重试

在同一主会话内，`work_item` 表示逻辑工作项，`request_id` 表示一次派单。先选稳定的请求 ID，再发送。原回执丢失时，在同一会话用原参数和原 ID 重发。回执的 `dispatch_state` 为 `created` 或 `replayed`。等待时间、通知方式和理由文字可以调整；原任务的运行设置继续生效。修改任务、模型、权限等执行参数需要新的请求 ID。同一个 ID 会继续指向已失败的作业。过期记录已被回收时会报告原任务 ID。

```sh
delegate-agent ask auto "按接口契约复核迁移方案" --session-id "$SID" --operation read \
  --work-item migration --request-id migration-review-1
```

MCP 调 `delegate_run` 时传相同的 `session_id`、`work_item` 和 `request_id`。前台 CLI 会在等待前将任务坐标打印到 stderr。拿到回执后按 `next_call` 等待或收取；旧调用未带请求 ID 时可通过原会话的 `delegate_job(action="list")` 找回任务。报告验收使用 `accepted`、`needs-work` 或 `blocked`，并附具体证据。验收参数出错只需修正该任务的 `verify` 调用。

需要两份独立意见时，给两个只读调用都传 `blind_context=true`（CLI 用 `--blind`），共用 `work_item`、分别指定 `request_id` 和所需评审模型。并发和工作项尝试上限仍然适用。

## 为什么改变

之前先按模型档位、家族偏好删候选，随后才比较 token 与额度。即使另一个合格模型
额度充足、同类任务的历史完成成本更低，它也可能在比较前被删掉。每个 provider 只取
偏好排序前四个模型也会掩盖后面的经验候选。0.24 在计算成本前保留全部合格模型，
展示结果时才限制候选列表大小。

## 自动选择的实际顺序

1. 先检查授权池、工具、输入路径、能力下限、支持的 effort、冷却与额度保留线。
   显式选定的角色／模型／effort 继续遵从调用方；auto 不会越过角色或账号权限。
2. 比较预计完成 token：有足够同类且已验收／失败的数据时计入失败尝试与主线程交接；
   样本不足用标明 bootstrap 的估算。各订阅额度、API 金额、缓存 token 不换算成同一种钱。
3. 默认先应用上述父侧工作量比较，再在剩余候选的最低预计总 token 的 115% 范围内做额度择优。这个 15% 是允许的小幅估算工作量
   交换，不是承诺实际消耗只增加 15%，也不是账单或运行中硬上限。
4. 该范围内有已知剩余至少 40% 的候选时，暂缓选择已知剩余不超过 20% 的候选。
   没有 reset 时间也能识别这种压力差；unknown 不被假定充足或耗尽。
5. 在剩余候选中按合适的档位、用户偏好的模型家族择优；然后比较限制窗口的重置临近程度、
   已知剩余额度和估算 token。同模型两个账号可因此使用余量更大的已授权账号。

既有主会话保留策略先于这个比较：preserve-parent／preserve-claude、关键低额度、
大量工作时主额度不超过 20% 仍可排除主会话。计划用 parent_reserved 标明。
极小、明确的工作仍留在主会话；有合格快档 worker 时，不让强档主会话吞掉大量机械工作。
冷启动交接估算用于比较普通任务；实际节省以可比工作项的验收记录和父侧用量为准。

状态里的 model_policy.selection 和计划里的 selection_policy 展示阈值、比较数量、
被暂缓的 provider 及成本范围；candidates 保留首选和其他可行方案，避免只看到一个模型。
这些阈值是当前保守策略，不是经过跨模型实验得到的最优值。

## 主 agent 如何分配阶段

主 agent 在当前轮一次性判断 task_profile，不逐步启动分类器或规划 agent。
assessment.orchestration／task_assessment.orchestration 给出与当前评估一致的执行建议：

| 情况 | 工作方式 | 初始模型偏好 |
| --- | --- | --- |
| 极小查找、直接回答 | 主会话完成 | 当前模型 |
| 明确输入、机械操作、既定检查 | 一名 owner 完成整个可验收单元 | Terra / low；文件处理可用 DeepSeek Flash / low |
| 范围明确、低风险且低不确定性的代码小改动，有明确测试 | 快档实现并执行测试 | Terra / low |
| 常规实现、一般调试、边界明确的评审 | 实现和确定性验证放在同一工作单元 | Sol / medium |
| 接口未知、架构决策、证据冲突 | 先解决不确定性、冻结接口和验收，再分配实现 | Astra / high；具体可用模型仍服从目录 |
| 高风险变更 | 完成后独立检查风险点及确定性证据 | 满足风险下限的 reviewer |

不要因为整个项目复杂，就把每个后续任务都标成复杂；也不要仅因为做过规划，就降低
后续步骤仍然存在的风险。模型／effort 的变化安排在真实阶段边界，各阶段独立评估。
当前高风险／高不确定性仍保留复杂能力与 high effort 下限；auto 最大 xhigh。
同一 work_item 失败重试保留下限，不能重命名来绕过次数或升级约束。

例如量化研究任务：Astra 明确数据、公式及因果边界；Sol 实现既定逻辑；Terra 执行
已给定的检查并产出证据；DeepSeek 整理可访问的报告材料。涉及统计推断、交易正确性
或不明确口径的检查不能仅因叫作“测试”就归为机械任务。file-only DeepSeek 不能运行
Python、replay 或访问其 cwd 以外的 brief；需要 shell 的阶段必须分给具备工具的角色。

## 控制整个任务的协调开销

- 每个 owner 接收目标、所需输入、允许修改范围、验收条件、返回产物和失败时的停止条件。
- 只有输入已就绪、无依赖且写入范围不冲突的任务才并行；仍服从已配置的并发数。
- 强模型产出的接口、假设、拒绝方案及证据路径可交给后续 owner；不复制整段会话。
- 主会话读摘要和验收证据，不再重复实现子任务。普通进度交给程序 waiter，不反复催问模型。
- 默认一个实现 owner；明确的局部修复先续用原会话。输入缺失、权限、基础设施失败先修环境；
  只有真正的质量失败才触发模型／effort 升级。不要用反复换模型掩盖错误任务说明。
- 高风险或项目规则要求的独立评审必须保留。其余任务优先确定性测试和主会话核验；没有
  新问题时不添加第二、第三轮模型评审。验收冲突明确报告，不能为了省额度弱化标准。
- 持久任务／loop 继续使用原预算、最大轮数和父会话监督；这里的建议不会自动启动循环。

## 验证与依据

验收前固定输入和质量标准，比较整条路径的 worker token、主线程协调、失败尝试、
修复时间及完成质量。已有真实任务可形成样本，不为了“训练路由”自动重复付费任务。
本轮采用确定性路由与模拟目录／额度回归验证，没有测得真实节省百分比或跨模型胜率。

参考 [OpenAI 模型选择](https://developers.openai.com/api/docs/guides/model-selection)：
按相同输入、质量标准与 effort 比较，并统计复核／返工时间。
参考 [Anthropic 的编排模式](https://www.anthropic.com/research/building-effective-agents)：
按任务需要拆分、并行和迭代，使用清楚的评价条件。这里只采用这些设计原则，
没有把早期文章中的框架细节视作当前宿主功能。

## 自动派发与回执

CLI 和 MCP 共用工作流识别。两端省略 `workflow` 时，能识别为只读 `copy-ux` 的任务都可以比较已经授权给该工作流的角色。指定工作流、工作区或模型仍按请求检查权限。每次执行记录 `route_origin`：`cross_backend_plan` 表示使用跨后端规划器（候选池可能只有一项），`role_auto` 表示在指定角色内选择模型或 effort，`fixed_pair` 表示角色、模型和 effort 都已确定。

## 0.29 的日常用法

如未指定后端，使用跨后端自动派发并查看实际选型回执。只读文案和独立方案复核可纳入限定范围的 AGY 试运行。见 [AGY 推荐配置](ANTIGRAVITY.zh-CN.md)。

在已开启自动委派的会话中，下面的命令会用现有的额度和模型目录比较已启用、允许自动选择、满足权限与能力要求的后端。主 agent 已经有能力就地完成小任务时，规划可直接返回 `main`。手工指定的角色和模型继续走定向派发。

```sh
delegate-agent ask auto "检查结算说明与舍入规则是否一致" --workflow gate-review \
  --operation read --files docs/settlement.md --session-id SID --host codex
```

主会话可用 `--task-profile '<JSON>'` 传入与 MCP 相同的子任务评估。已知必须运行测试时，填写 `validation="tests"` 或 `requires_shell=true`。CLI 的 `--model`、`--effort` 可约束自动候选；固定角色的 `model=auto` 仅在该角色内选择。候选判断会考虑账户保留线、文件权限、模型能力、可用 effort 和预计 token 量。API 余额与订阅百分比分别处理。`selection.reason` 给出取舍依据，`alternative` 给出可比较的备选。父用量缺失时显示“已观测 worker + 估计交接成本”。候选比较本身无需模型推理。

### 长计算的阶段检查点

所有后端的可写任务都可以在 `delegate_run` 中显式指定 cwd 相对路径 `progress_file="replay-progress.json"`，或在 `ask` 中传 `--progress-file replay-progress.json`。该路径计入声明的输出。计算程序在写完阶段产物后原子更新这个小 JSON，包含整数 `completed`、`total`，可附 `checkpoint_note` 和指向其他声明输出的 `checkpoint_file`。运行时采集变更并保存最新有效的进度检查点，结束时再采一次。未更新的旧清单不会标作本次计算进度。

在支持新版动态工具的 Codex 线程中，长计算进入等待前先把部分结果或可恢复的清单原子写入工作目录。需要让 Delegate 保留文件副本时，父任务先在 `output_files` 中声明该文件。子任务调用示例：

```json
{"path":"replay.done","timeout_seconds":0,"checkpoint_note":"已保存前 120 个分片，从 121 继续","checkpoint_file":"partial-manifest.json","progress_file":"replay-progress.json"}
```

`delegate_wait` 接受一个完成文件或一个已验证的本任务 PID。等待注册时记录检查点。可选的 `checkpoint_file` 要求是 cwd 内的普通文件，最大 1 MiB，适合保存恢复清单；大结果由计算程序自行分批落盘。通过 `delegate_job status/inspect` 获取 `last_wait_artifact.saved_path`、长度和 SHA-256。恢复前核对 SHA-256。阶段文件跟随 job 的 GC 生命周期。进度文件由计算程序原子更新为 `{"completed":120,"total":2254}`。运行时约每 15 秒读取一次数值，等待结束再采一次。旧线程可继续使用原有等待参数。其他执行后端和旧记录缺少这类观测时，看板显示未知或部分测量。原生等待计时不能推出模型实际推理时长。

## 低风险自动路由的小流量实测

在自动分配、自动选择模型和 effort 的首次工作项中，带有低风险、有界、只读检查画像的文档与查阅任务可以参加试验。显式指定角色、模型、effort 或专门工作流时保留原选择。原路由先按能力、文件权限、额度保留和工作量上限选择常规方案。若有同样满足这些约束、模型家族不同的 Terra 或 DeepSeek Flash 候选，再按父任务和工作项的稳定散列分组。仅当常规方案也会派发子任务时才进行分组。

配置项 `routing.fast_trial_percent` 默认为 10，取整数 0–25。设为 0 可关闭，已派发的任务继续原工作。常规组运行原本的方案，试验组只运行一个快速候选。回执 `selection.experiment` 记录分组、比例以及两种候选的账号、模型与 effort。网络或 shell 要求、复杂任务、验收关卡、权限不足、已开始的工作项和唤醒请求均沿用常规流程。

AM 的「七天统计 → 低风险路由试验」按发起宿主、任务类型、难度和两条候选路由分别展示两组。补充指令为记录的 `tell` 请求；后续派发可体现只支持续跑的后端所需协调。返工与非缓存用量包含首个获验收成果之前切换到其他模型的重试。计时从首次派发到该成果的 worker 执行结束。平均值只计入拥有有效结束时间的已验收项，看板同时显示其占全部已验收项的比例。父会话收取和验收报告的延迟尚无测量。组内给出测量覆盖数；记录缺失、任务中止、样本过少和主会话不可计量时，不能据此推算订阅额度节省。
