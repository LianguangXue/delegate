# Release notes

This publication bundles the changes since the earlier 0.12.0 snapshot. Version
numbers below describe implementation milestones, not separately published Git tags.

## delegate 0.36.1

- Accept an external reset estimate as a preference deadline independently of provider quota resets.

## delegate 0.36.0

- Add subscription routing preferences, expiring overrides, and shadow comparisons for automatic cross-provider plans. See [quota preference](ROUTING.zh-CN.md#额度偏好).

## delegate 0.35.10

- Add Orca bot cross-provider handoff support: `delegate_handoff` actions `orca-bind` (independent of `am_binding`) and `adopt` fenced by live `am` `lease_epoch` + `claim_token` with `am/.lock` -> `state.lock` ordering.
- Isolate adopter views (`_view` non-persistable), per-caller delivery (`adopted_collections` / `adopted_communication`), per-session completion waiters, and worker `ORCA_*` environment stripping so non-Orca harnesses and origin Stop hooks remain unaffected.
- Add `python3 scripts/install-hosts.py orca` with in-memory `tomllib` merge (empty inline table handling, symlink refusal, preflight skill check + rollback) without modifying the shared launcher or runtime image.

## delegate 0.35.9

- Expose five Claude effort levels with per-role catalog details, preserve explicit effort and limit automatic reasoning to xhigh. Report CLI and observed effort separately.
- Check effort suffixes on Claude and GPT variants exposed by AGY.

## delegate 0.35.8

- Add Claude Opus and Sonnet 5.6 IDs and prefer AGY Neon. The optional `model_policy.latest_only` filter keeps legacy routes out of automatic planning and role selection while honoring explicit pins.

## delegate 0.35.7

- Bind AGY discovery, subscription checks, execution and history to the verified Cursor extension profile or a fixed Switch Bridge alias. Reject queued launches after an identity change.

## delegate 0.35.6

- AGY worker sessions explicitly disable AI credit overages. Check native subscription windows during automatic planning, admission and before inference.

## delegate 0.35.5

- Wake the local scheduler on durable registration and claim multiple eligible jobs per pass. Keep the periodic recovery scan and per-job admission limits.
- Scheduled receipts include waiting time, observed global occupancy and heartbeat freshness.

## delegate 0.35.4

- Offer a direct background waiter on repeated active checks, preserving the existing synchronous and notification choices.
- Allow a slow Codex startup handshake and turn acknowledgement within the job deadline. Retry only the process wait after the owned group has exited.
- `delegate-agent doctor` reports seven-day validation categories and coverage without recording argument values or exception text.

## delegate 0.35.3

- Prefer `gpt-6.3-astra` for eligible Astra recommendations with older catalog entries as fallbacks.

## delegate 0.35.2

- Bound hook completion notices: awaited results of the open task retry with backoff (7 attempts, about an hour) and then replay only on session start; detached and earlier-task results are announced once and summarized in one session-start line; hook replay ends 7 days after a job finishes (the Stop guard and delegate_job list still report it); each hook caps completion-notice text at about 2,000 characters and defers the rest; a new terminal status (for example orphaned to cancelled) is announced again. Collection and acceptance rules are unchanged. Previously every uncollected job was re-announced every 60 seconds without limit (one session accumulated about 45 MB of repeated notices).
- `Quota routing` advice re-announces only when mode, eligible roles or the Claude threshold level change, and routing holds the last known Claude/Codex sample for up to 15 minutes (reported as `quota_held`) so sampling gaps no longer flip the mode.

## delegate 0.35.1

- Archive worker conversations after the backend stops, retain receipts, and retry interrupted archives with the scheduler or `delegate-agent history-repair`.

## delegate 0.35.0

- Improve peer notice delivery and surface pending parent actions with AM 0.8.0.
- Measure bounded automatic routing trials, native wait observations and dispatch rejections in seven-day analytics.

## delegate 0.34.1

- Keep explicitly detached queued work bound to its original ledger after a normal parent Stop, and recover interrupted clean worktree removal from a verified intent.

## delegate 0.34.0

- Add opt-in durable admission with a registration outbox, transactional SQLite/PostgreSQL queue, per-node supervisors, account and host limits, and fenced worker startup.
- Managed attempts share a stable logical task, can explicitly wake from verified native context or a checkpoint, and support staged, reference-aware retention.
- Add scheduler shadow audit, drain, health and GC administration. See [deployment and recovery](LIFECYCLE.zh-CN.md).

## delegate 0.33.1

- Admission prunes terminal jobs and reconciles crashed workers on the owning kernel. Verified orphan session members receive TERM and, if still running on a later sweep, KILL.
- Capacity waits run outside dispatch locks. The default is 20 seconds, configurable per submission with `capacity_wait_seconds` (CLI `--capacity-wait-seconds`, 0..86400). A full pool returns `wait_capacity` and the active count without starting a worker.

## delegate 0.33.0

- Consult explicitly offered parent sessions through AM 0.7.0. Directory searches return scoped evidence and logical recipient addresses. Question and reply notices share one durable claim across hooks, native safe points and background waiters.

## delegate 0.32.0

- Default automatic routing prioritizes estimated parent execution, handoff and verification work, then total work and quota. Matched host interaction samples inform comparisons when available; explicit quota strategies and pins remain in force.
- Substantial independent specialist work can be delegated from the same type of parent host. Small diffs with declared validation needs can enter the planner. Status, route receipts and matched-case reports expose the objective.

## delegate 0.31.2

- Remove redundant tool descriptions so native and Claude tool catalogs both fit the existing 24 KB schema budget.

## delegate 0.31.1

- Background completion coordinates request the default evidence delivery; running result checks use compact status and explicit pages retain partial text.

## delegate 0.31.0

- Default job receipts are compact. Running status supports a change cursor, and completion guidance distinguishes a requested notification from a registered waiter.
- Workers can return a bounded executive summary and a full Markdown appendix. Default delivery keeps the full report available with a verified digest. Explicit pages, traces and custom report formats remain supported.
- A finite 15–59 minute job is eligible for a parent warning at 20% remaining. A Codex worker may use one explicit, progress- and usage-gated extension.
- Bounded read-only reviews support an omitted target and compare eligible routes, including measured subscription headroom. Task reports count observed parent job calls and UTF-8 payload bytes.

## delegate 0.30.2

- CLI and MCP accept a session-scoped dispatch `request_id`. Replaying the same request returns its job, including after completion or a lost reply. Changing the work under the same ID reports a conflict.
- Foreground CLI dispatch prints job coordinates before waiting. Receipts return a ready-to-use `next_call`. Unkeyed dispatches point to outstanding work or a pending review. Explicitly keyed, blind read-only opinions may run in parallel within the same work item and its existing budgets.
- Verification exposes allowed report verdicts in the tool schema and identifies the job, rejected field and recovery call.

## delegate 0.30.1

- AGY model variants advertise their fixed effort to routing and launch validation.
- An empty AGY final answer fails the job with its conversation ID, available usage and denied actions. Read-only reviews are instructed to report gaps from out-of-workspace references.

## delegate 0.30.0

- Finite jobs with at least one hour of execution budget can notify the owning parent once in the last 15 minutes. The advisory includes the deadline, last observed progress and checkpoint metadata. Background waiters can re-arm for the completion event.
- CLI and MCP use a shared workflow resolver before checking scoped automatic roles. Dispatch receipts identify cross-backend planning, within-role selection and fixed model/effort requests.
- Successful Codex turns return explicitly tagged final answers. A private assistant-message trace is available on demand. Turns with unavailable final markers and interrupted turns retain their full text.
- Follow-up reviews accept `review_of`, retain their original work item and carry a one-based review round. The existing review cap applies across revisions.

## delegate 0.29.1

- Document official Antigravity headless delegation and an opt-in scoped advisor profile.
- Restrict opted-in scoped roles to their configured workflows and workspace.
- Require a confirmed native AGY model catalog for launch. Reject error or incomplete terminal envelopes and retain native usage without guessing the cache split.
- Route Gemini 4 Hydrogen in the fast lane.

## delegate 0.29.0

- Worker report acceptance and the outcome for its subject have separate verdicts and evidence. Quality calibration and gate retries use the appropriate verdict. See [review verification](REVIEWS.md).
- Automatic CLI and MCP dispatch compare eligible roles, models, efforts, quota headroom and expected work in one plan. The receipt records the deciding factor and the closest alternative backend when available. Three comparable worker cost samples can inform an estimate even when parent overhead is unknown.
- Write jobs on all backends can opt into a small `progress_file` with progress counters and a declared stage artifact. New Codex threads can also save a stage note, preserve a declared output of up to 1 MiB and monitor numeric progress before a native wait. Status and inspect expose the checkpoint and cumulative native waiting time.
- Worktree jobs check the Git checkout and HEAD before registration. Commit-enabled jobs check declared paths against the projected ignore rules, then recheck the prepared worktree before inference and staging.

## delegate 0.28.1

- Install the Antigravity adapter in the config directory read by the agy CLI.
- Only advertise `delegate_host` on MCP hosts that use conversation registration.
- Verify the child runtime version before a hot reload, and gate new capabilities on the observed runtime.
- Revalidate Antigravity job permissions and cancellation immediately before CLI launch.

## delegate 0.28.0

Full 4×4 cross-platform delegation (`antigravity`/`agy` worker provider) and zero-token Khazix-style advisory dispatch:

- Added `"antigravity"` worker provider (`plugins/delegate/scripts/agy_worker.py`, `worker.py`, `storage.py`, `service.py`) executing `agy -p --output-format json --disable-slash-commands` with TTL-cached `agy models` discovery, sandbox/permission tier mapping (`read-only` plan mode, `workspace-write`/`workspace-shell`/`network-shell` sandbox + `--add-dir`, `full-access`), `--conversation` session continuation, `DELEGATE_WORKER=1` recursion guard, and opt-in `agy-advisor` (`read-only`) + `agy-builder` (`worktree`) roles (`automatic: false`).
- Added zero-token deterministic advisory engine (`plugins/delegate/scripts/advisory.py`, `optimizer.py`, `routing_policy.py`, `dispatch_policy.py`, `service.py`, `delegate.py`) supporting `workflow` (`auto`, `dual-plan`, `frontend`, `copy-ux`, `backend-module`, `gate-review`, `bulk-cheap`, `browser-research`), `estimated_lines<=40` inline break-even gating, host-aware self-avoidance across `claude`/`codex`/`antigravity`/`dsh`, `blind_context` independent second-opinion contract + parent-draft leakage guard, and `review_gate` 2-tier `BLOCKING` vs `ADVISORY` rubric with sensitive-scope `xhigh` step-up on `gpt-6.2-sol` and a 2-round review loop circuit breaker (`max_review_rounds=2`). Contract snippets are injected ONLY when `blind_context=true` or `review_gate=true` so ordinary calls incur zero extra prompt tokens.
- Added ultra-low-token `delegate-agent advise` and `delegate-agent ask` CLI subcommands (`plugins/delegate/scripts/cli.py`) plus comma-separated multi-profile `--dsh-profile` support in `scripts/install-hosts.py`.

## delegate 0.27.0

Antigravity (`antigravity` / `agy`) parent host adapter and Claude Code worker roles:

- Added `"antigravity"` (with `"agy"` CLI alias) as a supported native parent host alongside `codex` and `dsh` in `hosts.py` (`NATIVE_HOSTS`, `caller_host()`, `$ANTIGRAVITY_CONVERSATION_ID` fallback), `delegate.py`, `cli.py`, `mcp_reload.py`, `service.py`, `accounting.py`, `completion.py`, `result_delivery.py`, and `persistent_tasks.py`.
- Added [Antigravity delegate skill](hosts/antigravity/SKILL.md) and `install-hosts.py antigravity` support (registering `delegate` in `~/.gemini/config/mcp_config.json`, symlinking `~/.gemini/config/skills/delegate`, and ensuring `$HOME/.local/bin` is on `PATH` inside `~/.local/bin/delegate-agent`).
- Added `claude-reviewer` (read-only) and `claude-builder` (isolated worktree) roles to `storage.py` (opt-in `automatic: false` in `DEFAULT_CONFIG`, enabled cleanly via `delegate_configure`) so Antigravity, Codex, and DSH can dispatch Claude Code subagents in addition to Codex and DeepSeek.

## delegate 0.26.9

DeepSeek Flash default routing and strict complex-only Codex Astra quota protection:

- Set DeepSeek default model to `deepseek-flash` across `simple`, `standard`, and `complex` subtasks (via `optimizer.effective_tier`, `routing_policy.PREFERENCES`, provider/role `default_model` config/catalog support, and `DEFAULT_CONFIG`); `deepseek-v4-pro` is only chosen when explicitly requested or when `escalate=true` / retrying an existing `deepseek-v4-pro` `needs-work` attempt.
- Tightened `routing_policy.assess()` `complex` floor so ordinary cross-module fixes/reviews/research with `tests`/`replay` validation stay in `standard` (`Sol` at `high` effort) rather than escalating on any single `risk="high"`, `uncertainty="high"`, or `scope="system"` signal; reserved `complex` (`Astra`) strictly for architecture, system-wide high risk/uncertainty, compound `risk="high"` + `uncertainty="high"`, or unverified `risk="high"` + `validation="inspection"`.
- Extended `dispatch_policy.reason()` under `sol-first` to block `astra` on `trivial`/`simple`/`standard` complexity unless backed by an evidenced `sol` `needs-work` failure, and added explicit quota-protection guidance across MCP tool descriptions, `UserPromptSubmit`/`SessionStart` hooks, `SKILL.md` (Claude/Codex/DSH), and `model-playbook.md`.
- Updated live `~/.claude/delegate/config.json` (`default_model="deepseek-flash"` on `deepseek-company` / `deepseek-official` and `model_policy.mode="sol-first"`).

## delegate 0.26.8

Zero-restart `/reload-plugins` and in-place MCP hot-reload:

- Added `mcp_reload.py` (`HotRuntimeBridge` + `BackendClient`) to `delegate.py` (`mcp` and `host-mcp`) so long-lived MCP connections advertise `capabilities.tools.listChanged=true`, detect upgrades in `~/.claude/plugins/installed_plugins.json` or `"source": "directory"` local marketplaces (`known_marketplaces.json`), freeze and hot-swap to the upgraded backend process, preserve outer PID identity (`DELEGATE_MCP_OUTER_IDENTITY`), emit `notifications/tools/list_changed`, and gracefully drain in-flight requests before stopping superseded backends.
- Added `"mcp-hot-reload"` capability in `service.py` and automatic version resolution in `runtime_gate.py` so updated sessions pass new launch gates immediately without restarting the conversation.
- Updated `UserPromptSubmit` hook diagnostics to prompt a one-shot `delegate_control(action="status")` handshake refresh if `/reload-plugins --force` replaces the MCP server PID mid-session.

## delegate 0.26.7

Parent-controlled subagent sandbox, shared-directory write, and network/GitLab permissions:

- Added `permissions="network-shell"` (enabling sandbox `networkAccess=true`, including GitLab/HTTPS/DNS from Codex and non-Codex workers) and `permissions="full-access"` (`dangerFullAccess` on Codex and unrestricted worktree/host directory access on Anthropic/DeepSeek workers), controllable directly per subtask by the parent agent.
- Added parent-controlled `writable_roots=[...]` (extending Codex `workspaceWrite` `writableRoots`, Anthropic/DeepSeek `--add-dir`, and `input_contract` `output_files` validation to authorized shared data directories outside `cwd`) and `network_access=true|false` overrides (supporting `read-only` + `network_access=true` for network-capable Codex review/research).
- Updated `runtime_gate.py` (`>=0.26.7` check when `writable_roots`, `network_access`, `network-shell`, or `full-access` are used), `persistent_tasks.py`, `optimizer.py`, `worker.py`, `service.py`, and `delegate.py`.

## delegate 0.26.6

Quota efficiency, routing accuracy, and parent-agent token reduction:

- Pre-dispatch cleanliness and `required_files` contract validation (`workspaces.preflight_source`) before launching worker processes, avoiding zero-progress launch failures.
- Zero-token capacity/infrastructure failure classification (`inference_state="not_started"`, `failure_kind="capacity"|"infrastructure"`) so pre-inference outages do not waste retry/escalation budget, plus `optimizer.work_state` loop-breaking on repeated identical errors or timeouts and `attempts.recovery_advice` (`resume` / `resume_or_split` / `fix_contract`).
- Refined `routing_policy.assess` and `optimizer.plan` heuristics: optional `task_profile.reasoning`, automatic `high`-effort step-up for deep reasoning / replay / cross-module debugging or review, avoiding unnecessary escalation on bounded low-risk reads/reviews and high-uncertainty low-risk lookups, generation ranking ahead of legacy Codex models, and bootstrap tier/effort overhead weights.
- Parent-context and wire overhead reductions: `hook_context_signature` and `routing_signature` deduplication on `UserPromptSubmit`/`PostToolUse`, shorter MCP `tools/list` schemas, compact `delegate_job` `list` and non-detail `result` payloads, `anti_polling_notice` hints, `worker.OUTPUT_CONTRACT`, and `permissions`/`failure_kind` propagation in `am` handoff records.

## delegate 0.26.5

- Problem: DeepSeek (`deepseek-company-builder` / `deepseek-official-builder`) and other Claude CLI write workers had every `Edit`/`Write` denied, and the parent agent could not choose per-subtask permission tiers (`read-only` / `workspace-write` / `workspace-shell`) directly on dispatch.
- Root cause:
  1. `workspaces.prepare` created worktrees under `~/.claude/delegate/worktrees/<job_id>`, matching Claude CLI's built-in `Edit(**/.claude/**)` / `Edit(~/.claude/**)` protection rules.
  2. `worker.claude_command` hardcoded `--restricted --permission-mode dontAsk`, which denies non-preapproved file edits in `-p` mode and offered no option for `acceptEdits` or `bypassPermissions` + `Bash`.
  3. `worker.claude_worker` ran string redaction before `json.loads(...)`, allowing integer `*TOKEN*` env vars to replace unquoted JSON numbers (such as `"contextWindow": 128000`) with `[REDACTED]`.
- Fix:
  - Added selectable `permissions` (`auto`, `read-only`, `workspace-write`, `workspace-shell`) on `delegate_run`, `delegate_plan`, and `delegate_loop` (`run_spec`), plus optional role-level default `permissions` in `delegate_configure`; explicit `permissions` directly overrides role defaults.
  - Relocated default worktrees outside `.claude/` via `storage.worktree_root()` (`$XDG_DATA_HOME/claude-delegate/worktrees` or `~/.local/share/claude-delegate/worktrees` when state sits under `.claude`, overridable with `DELEGATE_WORKTREE_DIR`).
  - Mapped `claude_command` to `dontAsk` (`Read,Glob,Grep`) for `read-only`, `--restricted --permission-mode acceptEdits` (`Read,Glob,Grep,Edit,Write`) for `workspace-write`, and `--permission-mode bypassPermissions --allow-dangerously-skip-permissions --add-dir <cwd>` (`Read,Glob,Grep,Edit,Write,Bash`) for `workspace-shell`, all with `--permission-prompts none` and recursive MCP/hook isolation intact.
  - Updated `claude_worker` to parse JSON before structured string-only redaction, run `capabilities.local_preflight` for `workspace-shell` hardware/network declarations, and surface `permission_denials` on summaries.
- Verification: Tested with unit suite (`tests/test_subagent_permissions.py` + `tests/`), `compileall`, `claude plugin validate`, and independent validator audit.

## delegate 0.26.4

- Codex host installs pass their selected `CODEX_HOME` to Delegate. Existing Codex hosts using a custom home should set `CODEX_HOME` in `[mcp_servers.delegate.env]` to that same directory.
- Required-file sandbox probes allow 90 seconds for slow storage and 120 seconds for the RPC, subject to the job deadline. Probe timeouts are recorded before inference.

## delegate 0.26.2
- Omitted run work_item derives a stable intent/input-contract key. Equivalent legacy
  main jobs retain dedup/retry/reuse checks without mixing unrelated historical jobs.
  Explicit IDs, bound plans and resume IDs remain authoritative; no fabricated checkpoints.
- Native execution completion is separate from transcript metering. Stop-observed agents
  with missing usage no longer block finish. Report exposes native IDs/coverage/recovery;
  resolve-native requires terminal evidence and never invents usage.
- With incomplete native accounting, finish closes directly after required results are
  collected, so older Stop hooks cannot leave the task permanently closing. Parent scan
  boundary is frozen; excluded final-response usage remains explicit/incomplete.
- See [task identity and completion](TASK-LIFECYCLE.zh-CN.md).
- Validation: 420 tests and independent review; installed CLI fixtures confirm unrelated
  new work reaches planning, same accepted work stays guarded, and stopped/unmetered native
  work can close without claiming complete usage. No real worker replay or inferred checkpoint.

## delegate 0.26.1
- A stable delegate-agent resolver follows the installed user-scoped plugin on every
  CLI invocation. Old conversations keep their SID/jobs and access new arguments via
  the CLI without restarting. Running workers/waits and already-connected MCP engines
  remain pinned; the resolver is not an MCP hot-replacement mechanism.
- Native-only installations retain an explicit frozen fallback. Broken, ambiguous or
  incompatible installed metadata fails closed rather than silently running older code.
- Resolver and launcher updates are atomic; see [old-session bridge](SESSION-BRIDGE.zh-CN.md).
- Validation: 407 tests plus independent review. Activation-switch fixtures preserve
  stdin/session arguments and in-flight engines; an existing old job was queried through
  the installed new CLI with unchanged job bytes. No worker replay or provider inference.

## delegate 0.26.0
- Gate Claude MCP launches on a namespace-specific status observation with required
  capabilities, minimum runtime version and live local process identity. Reset at session
  start; existing monitoring/collection/cancellation remain available through old connections.
- Optional global/provider/role deny_models apply to explicit and automatic choices;
  sol-first requires explicit or evidenced quality escalation for Astra without weakening
  capability floors. Recheck current policy immediately before backend inference.
- Explicit repo/cwd source-input bases preserve old repo-relative semantics. Opt-in
  snapshot_required_files overlays declared dirty/untracked repository inputs only;
  existing same-policy actual-worktree preflight rejects missing files before inference.
- Validation: 401 tests and independent review, including policy changes during backend
  setup, namespace/process handshake guards and selected staged/untracked input snapshots.
  No real-provider inference or complete host reconnect guarantee is claimed.
- Legacy persistent controllers cannot resume new-policy/input work they cannot enforce.
  No accounts, role permissions, default selection mode or model exclusions are changed
  merely by installing this release. See [admission guide](ADMISSION.zh-CN.md).

## delegate 0.25.1
- Coordinate root and locks/ lock files together so immutable older runtimes remain
  mutually exclusive with new callers. Partial acquisition is released on failure.
- GC retains coordination lock inodes and frozen runtimes. An idle flock or an image's
  age cannot prove no live/queued/older process will use it. Retained loops protect
  resume children independently of execution status; no real-store migration is needed.
- Pending notifications discover legacy registrations through the authoritative jobs
  index while avoiding repeated reconciliation of already-settled history. Concurrent
  registrations remain pending when a hook prunes its processed snapshot.
- See [GC scope and mixed versions](GC.zh-CN.md). Existing processes keep their code;
  use the new CLI for GC and restart old MCP connections when their work permits.
- Validation: 389 tests, independent review and installed CLI/hook fixtures covering
  both lock paths, retained runtimes and legacy notifications. No real-store GC or model calls.

## delegate 0.25.0
- Harden runtime image publishing (`runtime-image.json` version stamp, read-only permissions
  before atomic rename, `-B` launcher/bootstrap flags) and align `codex_rpc` `clientInfo`
  with `runtime_image.VERSION`.
- Eliminate WAL `dispatch-<jid>.json` growth, move per-entity lock files under `locks/`,
  maintain `pending_jobs` on session records for bounded hook scans, and add dry-run-first
  store garbage collection (`delegate-agent gc`, `delegate_control action="gc"`).
- Separate `inference_identity` from git/archive `helper_identity` and let `cancel_orphan`
  cleanly recover dead orphaned records.
- Enforce `st.key()` across file-backed helpers, redact Claude CLI diagnostics alongside
  Codex stderr, bound `AGENTS.md`/`CLAUDE.md` ancestor walks against symlinks, cap
  `persistent_tasks.wait()`, fix Feb 29 quota reset parsing, and honor configured
  `model_tiers` and `is_default` provider hints.

## delegate 0.24.0
- Keep eligible models through expected-work estimation; family preferences no longer
  erase quota/cost alternatives or hide empirical candidates beyond the first four rows.
- Within the existing 15% expected-token band, preserve known scarce quota when a healthy
  alternative exists; unknown quota remains unknown. Reserve checks cover all known
  percentage providers; limiting-window pressure includes Claude spend limits.
- Scoped low-risk, low-uncertainty implementation with explicit tests can use the fast
  lane; missing tests or higher risk retain the workhorse/frontier floor.
- Assessments include parent-applied staged execution, risk-based review and compact
  handoff/wait guidance. No classifier calls, automatic workflow launches or new grants.
- Validation: 373 regression tests plus final targeted planner checks and independent
  review. Installed CLI replay covers six task/quota scenarios with network and model
  subprocess calls blocked. These establish routing behavior, not measured billing savings.

## delegate 0.23.2
- Task update accepts inspected successful children with accepted_jobs/evidence, without
  changing the parent's classification or closing it. The entire batch is validated
  before reviews are written; retries preserve existing accepted evidence.
- Legacy verify responses containing exact full terminal text or failure diagnostics
  now record delivery. First uncollected legacy bodies remain visible; subsequent echoes
  can be compacted. Verdict-only receipts and partial text never establish collection.
- MCP initialization reports the canonical frozen-runtime version rather than a separate
  hardcoded string. Installed versions still do not replace already-connected processes.
- Validation: 361 tests, syntax checks and installed CLI/hook simulations. Batched child
  reviews preserve task classification/state; full legacy verification is collected and
  quiet across repeated tools, while partial reports remain guarded. No provider inference.

## delegate 0.23.0
- User CLI help/version/doctor/schema, stdin/file envelopes and direct result/verify
  commands; empty/invalid input reports a concise error instead of JSON tracebacks.
- Verify/archive acknowledgements and repeated auto result requests omit report text,
  with explicit page/summary/file views and continuation/reread/full-artifact handles.
- Full report export is exact UTF-8, atomic/no-clobber and acknowledged after publication;
  failed/empty-path exports do not collect. Existing matching files can be reused.
- A supported PostToolUse hook can compact legacy MCP echo without hiding first modern
  pages or mislabeling the old server as the hook's version. CLI works independently.
- Validation: 347 tests and independent review; installed CLI help/schema/error handling,
  simulated dirty-source builder with unchanged files/index/HEAD, and an exact 264,146-byte
  twelve-finding UTF-8 export. Repeated-result and verify receipts were 1,214/1,329 bytes.
  No real provider inference or live IDE output-replacement test for this milestone.

## delegate 0.22.0
- Explicit durable parent-gated tasks and bounded loop controllers with same-conversation
  continuation, pause/cancel, live child inspection/steering and reviewed step advance.
- Optional file-change triggers and scoped done receipts keep waiting model-free;
  cycle limits, soft token admission budgets and unknown-usage stops bound repetition.
- Frozen controller/runtime, serialized control, journal repair/adoption, stable launch
  keys and late-worker fencing prevent blind inference replay after controller crashes.
- Separate worker ledger, original session ownership, per-cycle retry limits and explicit
  goal evidence preserve accounting/permission/acceptance boundaries. No automatic commits.
- Validation: 335 tests plus real-process Codex/API simulators covering controller
  loss/recovery, exact conversation continuation, archival and reviewed advancement.
  A bounded automatic loop skipped unchanged triggers. No real provider inference.

## delegate 0.21.0
- Required input/output file contracts reject missing/special inputs, file-tool scope
  violations and read-only report-writing conflicts before inference. Explicit lists
  override conservative legacy absolute-path discovery; no permission expansion.
- Codex checks file readability with fixed same-policy command/exec before model turns;
  file-tool builders require relative snapshot references rather than source absolutes.
- Job/serving versions are separately visible, old new-dispatch images warn once, and
  dirty-source failures explain source_inputs or read-only report-text recovery.
- Validation: 312 tests, independent contract review, installed MCP rejection before
  an API job starts, and a simulated Codex file-preflight denial with no account/thread
  or model turn. No real provider inference or rerun of accepted analysis.

## delegate 0.20.0
- Parent-reasoned task_profile derives per-item difficulty/tool requirements; no
  classifier inference or keyword/length-based task scoring. Mixed tasks can use
  different lanes without relabeling their parent ledger.
- Fast Terra/DeepSeek Flash, everyday Sol and demanding Astra preferences apply
  before candidate truncation, respecting capabilities, roles, quotas and catalog support.
- Tests/replay filter file-tool-only providers before discovery. Profile-bearing plans
  bind assessments; retry inherits the item profile and changed accepted inputs replan.
- Automatic effort is capped at xhigh, never max/ultra; failed acceptance can escalate,
  transport/infrastructure failures alone cannot. Explicit user choices remain supported.
- Validation: 299 tests, independent review and installed-CLI replay of local model
  catalogs across fast execution/daily implementation/architecture/file-only cases.
  No classifier/provider inference or live latency benchmark was run.

## delegate 0.19.0
- Complete ordinary review text instead of an 8k preview; larger results have exact
  fingerprinted pages and ready-to-use next_result_call. UTF-8/escaping-aware strict
  JSON budgets prevent transport slicing; collected only after all terminal text ranges.
- notify=true / action=watch retain required collection while leased, process-verified
  completion waiters can let recognized persistent sessions idle. Dead/stale/unknown
  and one-shot modes retain Stop checks; terminal results still need collection.
- Managed CLI wait has no 50-second total cap, returns a completion notice without
  collecting unseen output, and integrates with host background-task facilities.
- Repaired partial-result collection markers from older MCP servers; required tasks
  remain open even if the Stop reminder reaches its loop cap before full delivery.
- Validation: 284 tests, independent review and a 55-second model-free program wait
  under a simulated persistent host. An 86,546-character twelve-finding report was
  reconstructed exactly through four pages. Real IDE wake-up was not exercised.

## delegate 0.18.0
- Fixed-role model/effort auto selects within that role/provider, retaining explicit
  choices, complexity/retry floors and catalog order without changing session mode.
- Catalog exposes global roles and per-provider allowlists; agent_name resolves the
  selected role's provider instead of silently showing only Codex model choices.
- Operation schema enumerates read/write, old read-only labels normalize safely,
  invalid values explain the allowed set before task registration.
- Optional selected source_inputs snapshots carry staged/unstaged/untracked drafts
  and tracked deletions into isolated builder worktrees without modifying source
  files, HEAD or index. Bounded/no-follow file capture, hashes and scoped commits.
- Validation: 268 tests, syntax/annotation review, installed simulated builder with
  exact source/index preservation, and one real company DeepSeek Flash/low Read
  review with result collection and recoverable archival. Official inference and
  a full production review workload were not exercised for this change.

## delegate 0.17.1
- Distinguish captured app-server/code-mode helpers from task/unknown children;
  keep raw pre-teardown counts and commands, prioritize unknown processes in summaries.
- Recheck recorded process identities after teardown. Live helpers still warn;
  missing legacy commands are unclassified, never retrospectively declared harmless.
- Every backend's fresh/resume prompt requires per-item acceptance evidence and
  explicit conflicts; no silent skips, rule changes or assumed-correct baselines.
- Validation: 255 tests (`python3 -m unittest discover -s tests -q`), syntax checks,
  native Codex initialization/process observation and simulated dispatch/cleanup.
  Real GPU workloads and SSH authentication are not established by these checks.

## delegate 0.17.0
- Declare GPU/SSH/task-network requirements and explicit device/TCP targets up front.
- Per-role sandboxed/network/host grants; default unchanged, no automatic host escalation,
  no host permission for read-only roles or command-resource claims by file-tool workers.
- Same-policy non-inference launch preflight, structured coverage/outcomes, allocation
  visibility checks, managed-mode checks and launch-time grant revalidation.
- Capability-aware planning excludes unverified main execution; blocked checks do not
  spend model attempts. Cleanup preserves runtime-validation and owned-artifact boundaries.

## delegate 0.16.0
- Timeout errors include the received value and actual configured numeric range;
  control/catalog/runtime expose finite bounds and explicit zero/unbounded mode.
- Extend queued/running supported jobs with action=extend + extend_seconds, without
  waiting for timeout/resume. Optional wait_seconds waits for worker acknowledgement.
- Revision/value acknowledgements distinguish written settings from a worker read.
  Legacy workers report unconfirmed rather than a fabricated success acknowledgement.
- Timeout cancellation is serialized with extensions; RPCs re-read crossed dynamic
  deadlines while preserving their separate fixed per-request timeouts.

## delegate 0.15.0
- Verified child observations include bounded redacted argv/command_line, cwd and
  capture status. Results include up to eight pre-shutdown child commands even
  without Codex tool-command events; inspect retains the full bounded snapshot.
- Advisory static Python delivery checks after successful execution/authorized
  commit identify missing, uncommitted or external local helpers. No project imports,
  test execution, copying/staging or expanded commit authorization.
- delegate_run(background=true) directly returns a non-required background receipt;
  await_completion=false and a later detach remain compatible.

## delegate 0.14.1
- Preserve a work item's declared complexity/category across pre-inference failures,
  while only real model attempts raise retry model/effort floors.

## delegate 0.14.0
- Workspace Git commands default to 600 seconds; configurable worktree_timeout_seconds
  (10..86400). Owned process groups, heartbeats, cancellation and setup receipts.
- Timed-out checkouts are reused only after identity/HEAD/cleanliness validation.
  Known initialization locks are released after checkout stops; clean failed trees are
  removed without force, changed/untracked/ignored artifacts remain with recovery paths.
- Model-attempt limits and retry escalation exclude proven pre-inference failures,
  including narrowly identified legacy runtime/worktree errors. Unknown or sent model
  requests still count; infrastructure coordination remains in parent cost accounting.
- Current fixed CLI can serve an existing Claude session after deferred MCP reload;
  upgrade errors/hooks give a one-time recovery hint. No automatic task replay.

## delegate 0.13.1
- Refuse jobs from legacy parents missing a frozen runtime identity, before workspace,
  backend, commit or archival side effects. Existing already-running workers remain intact.

## delegate 0.13.0
- Content-addressed read-only runtime images: entrypoints freeze before service imports;
  workers verify the same digest before preparing a workspace. Managed native-host
  launchers point at an image, not a development checkout. Restart old MCP servers.
- Bounded redacted Codex stderr per job, initialization phase/exit-code/tail on disconnect.
- Catalog includes exact agent names, roles and configured timeout bounds; numeric
  validation errors explain the allowed range, including explicit unbounded mode.
- `delegate_job inspect`: owned host/namespace process IDs, active command events,
  log paths, fingerprint and pre-shutdown observation. Canonical state/worktree paths.
- Codex dynamic `delegate_wait` waits for a workspace receipt or verified child exit
  in code, while parent cancellation/steering/heartbeat stay live. No inference during
  the wait itself; tools require experimental app-server support. No automatic retry.
- Finite deadlines warn/steer before shutdown; active work is reported, not detached
  or falsely represented as durable success. Parent can remove limits with timeout=0.
- Worker brief states sandbox, offline/cache, checkpoint and waiting constraints.
  Project-specific flags belong in role/context; no global database/SSH enablement.

## delegate 0.12.0
- Codex and DSH parent adapters, host-specific skills, installer and logical session IDs.
- Parent-aware quota planning/preserve-parent, explicit unknown native-parent usage.
- Non-Claude task finalization without depending on Claude Stop hooks.
- Worker recursion blocked; isolated HOME native backend paths explicitly referenced.

## delegate 0.11.x
- User-configurable default activation; saved off/manual stays authoritative.
- Model/effort workflow playbook; Fable recognition without automatically allowing it.

## delegate 0.10.0
- Explicit timeout_seconds=0, live runtime changes, heartbeats/progress inspection.
- Bounded control RPCs remain; total execution and host notification window separated.

## delegate 0.9.0
- Explicit per-attempt, scoped local commits in clean detached worktrees.
- No runtime push/merge; Git identity, cancellation and crash recovery checks.

## delegate 0.8.0 / am 0.4.0
- Local artifact lookup/publication, bounded question queues, producer receipts and
  stage evidence via am work and delegate_exchange; no automatic model execution.

## Reliability fixes included
- Cosmetic Codex naming no longer blocks task startup.
- Shared/dynamic execution deadlines; cancellation and transient-model cooldowns.
- Large inherited instruction files referenced for mandatory bounded reading.
- Codex/Claude/API conversation archive/resume remains recoverable; worktrees retained.

See installation and capability docs for current limits, account prerequisites and
verification scope. Local smoke tests are not performance or billed-savings guarantees.
