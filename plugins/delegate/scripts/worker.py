"""Owned background workers with durable results and isolated write worktrees."""
from pathlib import Path
from typing import Any
import json
import hashlib
import os
import signal
import stat
import subprocess
import sys
import time
import uuid
import tempfile

import storage as st
import dispatch_policy
from codex_rpc import CodexRPC
from lifecycle import identity, group_running, has_active_group, stop_owned
import thread_cleanup
import credentials
import commits
import runtime
import runtime_image
import worker_wait
import diagnostics
import attempts as at
import workspaces
import delivery_check
import result_delivery
import capabilities
import input_contract
import persistent_tasks
import agy_worker

ACCEPTANCE_POLICY = (
  "ACCEPTANCE INTEGRITY\n"
  "Treat every acceptance item as required. Never silently skip an item or weaken/change criteria, "
  "evaluation rules, tolerances, inputs, tests or expected results merely to make it pass. "
  "An old/baseline result is evidence to check, not assumed ground truth. "
  "If evidence contradicts an acceptance item, preserve the original requirement and explicitly report "
  "the item, conflicting evidence with artifact/command provenance, impact, and proposed correction. "
  "Mark it CONFLICT and request a parent decision; do not claim overall acceptance. "
  "For each item report PASS, FAIL, BLOCKED, NOT_RUN or CONFLICT with evidence/reason. "
  "Unperformed checks are NOT_RUN/BLOCKED, never PASS. Only an explicit parent revision can change "
  "acceptance; disclose that revision and revalidate against it. The parent owns acceptance."
)

OUTPUT_CONTRACT = (
  "OUTPUT CONTRACT\n"
  "Carry the bounded task through its authorized validation. Return evidence the parent can inspect in one pass; "
  "spell out the remaining decision when parent action is necessary. "
  "Keep the final report concise and structured to save parent context (target <= 1200 words unless "
  "acceptance explicitly requests a longer document): "
  "(1) 1-line outcome + compact acceptance table (PASS/FAIL/BLOCKED/NOT_RUN/CONFLICT + command/metric evidence); "
  "(2) changed/created relative paths with 1-line summaries (never paste entire modified files); "
  "(3) unresolved risks, blockers, or exact next verification command. "
  "For Markdown reports begin with the exact heading '## Delegate summary'. In at most 1800 characters "
  "give the conclusion, acceptance outcomes, key evidence references, and anything still unverified. "
  "Place additional detail under '## Details'. Honor a specifically requested output format."
)


def git(cwd: str, *args: str) -> str:
  """Run a bounded Git operation using argument arrays, never a shell."""
  return subprocess.run(["git", "-C", cwd, *args], check=True, capture_output=True,
                        text=True, timeout=st.config().get("worktree_timeout_seconds", workspaces.DEFAULT_TIMEOUT)).stdout.strip()


def prepare(value: dict[str, Any]) -> str:
  """Require a clean source before creating a detached write worktree."""
  if value.get("resume_job") or value["role"]["workspace"] == "read-only":
    return value["cwd"]
  return workspaces.prepare(value)


def commit_instruction(value: dict[str, Any]) -> str:
  """Explain current-attempt permission, including when resuming older instructions."""
  if value.get("allow_commit"):
    return ("Local commit is authorized for paths " + json.dumps(value["commit_paths"]) +
      ". Complete implementation and checks; do not run git add/commit yourself. "
      "The runtime will create the local commit with the approved message after your successful turn. "
      "Report unresolved failures instead of claiming completion. Push/merge remain forbidden.")
  return "Local commit is not authorized in this attempt; leave edits for the parent."


def permission_grant(value: dict[str, Any]) -> str:
  """Describe parent-granted overrides when permissions differ from static role defaults.

  Args:
    value: Job record dictionary.

  Returns:
    Instruction block overriding narrower role text, or empty string when unchanged.
  """
  configured = value.get("configured_role")
  perms = _worker_permissions(value)
  execution = value.get("execution_environment") or {}
  roots = execution.get("writable_roots") or value.get("writable_roots") or []
  net_req = execution.get("network_access_requested")
  overridden = configured is not None and configured.get("workspace") != value["role"]["workspace"]
  if overridden and perms == "read-only":
    if net_req is True or execution.get("network_access"):
      return (
        "PERMISSION GRANT\nParent explicitly restricted this attempt to permissions=read-only "
        "with networkAccess=True; return report text without file edits."
      )
    return (
      "PERMISSION GRANT\nParent explicitly restricted this attempt to permissions=read-only; "
      "do not attempt edits or shell commands even if ROLE mentions editing."
    )
  if (
    overridden
    or perms in {"network-shell", "full-access"}
    or (value["provider"].get("kind", "codex") != "codex" and perms == "workspace-shell")
    or roots
    or net_req is True
  ):
    extras = []
    if roots:
      extras.append("writable_roots=" + json.dumps(roots))
    if execution.get("network_access") or net_req is True:
      extras.append("networkAccess=True")
    detail = (" (" + ", ".join(extras) + ")") if extras else ""
    return (
      "PERMISSION GRANT\nParent explicitly granted permissions="
      + perms
      + detail
      + " for this attempt; this overrides any narrower read-only, file-tools-only, "
      + "or cwd-confined wording in ROLE above."
    )
  return ""


def _worker_permissions(value: dict[str, Any]) -> str:
  """Return the effective subagent permission tier for an existing or new job.

  Args:
    value: Job record dictionary.

  Returns:
    One of ``read-only``, ``workspace-write``, ``workspace-shell``, ``network-shell``, or ``full-access``.

  Raises:
    ValueError: If a non-empty permission field holds an unrecognized or unresolved value.
  """
  raw = (value.get("execution_environment") or {}).get("permissions") or value.get("permissions")
  if raw is not None and raw != "auto":
    if raw not in capabilities.PERMISSIONS:
      raise ValueError("Unsupported worker permissions: " + str(raw))
    return raw
  if value["role"]["workspace"] == "read-only":
    return "read-only"
  return "workspace-shell" if value["provider"].get("kind", "codex") == "codex" else "workspace-write"


def packet(value: dict[str, Any]) -> str:
  """Carry explicit context and ancestor instruction files into every backend."""
  grant = permission_grant(value)
  if value.get("resume_job"):
    parts = [environment_brief(value), ACCEPTANCE_POLICY, OUTPUT_CONTRACT]
    if grant:
      parts.append(grant)
    parts.extend(["Continue the prior role and constraints in the same workspace. "
      "Read any project instructions changed since the previous turn. Do not spawn other agents.",
      ("COMMIT AUTHORIZATION\n" + commit_instruction(value)),
      "FOLLOW-UP\n" + value["task"], "ACCEPTANCE\n" + value["acceptance"], "NEW CONTEXT\n" + value["context"]])
    return "\n\n".join(parts)
  instruction_parts = []
  seen_instructions = set()
  source = Path(value["source_cwd"])
  for directory in reversed([source, *source.parents][:16]):
    for name in ("AGENTS.md", "CLAUDE.md"):
      path = directory / name
      if path.is_symlink() or not path.is_file():
        continue
      resolved = path.resolve()
      if resolved in seen_instructions:
        continue
      seen_instructions.add(resolved)
      try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
      except OSError:
        continue
      with os.fdopen(fd, "r", encoding="utf-8", errors="replace") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
          continue
        text = stream.read(40001)
      if len(text) > 40000:
        instruction_parts.append("REQUIRED INSTRUCTION FILE: " + str(path) +
          ". Before doing the task, read this entire file in bounded chunks with your file tools. "
          "It is referenced instead of inlined due to size. If you cannot read it, report blocked.")
      else:
        instruction_parts.append(str(path) + "\n" + text)
  sections = [
    environment_brief(value),
    ACCEPTANCE_POLICY,
    OUTPUT_CONTRACT,
    "You are a delegated worker. Complete only this task. Do not spawn more agents. "
    "Do not push, merge, send messages, change credentials/configuration, or delete user files. "
    + commit_instruction(value) + " "
    "Do not recursively scan home or filesystem roots. Read applicable child AGENTS.md/CLAUDE.md. "
    "The parent will verify your work. Report changed paths, exact tests and results, unresolved issues. "
    "Tests must not silently depend on untracked/ignored output helpers copied from an earlier workspace. "
    "Keep required helpers in reviewed source/test paths or explicitly report the missing delivery dependency. "
    "If permissions prevent a check, report the limitation; do not bypass permissions.",
    "ROLE\n" + value["role"]["instructions"],
  ]
  if grant:
    sections.append(grant)
  sections.extend([
    "INHERITED PROJECT INSTRUCTIONS\n" + "\n\n".join(instruction_parts),
    "TASK\n" + value["task"], "ACCEPTANCE\n" + value["acceptance"],
    "CONTEXT\n" + value["context"],
  ])
  return "\n\n".join(sections)


def environment_brief(value: dict[str, Any]) -> str:
  """State actual backend limits and checkpoint/wait expectations without guessing project requirements."""
  snapshot = value.get("source_snapshot") or {}
  inputs = ("SOURCE INPUTS: selected repository-root-relative drafts were copied at launch: " +
    json.dumps([r["path"] for r in snapshot.get("files", [])]) +
    ". Other uncommitted edits were not copied. Compare against these inherited inputs; do not discard them. "
    "A scoped authorized commit may include inherited edits only within approved commit_paths.\n") if snapshot else ""
  if value.get("progress_file"):
    inputs += ("COMPUTATION PROGRESS: Before a long wait, atomically save a stage artifact and update " +
               json.dumps(value["progress_file"]) + ' with {"completed":n,"total":N,"checkpoint_note":"resume step"}. '
               "Optionally include checkpoint_file naming a declared output of at most 1 MiB. Update the manifest "
               "after the artifact is durable. Delegate observes it without model calls; verify the final result separately.\n")
  if value.get("required_files") or value.get("output_files"):
    inputs += ("FILE CONTRACT: " + json.dumps({"required_files": value.get("required_files", []),
      "output_files": value.get("output_files", [])}) +
      ". Relative paths refer to this worker's actual cwd and selected draft copies. Use these input paths; "
      "original source paths are not a writable target. Preserve the original acceptance and report conflicts.\n")
  roots = (value.get("execution_environment") or {}).get("writable_roots") or value.get("writable_roots") or []
  if roots:
    inputs += (
      "WRITABLE SHARED ROOTS: "
      + json.dumps(roots)
      + ". Parent explicitly authorized writes inside these directories outside cwd.\n"
    )
  if value["provider"].get("kind", "codex") != "codex":
    perms = _worker_permissions(value)
    if perms == "read-only":
      return (inputs + "RUNTIME: permissions=read-only; scoped read/search file tools only (Read, Glob, Grep); "
        "no file edits, shell, SSH, database access or live steering. Return findings as report text.")
    if perms == "workspace-write":
      return (inputs + "RUNTIME: permissions=workspace-write (isolated Git worktree, permission_mode=acceptEdits); "
        "file tools Read, Glob, Grep, Edit, Write are enabled and auto-accepted inside cwd=" + str(value["cwd"])
        + "; no shell or live steering. Apply edits directly with Edit/Write and report checks for the parent to run.")
    if perms in {"workspace-shell", "network-shell", "full-access"}:
      scope_note = (
        "full host filesystem and network access enabled"
        if perms == "full-access"
        else "Read, Glob, Grep, Edit, Write and Bash shell tools enabled (with network and declared writable_roots)"
        if perms == "network-shell"
        else "Read, Glob, Grep, Edit, Write and Bash shell tools are enabled inside cwd=" + str(value["cwd"])
      )
      return (
        inputs
        + "RUNTIME: permissions="
        + perms
        + " (isolated Git worktree, permission_mode=bypassPermissions); "
        + scope_note
        + "; no live steering. Apply edits in this worktree and run focused validation commands within task "
        + "constraints; never push or merge unless explicitly authorized."
      )
    raise ValueError("Unsupported worker permissions: " + str(perms))
  execution = capabilities.from_job(value)
  waiting = ("Use delegate_wait(path=completion_file) or delegate_wait(pid=owned_pid) instead of repeated short polling/model rounds. "
    "The wait itself uses no inference; process exit/file existence still requires result validation. "
    if value.get("worker_wait_supported", not bool(value.get("thread_id"))) else
    "This legacy resumed thread has no delegate_wait tool; ask the parent to supervise long waits rather than repeatedly polling. ")
  if value.get("worker_wait_checkpoint_supported", not bool(value.get("thread_id"))):
    waiting += ("Before a long wait, save incremental output. Pass checkpoint_note with completed work and a resume step; "
                "checkpoint_file can preserve an existing declared cwd-relative output up to 1 MiB. "
                "For long calculations, have the command update a cwd-relative progress_file atomically with "
                'integer {"completed": n, "total": N}; report completion separately. ')
  roots_note = "; writableRoots=" + json.dumps(execution["writable_roots"]) if execution.get("writable_roots") else ""
  return (inputs + "RUNTIME: approval=never; execution profile=" + execution["profile"] +
    "; sandbox_mode=" + str(execution["sandbox_mode"]) + "; networkAccess=" + str(execution["network_access"]) +
    "; filesystem isolation=" + str(execution["filesystem_isolation"]) + roots_note +
    "; requirements_declared=" + str(execution["declared"]) + ". Requirements=" +
    json.dumps(execution["requirements"]) + ". GPU devices must already be allocated; CUDA_VISIBLE_DEVICES is a hint, "
    "not a lease/device cgroup. Do not override it or use undeclared GPUs. Visible CUDA device IDs are renumbered from 0. "
    "Declared resources are checked before inference; absent declarations mean availability is unknown. "
    "SSH checks do not authenticate or verify host keys. Stop/replan if undeclared capabilities become necessary. "
    "Do not assume a writable home cache. NUMBA_CACHE_DIR is provided in the child environment; keep caches there. "
    "Read project constraints in ROLE/CONTEXT (for example required offline flags); do not invent results for skipped checks. "
    "Long computations must checkpoint incrementally and write a completion receipt atomically after successful exit. "
    "Background commands belong to this job and may be terminated when it ends; do not finish while required computation is active. "
    + waiting +
    "timeout_seconds=" + str(value["timeout_seconds"]) +
    " (0=no total limit). For finite limits, wrap up/checkpoint immediately when warned; only the parent can extend the limit.")


def message_status(job_id: str, index: int, status: str, error: str = "") -> None:
  """Update just one queued steering message without losing later messages."""
  with st.locked():
    value = st.job(job_id)
    value["messages"][index].update(status=status, error=error)
    st.write("job-" + st.key(job_id) + ".json", value)


def codex_worker(value: dict[str, Any], prompt: str) -> dict[str, Any]:
  """Run or resume a Codex turn, capturing final status, output and token usage."""
  job_id = value["id"]
  started = time.monotonic()
  deadline = runtime.deadline(value, started)
  st.update_job(job_id, execution_started_at=time.time(),
                phase="initializing", progress_observable=True)
  runtime.settings(job_id)
  execution = capabilities.from_job(value)
  sandbox = execution["sandbox_mode"]
  if execution["profile"] in {"network", "host"} or execution["preflight"]["status"] == "pending":
    try:
      capabilities.validate_grant(value)
    except ValueError as exc:
      execution["preflight"] = {"status": "blocked", "reason": str(exc), "inference_calls": 0}
      st.update_job(job_id, execution_environment=execution)
      return {"status": "failed", "error": str(exc) + "; no model or resource probe was started"}
  st.update_job(job_id, backend_starting=True)
  def registered(pid: int) -> None:
    rec = identity(pid, include_zombies=True)
    st.update_job(job_id, inference_identity=rec, backend_identity=rec, backend_starting=False)
  try:
    connection = CodexRPC(value["provider"]["command"], on_spawn=registered, deadline=lambda: runtime.live_deadline(job_id, started),
                          cancelled=lambda: st.job(job_id)["cancel_requested"], stderr_path=st.root() / ("stderr-" + st.key(job_id) + ".txt"),
                          env_overrides=capabilities.environment(value))
  except FileNotFoundError:
    st.update_job(job_id, backend_starting=False)
    raise
  secret_values = diagnostics.secrets(dict(os.environ))
  with result_delivery.capture_messages(job_id) as messages, connection as rpc, worker_wait.Waiter(value) as waiter:
    if execution["preflight"]["status"] == "pending":
      st.update_job(job_id, phase="capability-preflight")
      execution["preflight"] = capabilities.preflight(rpc, value)
      st.update_job(job_id, execution_environment=execution)
      if execution["preflight"]["status"] != "passed":
        current = st.job(job_id)
        return {"status": "cancelled" if current.get("cancel_requested") else
                "timed_out" if current.get("runtime_stop_reason") == "timed_out" else "failed",
                "error": execution["preflight"].get("reason", "Required capability preflight did not pass")}
      prompt += "\n\nLAUNCH PREFLIGHT (point-in-time, no reservation/auth/framework guarantee)\n" + json.dumps(execution["preflight"])
    if value.get("required_files") or value.get("output_files"):
      st.update_job(job_id, phase="file-access-preflight", input_access={"status": "pending", "inference_calls": 0})
      try:
        report = input_contract.preflight(rpc, value, capabilities.policy(value))
      except TimeoutError as exc:
        st.update_job(job_id, input_access={"status": "blocked", "error": str(exc), "inference_calls": 0})
        raise
      except (ValueError, RuntimeError) as exc:
        st.update_job(job_id, input_access={"status": "blocked", "error": str(exc), "inference_calls": 0})
        return {"status": "failed", "error": str(exc)}
      st.update_job(job_id, input_access=report)
    account = rpc.call("account/read", {"refreshToken": False}).get("account")
    if not account or account.get("type") != "chatgpt":
      raise ValueError("ChatGPT authentication required; paid API fallback is disabled")
    params = {"model": value["model"], "cwd": value["cwd"], "sandbox": sandbox,
              "approvalPolicy": "never", "modelProvider": "openai",
              "config": {"model_reasoning_effort": value["effort"]}}
    if value.get("thread_id"):
      thread_cleanup.restore(rpc, value["thread_id"], value["session_id"])
      params.update(threadId=value["thread_id"], excludeTurns=True)
      st.update_job(job_id, phase="thread/resume")
      response = rpc.call("thread/resume", params, timeout=120)
    else:
      params["dynamicTools"] = [worker_wait.SPEC]
      params["serviceName"] = "claude_delegate"
      params["threadSource"] = "claude_delegate"
      st.update_job(job_id, phase="thread/start")
      response = rpc.call("thread/start", params, timeout=120)
    thread_id = response["thread"]["id"]
    if value.get("thread_id"):
      if thread_id != value["thread_id"]:
        raise ValueError("Codex resumed a different thread; refusing to start a turn")
    else:
      thread_cleanup.record_start(job_id, thread_id, value["session_id"])
    # threadSource/serviceName already identify ownership; cosmetic naming must
    # not block execution on app-server versions with slow name persistence.
    if reason := runtime.claim_stop(job_id, started):
      return {"status": reason}
    st.update_job(job_id, phase="turn/start")
    policy = capabilities.policy(value)
    # Mark before sending: a lost response can still represent a billable request.
    persistent_tasks.check_child_launch(st.job(job_id))
    dispatch_policy.check_job(st.job(job_id))
    st.update_job(job_id, inference_state="attempted", inference_attempted_at=time.time())
    response = rpc.call("turn/start", {"threadId": thread_id, "model": value["model"],
      "effort": value["effort"], "cwd": value["cwd"], "approvalPolicy": "never", "sandboxPolicy": policy,
      "serviceTierForTurn": "default", "input": [{"type": "text", "text": prompt}]},
      timeout=240)
    turn_id = response["turn"]["id"]
    native_wait = {"worker_wait_total_seconds": 0.0} if value.get("worker_wait_supported") else {}
    st.update_job(job_id, turn_id=turn_id, phase="executing", inference_state="running", **native_wait)
    monitor = worker_wait.ProgressMonitor(value)
    last_control = 0.0
    last_heartbeat = 0.0
    last_progress_write = 0.0
    stop_reason = None
    stop_at = None
    commands: dict[str, dict[str, Any]] = {}
    while True:
      now = time.monotonic()
      if now - last_control >= 1:
        current = runtime.settings(job_id)
        deadline = runtime.deadline(current, started)
        last_control = now
        if (not stop_reason and runtime.warning_due(current, started, now)
            and not ((current.get("worker_wait") or {}).get("state") == "waiting"
                     and (current.get("auto_extend") or deadline - now > 60))):
          warning = {"timeout_seconds": current["timeout_seconds"], "at": time.time(), "delivery": "pending"}
          st.update_job(job_id, timeout_warning=warning)
          waiter.close()
          waiter.drain(rpc)
          try:
            rpc.call("turn/steer", {"threadId": thread_id, "expectedTurnId": turn_id,
              "input": [{"type": "text", "text": "Delegate deadline is approaching. Deliver completed acceptance items now; save incremental checkpoints, "
                "stop starting long work, report still-running commands and unfinished outputs. "
                "Do not claim a background computation completed. Ask parent to extend timeout if needed."}]}, timeout=10)
            warning["delivery"] = "steered"
          except Exception as exc:
            warning.update(delivery="failed", error=str(exc))
          st.update_job(job_id, timeout_warning=warning)
        if not stop_reason and (current["cancel_requested"] or now >= deadline or runtime.extension_budget_reached(current)):
          stop_reason = runtime.claim_stop(job_id, started)
          if stop_reason:
            stop_at = now
            waiter.close()
            # Cancellation/expired task budget must not prevent its own bounded interrupt.
            rpc.cancelled = None
            rpc.deadline = None
            rpc.call("turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=10)
        if not stop_reason:
          for i, message in enumerate(current["messages"]):
            if message["status"] == "queued":
              try:
                rpc.call("turn/steer", {"threadId": thread_id, "expectedTurnId": turn_id,
                         "input": [{"type": "text", "text": message["text"]}]}, timeout=10)
                message_status(job_id, i, "delivered")
              except Exception as exc:
                message_status(job_id, i, "not-delivered", str(exc))
        if now - last_heartbeat > 10:
          monitor.sample()
          st.update_job(job_id, heartbeat=time.time())
          last_heartbeat = now
      if stop_at and now - stop_at > 15:
        outcome = {"status": stop_reason, **result_delivery.codex_report(job_id, messages, stop_reason)}
        break
      if not stop_reason:
        waiter.drain(rpc)
      event = rpc.receive(timeout=0.5)
      if not event:
        continue
      if "id" in event and "method" in event:
        data = event.get("params", {})
        if (not stop_reason and event["method"] == "item/tool/call" and data.get("tool") == "delegate_wait"
            and data.get("threadId") == thread_id and data.get("turnId") == turn_id):
          try:
            waiter.start(event)
          except Exception as exc:
            rpc.send({"id": event["id"], "result": {"success": False,
              "contentItems": [{"type": "inputText", "text": str(exc)}]}})
        else:
          rpc.deny(event)
        continue
      method = event.get("method", "")
      data = event.get("params", {})
      if data.get("threadId") not in {None, thread_id}:
        continue
      if data.get("turnId") not in {None, turn_id}:
        continue
      if method.startswith("item/") and now - last_progress_write >= 10:
        st.update_job(job_id, last_progress_at=time.time(), progress_event=method)
        last_progress_write = now
      if method == "item/completed":
        item = data.get("item", {})
        if item.get("type") == "commandExecution":
          if item.get("exitCode") == 0:
            st.update_job(job_id, last_completed_command_at=time.time())
          commands.pop(item.get("id"), None)
          st.update_job(job_id, active_commands=list(commands.values()))
        result_delivery.add_agent_message(messages, item)
        st.update_job(job_id, last_event=item.get("type", "item"), heartbeat=time.time(), last_progress_at=time.time())
      elif method == "item/started" and data.get("item", {}).get("type") == "commandExecution":
        item = data["item"]
        targets = delivery_check.test_targets(str(item.get("command", "")), str(item.get("cwd") or value["cwd"]))
        if targets:
          with st.locked():
            record = st.job(job_id)
            record["validation_test_paths"] = list(dict.fromkeys(record.get("validation_test_paths", []) + targets))[-64:]
            st.write("job-" + st.key(job_id) + ".json", record)
        commands[item["id"]] = {"id": item["id"], "command": diagnostics.redact(str(item.get("command", "")), secret_values)[:2000],
                                "started_at": time.time()}
        st.update_job(job_id, active_commands=list(commands.values())[:256])
      elif method == "thread/tokenUsage/updated":
        usage = data.get("tokenUsage") or {}
        before = value.get("usage_before", {})
        delta = {k: n - before.get(k, 0) for k, n in usage.get("total", {}).items()
                 if isinstance(n, (int, float))} if isinstance(before, dict) else None
        st.update_job(job_id, usage=usage, usage_delta=delta, usage_observed_at=time.time())
        if value.get("auto_extend"):
          last_control = 0
      elif method == "turn/completed":
        turn = data["turn"]
        if turn["id"] != turn_id:
          continue
        status = stop_reason or {"completed": "completed", "interrupted": "cancelled",
                                 "failed": "failed"}.get(turn["status"], "failed")
        if isinstance(turn.get("error"), dict) and turn["error"].get("codexErrorInfo") == "serverOverloaded":
          st.write("cooldown-" + st.key(value["provider_name"]) + "-" + hashlib.sha256(value["model"].encode()).hexdigest() + ".json", {
            "expires_at": time.time() + 60,
            "status": "limited", "model": value["model"], "observed_at": time.time(),
            "reason": "Model temporarily at capacity; retry after cooldown or explicitly select another model",
            "source": "provider inference response"})
        messages = result_delivery.merge_turn_messages(messages, turn.get("items") or [])
        outcome = {"status": status, **result_delivery.codex_report(job_id, messages, status), "error": turn.get("error")}
        if status == "failed" and not at.positive_usage(st.job(job_id)) and isinstance(turn.get("error"), dict):
          err_info = str(turn["error"].get("codexErrorInfo") or "")
          err_msg = str(turn["error"].get("message") or "").lower()
          if err_info in {"serverOverloaded", "usageLimitReached"} or "at capacity" in err_msg:
            outcome.update(inference_state="not_started", failure_kind="capacity")
        break
    st.update_job(job_id, execution_finished_at=time.time(), phase="collecting-result")
    rpc.deadline = None  # Post-turn metadata uses its own bounded timeout.
    # No extra quota fetch per token/event: one bounded read when the task ends.
    try:
      raw = rpc.call("account/rateLimits/read", timeout=10)
      raw.pop("accountId", None)
      st.update_job(job_id, quota_after={"observed_at": time.time(), "data": raw})
    except Exception:
      pass
  return outcome


def _redact_structured(data: Any, env: dict[str, str], secret_values: list[str]) -> Any:
  """Redact credentials inside parsed JSON structures without corrupting non-string scalars."""
  if isinstance(data, str):
    return diagnostics.redact(credentials.redact(data, env), secret_values)
  if isinstance(data, list):
    return [_redact_structured(item, env, secret_values) for item in data]
  if isinstance(data, dict):
    return {
      diagnostics.redact(credentials.redact(str(k), env), secret_values): _redact_structured(v, env, secret_values)
      for k, v in data.items()
    }
  return data


def claude_command(value: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
  """Build a scoped Claude/Anthropic-compatible CLI worker without recursive plugins."""
  env = {k: v for k, v in os.environ.items() if not k.startswith(("ANTHROPIC_", "ORCA_"))}
  for name in ("CLAUDECODE", "CLAUDE_CODE_SUBAGENT_MODEL", "CLAUDE_CODE_OAUTH_TOKEN",
               "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
               "CLAUDE_CODE_API_TYPE", "CLAUDE_CODE_HEADERS", "CLAUDE_CODE_EFFORT_LEVEL"):
    env.pop(name, None)
  env.update(CLAUDE_CODE_SAFE_MODE="1", DELEGATE_WORKER="1")
  provider = value["provider"]
  if provider["kind"] == "anthropic":
    env.update(credentials.environment(provider))
    # New API jobs keep CLI histories/settings in plugin state, not the main profile.
    # Legacy resumes retain their original home to keep their session accessible.
    if not value.get("resume_job") or value.get("backend_config_dir"):
      env["CLAUDE_CONFIG_DIR"] = value.get("backend_config_dir") or str(
        st.root() / "backend-state" / st.key(value.get("provider_name", provider.get("bridge_account", "anthropic"))))
  perms = _worker_permissions(value)
  execution = value.get("execution_environment") or {}
  roots = execution.get("writable_roots") or value.get("writable_roots") or []
  if perms in {"workspace-shell", "network-shell", "full-access"}:
    env.update(capabilities.environment(value))
  if perms == "read-only":
    tools = "Read,Glob,Grep"
    mode_flags = ["--restricted", "--permission-mode", "dontAsk", "--permission-prompts", "none"]
  elif perms == "workspace-write":
    tools = "Read,Glob,Grep,Edit,Write"
    dir_flags = []
    for d in dict.fromkeys(roots):
      dir_flags.extend(["--add-dir", d])
    mode_flags = ["--restricted", "--permission-mode", "acceptEdits", "--permission-prompts", "none", *dir_flags]
  elif perms in {"workspace-shell", "network-shell", "full-access"}:
    tools = "Read,Glob,Grep,Edit,Write,Bash"
    extra_dirs = [str(Path(value.get("cwd") or ".").resolve()), *roots]
    if perms == "full-access" and value.get("source_cwd"):
      extra_dirs.append(str(Path(value["source_cwd"]).resolve()))
    dir_flags: list[str] = []
    for d in dict.fromkeys(extra_dirs):
      dir_flags.extend(["--add-dir", d])
    mode_flags = [
      "--permission-mode", "bypassPermissions",
      "--allow-dangerously-skip-permissions",
      "--permission-prompts", "none",
      *dir_flags,
    ]
  else:
    raise ValueError("Unsupported worker permissions: " + str(perms))
  command = [provider["command"], "-p", "--output-format", "json", "--model", value["model"],
             "--effort", value["effort"], *mode_flags,
             "--tools", tools, "--allowedTools", tools, "--strict-mcp-config",
             "--mcp-config", '{"mcpServers":{}}', "--settings", '{"disableAllHooks":true}']
  if value.get("thread_id"):
    command.extend(["--resume", value["thread_id"]])
  else:
    command.extend(["--session-id", str(uuid.uuid4())])
  return command, env


def claude_worker(value: dict[str, Any], prompt: str) -> dict[str, Any]:
  """Execute a bounded Claude/Anthropic CLI worker; retain its session ID for follow-up."""
  job_id = value["id"]
  perms = _worker_permissions(value)
  execution = value.get("execution_environment") or {}
  roots = execution.get("writable_roots") or value.get("writable_roots") or []
  try:
    report = input_contract.check(
      value["provider"], value["role"]["workspace"], value["cwd"],
      value.get("required_files", []), value.get("output_files", []),
      probe=True, permissions=perms, writable_roots=roots,
      unrestricted_fs=(capabilities.is_unrestricted_fs(execution) or perms == "full-access"),
    )
  except ValueError as exc:
    st.update_job(job_id, input_access={"status": "blocked", "error": str(exc), "inference_calls": 0})
    return {"status": "failed", "error": str(exc)}
  st.update_job(job_id, input_access=report)
  execution = value.get("execution_environment") or {}
  if execution.get("preflight", {}).get("status") == "pending":
    st.update_job(job_id, phase="capability-preflight")
    execution = {**execution, "preflight": capabilities.local_preflight(value)}
    st.update_job(job_id, execution_environment=execution)
    if execution["preflight"]["status"] != "passed":
      return {"status": "failed",
              "error": execution["preflight"].get("reason", "Required capability preflight did not pass")}
  import cli_history
  cli_history.restore(value)
  command, env = claude_command(value)
  secret_values = diagnostics.secrets(env)
  config_dir = env.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
  Path(config_dir).mkdir(parents=True, mode=0o700, exist_ok=True)
  thread_id = command[-1]
  observed_store = (str(Path(config_dir).resolve()), str((Path(config_dir) / "projects").resolve()))
  st.update_job(job_id, thread_id=thread_id, cli_requested_thread_id=thread_id,
                backend_config_dir=observed_store[0], cli_projects_dir=observed_store[1])
  output_path = st.root() / ("output-" + st.key(job_id) + ".json")
  error_path = st.root() / ("stderr-" + st.key(job_id) + ".txt")
  with tempfile.TemporaryFile(mode="w+") as output, tempfile.TemporaryFile(mode="w+") as error, tempfile.TemporaryFile(mode="w+") as input_file:
    input_file.write(prompt)
    input_file.seek(0)
    persistent_tasks.check_child_launch(st.job(job_id))
    dispatch_policy.check_job(st.job(job_id))
    st.update_job(job_id, backend_starting=True, inference_state="attempted", inference_attempted_at=time.time())
    try:
      proc = subprocess.Popen(command, cwd=value["cwd"], env=env, stdin=input_file,
                              stdout=output, stderr=error, text=True, start_new_session=True)
    except OSError:
      st.update_job(job_id, backend_starting=False, inference_state="not_started")
      raise
    process_identity = identity(proc.pid, include_zombies=True)
    try:
      st.update_job(job_id, inference_identity=process_identity, backend_identity=process_identity, backend_starting=False)
      started = time.monotonic()
      st.update_job(job_id, execution_started_at=time.time(), progress_observable=False, phase="executing")
      runtime.settings(job_id)
      deadline = runtime.deadline(value, started)
      monitor = worker_wait.ProgressMonitor(value)
      observed_exe = None
      while proc.poll() is None:
        try:
          executable = os.readlink(f"/proc/{proc.pid}/exe")
        except OSError:
          executable = None
        if executable and executable != observed_exe:
          actual = cli_history.child_projects(proc.pid, process_identity, thread_id)
          if actual:
            if actual != observed_store:
              st.update_job(job_id, backend_config_dir=actual[0], cli_projects_dir=actual[1])
              observed_store = actual
            observed_exe = executable
        monitor.sample()
        current = runtime.settings(job_id)
        deadline = runtime.deadline(current, started)
        if current["cancel_requested"] or time.monotonic() >= deadline:
          if reason := runtime.claim_stop(job_id, started):
            return {"status": reason}
        st.update_job(job_id, heartbeat=time.time())
        time.sleep(2)
      st.update_job(job_id, execution_finished_at=time.time(), phase="collecting-result")
      output.flush()
      output.seek(0)
      raw_output = output.read()
      try:
        result = _redact_structured(json.loads(raw_output), env, secret_values)
      except ValueError:
        error.seek(0)
        combined = diagnostics.redact(credentials.redact(error.read() + raw_output, env), secret_values)
        raise RuntimeError("Worker failed: " + combined[-4000:])
      if not isinstance(result, dict):
        raise RuntimeError("Worker failed: unexpected JSON output shape")
      if result.get("api_error") == "usage_limit_reached":
        quota_name = "claude-quota.json" if value["provider"]["kind"] == "claude" else "quota-" + st.key(value["provider_name"]) + ".json"
        st.write(quota_name, {"status": "limited", "observed_at": time.time(), "model": value["model"],
                             "source": "provider inference response", "reason": result.get("result"),
                             "data": {"api_error": "usage_limit_reached"}})
      failed = bool(result.get("is_error") or proc.returncode)
      outcome: dict[str, Any] = {
        "status": "failed" if failed else "completed",
        "result": result.get("result", ""), "usage": result.get("usage"),
        "model_usage": result.get("modelUsage"),
        "error": result.get("api_error"),
        "estimated_cost_usd": result.get("total_cost_usd"), "thread_id": thread_id,
      }
      if value["provider"]["kind"] == "claude":
        reported = result.get("effort")
        if reported not in ("low", "medium", "high", "xhigh", "max"):
          reported = None
        outcome["effort_observation"] = {
          "requested": value["effort"], "cli_flag": command[command.index("--effort") + 1],
          "reported": reported,
          "status": "unknown" if reported is None else "confirmed" if reported == value["effort"] else "mismatch",
        }
      if failed and not at.positive_usage({"usage": result.get("usage")}):
        outcome["inference_state"] = "not_started"
        outcome["failure_kind"] = (
          "capacity" if result.get("api_error") == "usage_limit_reached" else "infrastructure"
        )
      if result.get("permission_denials"):
        outcome["permission_denials"] = result["permission_denials"]
      return outcome
    finally:
      try:
        stop_owned(proc, process_identity)
      finally:
        for stream, path in ((output, output_path), (error, error_path)):
          stream.seek(0)
          raw = stream.read()
          try:
            safe = json.dumps(_redact_structured(json.loads(raw), env, secret_values), ensure_ascii=False)
          except ValueError:
            safe = diagnostics.redact(credentials.redact(raw, env), secret_values)
          path.write_text(safe)


def antigravity_worker(value: dict[str, Any], prompt: str) -> dict[str, Any]:
  """Execute a bounded Antigravity (agy) CLI worker and retain its conversation ID.

  Args:
    value: Persisted job record dictionary.
    prompt: Complete worker task packet text.

  Returns:
    Terminal job outcome dictionary for ``worker.main``.
  """
  job_id = value["id"]
  perms = _worker_permissions(value)
  execution = value.get("execution_environment") or {}
  roots = execution.get("writable_roots") or value.get("writable_roots") or []
  try:
    report = input_contract.check(
      value["provider"], value["role"]["workspace"], value["cwd"],
      value.get("required_files", []), value.get("output_files", []),
      probe=True, permissions=perms, writable_roots=roots,
      unrestricted_fs=(capabilities.is_unrestricted_fs(execution) or perms == "full-access"),
    )
  except ValueError as exc:
    st.update_job(job_id, input_access={"status": "blocked", "error": str(exc), "inference_calls": 0})
    return {"status": "failed", "error": str(exc)}
  st.update_job(job_id, input_access=report)
  if execution.get("preflight", {}).get("status") == "pending":
    st.update_job(job_id, phase="capability-preflight")
    execution = {**execution, "preflight": capabilities.local_preflight(value)}
    st.update_job(job_id, execution_environment=execution)
    if execution["preflight"]["status"] != "passed":
      return {
        "status": "failed",
        "error": execution["preflight"].get("reason", "Required capability preflight did not pass"),
      }
  def before_spawn() -> None:
    current = st.job(job_id)
    if current.get("cancel_requested"):
      raise InterruptedError("Antigravity worker cancelled before launch")
    import service
    sample = service.quota(value["provider_name"], refresh=True, session_id=value["session_id"])
    if sample.get("agy_account_id") != value.get("agy_account_id"):
      raise ValueError("AGY account changed before launch; replan")
    agy_worker.check_subscription(sample, value["model"], st.config()["quota_reserve_percent"])
    current = st.job(job_id)
    if current.get("cancel_requested"):
      raise InterruptedError("Antigravity worker cancelled during quota check")
    persistent_tasks.check_child_launch(current)
    check_dispatch(current)
    capabilities.validate_grant(current)

  if perms == "read-only":
    prompt = ("AGY read-only review. Read files only inside this workspace: " + str(value["cwd"]) +
      ". Paths cited inside a brief may refer outside it. Do not open those references. "
      "Use the supplied evidence and return a final text report in this turn. If evidence is missing, "
      "identify the missing file and the conclusions you cannot verify in the report.\n\n" + prompt)
  agy_job = {**value, "prompt": prompt}
  try:
    result = agy_worker.run_agy(agy_job, value["role"], value["provider"], before_spawn=before_spawn)
  except RuntimeError as exc:
    if "ai credits balance is too low" in str(exc).lower():
      raise RuntimeError("AGY declined this subscription-only request. AI credit fallback disabled. "
                         "Check agy usage for the model group and reset time before retrying.") from exc
    raise
  cli_sid = result.get("cli_session")
  outcome: dict[str, Any] = {
    "status": "completed",
    "result": result.get("result", ""),
    "usage": result.get("usage") or None,
    "model_usage": result.get("model_usage") or None,
    "cli_session": cli_sid,
    "thread_id": cli_sid or value.get("thread_id"),
  }
  if not outcome["result"].strip():
    denials = result.get("permission_denials") or []
    actions = list(dict.fromkeys(str(d.get("action") or d.get("tool"))[:120] for d in denials
      if isinstance(d, dict) and (d.get("action") or d.get("tool"))))
    detail = " Denied actions: " + ", ".join(actions[:8]) + "." if actions else ""
    outcome.update(status="failed", error="AGY returned no final text." + detail +
      " Check the brief and workspace scope before another model call.")
  if result.get("native_usage"):
    outcome["agy_usage"] = result["native_usage"]
  if result.get("permission_denials"):
    outcome["permission_denials"] = result["permission_denials"]
  return outcome


def check_dispatch(job: dict[str, Any]) -> None:
  """Verify current policy and the managed attempt immediately before native inference."""
  dispatch_policy.check_job(job)
  if job.get("schedule"):
    import scheduler
    current=st.job(job["id"])
    if (current.get("cancel_requested") or current["status"] not in {"queued","running"}
        or current["schedule"].get("generation")!=job["schedule"].get("generation")):
      raise InterruptedError("Managed attempt was cancelled or superseded")
    scheduler.authorize(current)


def main(job_id: str) -> None:
  """Run exactly one job and always leave a terminal record on handled failures."""
  os.umask(0o077)
  outcome = {"status": "failed", "error": "Worker stopped before completion"}
  runtime_verified = False
  prepared_worktree_here = False
  progress_workspace_ready = False
  def interrupted(signum: int, frame: Any) -> None:
    raise InterruptedError("Worker interrupted by signal " + str(signum))
  signal.signal(signal.SIGTERM, interrupted)
  try:
    value = st.job(job_id)
    st.update_job(job_id, inference_state="not_started", phase="runtime-preflight")
    runtime_image.require_worker(value, Path(__file__).resolve().parent)
    persistent_tasks.check_child_launch(value)
    runtime_verified = True
    check_dispatch(value)
    if value["cancel_requested"]:
      outcome = {"status": "cancelled"}
      return
    st.update_job(job_id, status="running", heartbeat=time.time(), runtime_control_version=1, worker_pid=os.getpid(), worker_identity=identity(os.getpid()))
    cwd = prepare(value)
    prepared_worktree_here = value["role"]["workspace"] == "worktree" and not value.get("resume_job")
    value = st.job(job_id)
    value["cwd"] = cwd
    commits.prepare(value)
    if value.get("progress_file"):
      value["_progress_before_launch"] = worker_wait.read_progress(Path(cwd), value["progress_file"])
    progress_workspace_ready = True
    prompt = packet(value)
    if value["provider"]["kind"] == "codex":
      outcome = codex_worker(value, prompt)
    elif value["provider"]["kind"] == "antigravity":
      outcome = antigravity_worker(value, prompt)
      native_id = outcome.pop("thread_id", None)
      cli_session = outcome.pop("cli_session", None)
      if native_id:
        st.update_job(job_id, thread_id=native_id, cli_session=cli_session)
    else:
      outcome = claude_worker(value, prompt)
  except InterruptedError as exc:
    current = st.job(job_id)
    cancelled = current.get("cancel_requested") or current.get("runtime_stop_reason") == "cancelled"
    outcome = {"status": "cancelled" if cancelled else "failed", "error": str(exc)}
  except TimeoutError as exc:
    current_runtime = st.job(job_id)
    seconds = current_runtime.get("timeout_seconds")
    timed_out = current_runtime.get("runtime_stop_reason") == "timed_out" or bool(
      seconds and current_runtime.get("execution_started_at") and time.time() >= current_runtime["execution_started_at"] + seconds)
    outcome = {"status": "timed_out" if timed_out else "failed", "error": str(exc)}
  except Exception as exc:
    reason = st.job(job_id).get("runtime_stop_reason")
    outcome = {"status": "timed_out" if reason == "timed_out" else "failed", "error": str(exc)}
    if str(exc).startswith("Write delegation requires a clean source repository"):
      st.update_job(job_id, recovery={"action": "select_source_inputs_or_return_report_text",
        "note": "No model was started. Select exact draft paths with source_inputs for a builder, or use a read-only reviewer and return the report as text. Do not commit, stash or discard source changes just to dispatch."})
  finally:
    if progress_workspace_ready and value.get("progress_file"):
      try:
        worker_wait.ProgressMonitor(value).sample(force=True)
      except (OSError, ValueError) as exc:
        outcome["progress_warning"] = str(exc)[:300]
    current = st.job(job_id)
    if runtime_verified:
      runtime.finalize_shutdown(current)
      current = st.job(job_id)
    if (runtime_verified and prepared_worktree_here and (current.get("execution_environment") or {}).get("preflight", {}).get("status") == "blocked"
        and current.get("workspace_setup", {}).get("created_by_job") and not current.get("resume_job")
        and not at.model_attempted(current)
        and not has_active_group(current)):
      workspaces.rollback(job_id, current["workspace_setup"]["source_root"], Path(current["worktree"]))
      st.update_job(job_id, phase="capability-preflight-blocked")
      current = st.job(job_id)
    if outcome.get("status") in {"failed", "timed_out"}:
      if outcome.get("inference_state") == "not_started":
        st.update_job(job_id, inference_state="not_started")
        current = st.job(job_id)
      failure_kind = outcome.get("failure_kind") or (
        "model_or_transport" if at.model_attempted(current) else "infrastructure"
      )
      st.update_job(job_id, failure_kind=failure_kind)
    if not runtime_verified:
      # A legacy parent can copy a previous thread ID into a new receipt. Never
      # archive it or start cleanup backends when this worker rejected provenance.
      recovery = {"action": "use_current_cli_or_new_session",
        "command": "delegate-agent call", "session_id": current["session_id"],
        "note": "Same session/task state and current authorization checks; no automatic replay"}
      if current.get("loop_id"):
        recovery.update(action="inspect_persistent_task", loop_id=current["loop_id"])
      st.update_job(job_id, **outcome, finished_at=time.time(), recovery=recovery)
    elif has_active_group(current):
      st.update_job(job_id, status="orphaned", error="Backend cleanup is unconfirmed; inspect before resuming")
    else:
      native_history = current.get("thread_id") or (
        current["provider"]["kind"] == "antigravity" and current.get("agy_history_origin")
        and current.get("inference_state") != "not_started")
      if (native_history
          and (current.get("execution_environment") or {}).get("preflight", {}).get("status") != "blocked"):
        st.update_job(job_id, status="archiving")
        try:
          thread_cleanup.archive(job_id, finishing=True)
        except Exception as exc:
          field = {"codex":"codex_session", "antigravity":"agy_session"}.get(current["provider"]["kind"], "cli_session")
          st.update_job(job_id, **{field: {"status": "pending", "error": str(exc)}})
      current = st.job(job_id)
      if has_active_group(current):
        st.update_job(job_id, status="orphaned", error="Cleanup backend is unconfirmed; inspect before resuming")
      else:
        if current.get("cancel_requested"):
          outcome.update(status="cancelled")
        if current.get("allow_commit") and outcome.get("status") == "completed":
          try:
            receipt = commits.create(st.job(job_id))
            st.update_job(job_id, git_commit=receipt)
          except InterruptedError as exc:
            st.update_job(job_id, git_commit={"status": "cancelled", "error": str(exc)})
            outcome.update(status="cancelled", error=str(exc))
          except Exception as exc:
            st.update_job(job_id, git_commit={"status": "failed", "error": str(exc), "work_preserved": True})
            outcome.update(status="failed", error="Local commit failed: " + str(exc))
        final_state = st.job(job_id)
        if outcome.get("status") == "completed":
          st.update_job(job_id, delivery_check=delivery_check.check(final_state))
          final_state = st.job(job_id)
        if final_state.get("cancel_requested"):
          outcome.update(status="cancelled")
        if has_active_group(final_state):
          st.update_job(job_id, status="orphaned", error="Commit backend cleanup is unconfirmed; inspect before resuming")
        else:
          st.update_job(job_id, **outcome, finished_at=time.time())
    try:
      import handoff
      handoff.sync(st.job(job_id)["session_id"])
    except Exception:
      pass  # Durable job state remains the recovery source for the next sync.


if __name__ == "__main__":
  import scheduler
  if scheduler.attach(sys.argv[1], sys.argv[2] if len(sys.argv) == 3 else None):
    main(sys.argv[1])
