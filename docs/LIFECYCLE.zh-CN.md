# 持久调度与保留期

每个已配置执行节点运行一个用户级 supervisor。父会话提交后，原子登记记录、请求键和待导入清单保存在共享状态目录，SQL 接管排队和领取。回执包含原有父账本 `task_id`、稳定的 `logical_task_id`、本次 `attempt_id` 和序号。已授权的后台作业可在父会话正常结束、原账本关闭后继续，取消、会话权限撤销和原预算仍会复核。父会话退出后独立调度；等待槽位期间没有 worker 模型调用。AM 0.7.1+ 能识别 `scheduled`。

## 安装

固定单节点可使用 SQLite WAL，例如在 240 的本地 XFS 上创建私有目录，再运行：

```sh
install -d -m 700 /home/ericx/.local/state/delegate-scheduler
delegate-agent scheduler init --sqlite /home/ericx/.local/state/delegate-scheduler/queue.sqlite3 \
  --host-limit 10 --provider-limits '{"codex":8}' --am-root "$(am where)" --days 7 30 90
python3 scripts/install-scheduler.py
delegate-agent scheduler status
delegate-agent scheduler mode active
```

`--sqlite` 使用本地持久盘；父进程无需打开数据库。多执行机部署改用专用 PostgreSQL 数据库，在各执行节点的 launcher Python 环境安装 `psycopg[binary]>=3`。通过 libpq service 文件和私有凭证文件配置账号，使用 `--postgres-service delegate --node HOST_A --node HOST_B` 初始化一次；各节点使用同一共享状态根、同一数据库并启动自己的 supervisor。服务名不含密码。申请按原执行节点归属，同一节点上的四种父宿主共用调度器。未登记节点保留原直接派发路径；指定 `durable=true` 时会报告不支持。多节点正式启用前分别核对各节点的 shadow heartbeat 和授权账户配置。现有 worker 可自然收尾，活动槽统一核对；旧记录继续使用原有工具。

`shadow` 记录主管心跳，`status` 显示 SQL/JSON 槽位差异、原有活动任务和过期租约。启用后新版本的本节点提交只走队列。正式切换需升级所有写入宿主并确认 `delegate_control status` 的运行时版本。全局上限沿用 `max_concurrency`，另外按 executor 和 provider 名称（独立公司/官方账号）限流。相同条件下优先最近较少获调度的会话，同会话按登记顺序。共享盘断开或 SQL 不可用时停止新启动；SQL 和共享记录不一致时保留待核实状态，租约超时不能触发重复付费。数据库备份恢复后先使用 shadow/audit 比对实际进程、票据和活跃记录，不能把陈旧备份直接重放。

## 唤醒与验收

首次用 `delegate_run(..., durable=true, request_id="review-v1")`。下次用同一会话中的 `resume_job=<logical_task_id>`，明确给出新的 task、acceptance 和 request_id，例如 `review-v2`。重发同一请求键只取原回执。`wake_mode="auto"` 在热窗口内核实工作区和输入版本，Codex 还检查原生 thread 所有权，Claude/桥接后端需要可核实的私有归档；AGY 等缺少可核实原生句柄时采用 checkpoint。选择 `native` 要求通过该检查；选择 `checkpoint` 从已校验摘要、可用的增量检查点和当前重新验证的输入开始新 attempt。原尝试的结果不被覆盖。新 attempt 的权限与角色受原授权和当前策略共同约束，提交/升级等额外授权需重新显式给出。调度器不推测未发生的推理。恢复有歧义时查看原任务并由父会话决定。`delegate_job(action="history",job_id=<logical_task_id>)` 查看仍保留的尝试和恢复方式。

## 保留与运维

默认以完成时间为起点，第 7 天结束原生热恢复并检查独占 worktree；第 30 天将合格记录压为包含身份、用量和结果哈希的删除回执；第 90 天清除到期回执。会话原有的请求 ID 去重记录继续防止旧请求被静默重发。原生产品自己的归档按原生保留规则管理。通过 `delegate_job(action="retain",job_id=...,retain_days=60)` 延长窗口或 `pin=true/false` 固定/解除固定。用户自选导出文件保留。

`delegate-agent scheduler gc` 只预览本节点一批到期候选和保留原因。检查无误后 `scheduler automatic-gc on` 对新托管任务每小时执行小批量清理，`off` 关闭；`scheduler gc --apply` 显式执行一批。登记全部用于发布证据的 AM store（可重复 `--am-root`）；其他外部引用应先 pin。开放账本、对照案例、持久 loop、未收取的必需结果、关联 AM handoff、仍在使用的检查点、被配置 AM store 引用的证据和未交付 worktree 改动将保留。检查 Git 锁、独立 worktree 注册、未跟踪及忽略文件，分离 HEAD 的提交须仍可从源 HEAD 到达。普通 `delegate-agent gc` 继续管理旧记录。新策略不会批量导入并删除历史任务。

回退时先 `scheduler automatic-gc off`，再 `scheduler mode drain`，等待已登记工作结束后 `scheduler mode shadow`。保留原数据库和状态根供审计。用户服务通过 `systemctl --user status delegate-scheduler` 检查；重启只更换主管，活跃 worker 由原主机核实。宿主离线时通知可在会话恢复后取回。

### 修复原生对话列表

任务报告、验收与宿主的活动对话列表分别保留。调度器在后台分批检查本机终态任务，对仍能证明 Delegate 所有权的会话重试归档。共享盘或另一个会话仍在使用对话时会推迟。等待和归档不调用模型。
`delegate-agent history-repair` 预览最近 30 个保留任务；`--tasks 1000` 覆盖保留索引，`--job JOB` 可重复指定。检查回执后加 `--apply` 执行同一范围，输出列出候选、已归档和推迟原因。此操作保留报告、检查点和私人对话数据；普通 GC 仍遵循独立的保留期。

Codex 使用原生归档 API 并回读相同线程 ID。Claude/DeepSeek 使用实际 CLI 配置目录，以独占会话 ID、工作目录和首轮任务证据定位；遇到后续人工使用时保留。AGY 在原生会话锁内设置归档标记，并将经过核对的数据库及伴随文件移入私有归档，使其退出活动列表。显式原生续跑可恢复原文件；持久调度继续按既有策略选择检查点。托管任务的私有归档沿用保留期，未收取、仍有引用或身份不符时推迟过期清理。

### 排队与启动

登记成功后，提交方通知本机调度器立即检查持久队列。一轮可连续分配多个空位，每次仍校验权限、额度和并发上限。通知丢失或旧版提交方未发送通知时，调度器继续每两秒检查。启动预检与共享盘 I/O 另计。

`scheduled` 表示已经登记、尚未领取。查看回执中的 `queue.elapsed_seconds` 和 `queue.reason`。显示 `global_limit` 时，活动索引已达到全局上限；`heartbeat_stale` 表示缺少近期调度器心跳；`awaiting_scheduler` 表示等待调度器领取，也可能受节点或账号上限限制。使用 `delegate-agent scheduler status` 核对实际槽位。领取后 `scheduler_launching` 表示启动预检或 worker 正在连接。请沿用原任务 ID 等待。
