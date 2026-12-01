# Delegate Runtime, Loops, and Admission Policies

## Persistent and Bounded Loops (`delegate_loop`)

Use `delegate_loop` only for user-requested persistent or ongoing work; never turn ordinary one-shot delegation into recurring inference.

- **`mode="persistent"`** (preferred for complex goals): controller retains conversation and workspace across steps, stopping after each step for result collection and actual accepted evidence before advancing.
- **`mode="loop"`**: requires explicit bounded repetition, a positive observed-token budget, and `max_cycles`. Use `trigger_file` to avoid unchanged-input model calls.
- Never invent an unbounded budget or silently enable manual-only accounts. Monitoring, `status`, and `loop-wait` make no model calls.
- Supervise via `delegate_loop` actions: `status`, `inspect`, `tell`, `pause` (lets current step finish), `cancel` (requests owned-child cancellation), and `recover`. `retry` keeps the same `cycle` and `work_item`.
- Limits are admission gates, not in-flight cost caps; unknown usage blocks further calls. Stop receipts and iteration limits are never goal acceptance—parent must finish with evidence.
- `run_spec.timeout_seconds=0` applies only when explicitly choosing an unbounded supervised single step; persistent state alone does not extend ordinary worker timeouts. See repository `docs/PERSISTENT.zh-CN.md` for source vs workspace receipt paths.

## Long-Running Tasks and Runtime Control

- Ordinary tasks default to `timeout_seconds=900`. Pass `timeout_seconds=0` only when the user explicitly requests no fixed runtime cap; use finite limits when a deliberate time budget exists.
- `timeout_seconds=0` removes the total execution deadline only—not provider limits, per-RPC bounds, or quota consumption.
- Inspect active execution via `delegate_job(action="runtime", job_id=...)`: elapsed time, worker and backend leader identity, heartbeat age, phase, and observable progress.
- **Extend / update active supported workers**:
  - `delegate_job(action="extend", job_id=..., extend_seconds=3600, wait_seconds=5)` adds time after deadline/now within configured total bounds without restarting or replacing the worker.
  - `delegate_job(action="runtime", job_id=..., timeout_seconds=...)` sets total duration from original execution start (`0` removes the limit explicitly).
  - Read actual bounds from `delegate_control(action="status")` / `delegate_job(action="runtime", job_id=...)`. Check `change_state` and `worker_applied_timeout_seconds`: `pending` is not acknowledgement, and legacy `unconfirmed` is not proof of application.
  - Cancelling, archiving, orphaned, already-finished, or pre-control workers cannot be extended or revived; old workers cannot gain this feature by editing JSON (restart host for new work).
- **Liveness and progress**: normal heartbeat/status collection uses no model inference. Never poll with model turns merely to keep an unbounded task alive. Codex progress events are sampled; Claude/API JSON workers may expose process liveness without intermediate output. Finite deadlines warn, but checkpointing is not guaranteed. Quiet progress warnings are not grounds for automatic termination; cancel explicitly when necessary. Parent exit does not itself cancel detached workers.
- Put project-specific offline/check-only flags in `context`, and require incremental checkpoints plus run-specific receipts. Do not mark work done while required background computation remains, as its processes may stop with the sandbox.

## Watchers, Hooks, and `asyncRewake`

- In a persistent Claude session, `asyncRewake` registers a leased host-owned watcher. Only a live verified watcher (`completion.watcher_active` / `stop_may_defer`) permits Stop to pause while the job runs; completion still requires collection.
- If the hook is unavailable, run the returned `wait_command` with `wait_stdin` through the host's background-command facility. Single-shot or unknown hosts keep the guard; a foreground managed waiter waits in code beyond 50s.
- New Codex threads have `delegate_wait` for completion files/owned processes to avoid repeated polling inference.
- Watchers are limited to a 7-day observation window and deduplicated; queries do not extend host timeout. After expiration, a `result`/`runtime` query can start a new watcher.
- A background completion hook can wake an idle interactive Claude session; the Stop hook reminds Claude to collect required results. A closed host or terminated `claude -p` cannot be woken, though pending notices replay on return and execution records remain readable.

## Execution Environment, Requirements, and Preflight

- Declare actual command needs in `requirements`: `gpu` / `ssh` / `network` booleans, allocated `gpu_devices` strings, and `ssh_targets` / `network_targets` `{host, port}` objects.
- Reviewing GPU code or reading existing outputs alone does not require GPU access. Never guess GPU allocations or use reserved devices.
- `network_targets` are direct TCP probe endpoints; for proxies or jump hosts, declare the reachable relay rather than assuming a direct final route.
- `execution_profile="auto"` chooses sandboxed/network profiles within role grants and never `host`. `host` is explicit, requires a permitted worktree role, and removes OS filesystem isolation.
- Never enable `permissions` or drop declarations to evade a failed check. File-only modes (`read-only`, `workspace-write`) cannot execute GPU/SSH/network commands without `permissions="workspace-shell"` or a Codex shell role.
- A preflight `passed` result is not a GPU lease, SSH login, framework validation, or business-operation guarantee. Always inspect `execution_environment`. If an old MCP schema rejects new fields, use the current `delegate-agent` CLI with the SAME `session_id`.

## Diagnostics (`inspect`) and Delivery Checks

- `delegate_job(action="inspect", job_id=...)` returns owned host/namespace PIDs, active commands, stderr/output log paths, runtime image, and shutdown observations. Check diagnostics before retrying.
- Pre-shutdown process rows include redacted `argv` / `command_line` and `cwd` independently of tool command events.
- Inspect `delivery_check` findings before acceptance: missing, uncommitted, or external Python helpers can make tests non-reproducible in a fresh checkout. `delivery_check` is bounded and advisory and never runs tests or stages/copies files.

## Configurable Default Activation

- When `default_mode="auto"` is configured, run this workflow directly for appropriate substantial tasks without asking the user for `/delegate on`. Tiny tasks still stay in main.
- Auto activation grants permission within existing roles/pools only—not for local commits, cross-session questions, remote publication, or account switching (all retain explicit authorization).
- `/delegate off` overrides the mode for the current session. Changing defaults affects only new sessions, not saved `off`.
- Change global preference only on user request: `delegate_configure(section="defaults", value={"default_mode":"auto"|"off"|"manual"})`. A model must never enable it itself.

## Whole-Task Orchestration and Policy Admission

- Apply `assessment.orchestration` / `task_assessment.orchestration` in the parent turn: resolve uncertain interfaces first, then reassess bounded implementation and validation stages.
- Give one owner a complete bounded unit; parallelize only ready independent work with disjoint writes within configured concurrency.
- Use targeted independent review for high-risk changes or when project rules require it; otherwise prefer deterministic checks and parent acceptance. Do not add repeated reviewers without a concrete remaining question.
- Pass decisions and artifact paths rather than full transcripts; resume local corrections in the existing owner when appropriate. Missing inputs or infrastructure failures require repair before model escalation.
- Model preferences are soft: inspect `selection_policy` / `candidates` for token and quota tradeoffs. Unknown quota is not surplus, API balance is not subscription percentage, and same-provider workers may share quota. Recommendations do not create a scheduler or authorize new accounts.
- **Policy admission**: check `delegate_control(action="status")` `server_runtime.version`/`capabilities`. A newer installed hook/CLI does not upgrade an old MCP connection; use `delegate-agent` CLI with the original `session_id` if a launch is gated (`call codex` / `call dsh` for native Codex/DSH sessions, or `--host` on convenience commands; `--version`/`doctor`/`schema` as needed).
- Hard `deny_models` apply to explicit choices too. Optional `sol-first` requires `escalate=true` or evidenced Sol quality failure before Astra, while capability floors remain in force. Never reclassify risk or rename `work_item` to evade a policy rejection or retry limit. Installing does not activate `sol-first` or change account/model grants.
- **Snapshot admission**: for builders, `snapshot_required_files=true` with explicit `required_files` copies declared dirty/untracked repository inputs into the isolated worktree (`source_inputs_base="repo"` is the compatible default; pass `cwd` explicitly for cwd-relative additional drafts). Actual worker inputs are preflighted before inference; resume retains its snapshot (use a fresh task for new inputs). No whole-repository copy or automatic stash/commit.
- **Work-item identity**: omit `work_item` on independent new runs to derive a stable intent/input key, or choose a distinct name; for corrections, retain the returned `work_item` / `resume_job` (changing context/acceptance changes the automatic key).
