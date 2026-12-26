"""Discoverable parent CLI; explicit protocols remain separate from the MCP stdio stream."""
from pathlib import Path
from typing import Any, Callable
import argparse
import hashlib
import inspect
import json
import os
import shlex
import stat
import sys

import attempts as at
import capabilities
import completion
import delivery
import gc_store
import dispatch_metrics
import hosts
from lifecycle import ACTIVE, reconcile
import persistent_tasks
import result_delivery
import runtime_gate
import runtime_image
import storage as st

HELP = """Zero-heredoc cross-host commands (Claude, Codex, Antigravity/agy, DeepSeek/dsh):
  delegate-agent advise "Refactor auth token flow" --host auto --files src/auth.py
  delegate-agent ask codex-review "Audit v0.28 changes" --review-gate --files src/auth.py
  delegate-agent ask agy "Independent architecture review" --blind --workflow dual-plan

JSON protocol (normal delegate tool names and arguments):
  delegate-agent call <<'JSON'
  {"name":"delegate_job","arguments":{"session_id":"SID","action":"result","job_id":"JOB"}}
  JSON
  delegate-agent call --input request.json
  delegate-agent call codex < request.json  # native parent; dsh/antigravity also supported

Full report, no report-body echo or private job-JSON parsing:
  delegate-agent result JOB --session-id SID --output /tmp/review.md
  delegate-agent verify JOB --session-id SID --verdict accepted --evidence "Checked the complete report"

Dirty source builder: use source_inputs=["README.md","doc/PLAN.md"] inside
delegate_run arguments, plus operation="write".
"""

ALL_HOST_CHOICES: list[str] = ["auto", "claude", "codex", "antigravity", "agy", "dsh"]
_SENSITIVE_FALLBACK_TOKENS: tuple[str, ...] = (
  "auth", "login", "token", "secret", "cred", "permission", "acl",
  "billing", "payment", "money", "feishu", "webhook", "publish", "prod",
)


def read_text(name: str | None, maximum: int = 1048576, label: str = "JSON") -> str:
  """Read bounded stdin or a regular file; empty input never produces a JSON traceback."""
  if name is None or name == "-":
    if name is None and sys.stdin.isatty():
      raise ValueError("No JSON input. Use a quoted heredoc or --input request.json; see call --help")
    text = sys.stdin.read(maximum + 1)
  else:
    fd = os.open(Path(name).expanduser(), os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
      if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        raise ValueError("Input must be a regular text file")
      text = stream.read(maximum + 1)
  if len(text) > maximum:
    raise ValueError("CLI input exceeds its bounded text limit")
  if not text.strip():
    if label != "JSON":
      raise ValueError(label + " input is empty")
    raise ValueError(
      'No JSON input. Expected {"name":"delegate_job",'
      '"arguments":{"session_id":"SID","action":"result","job_id":"JOB"}}; see call --help'
    )
  return text


def payload(name: str | None) -> dict[str, Any]:
  """Validate the documented envelope before any dispatch side effects."""
  try:
    value = json.loads(read_text(name))
  except json.JSONDecodeError as exc:
    raise ValueError(f"Invalid JSON input at line {exc.lineno}, column {exc.colno}; see call --help") from None
  if not isinstance(value, dict):
    raise ValueError("CLI input must be a JSON object")
  return value


def resolve_caller_host(host: str | None) -> str:
  """Resolve canonical caller host from CLI ``--host`` or ambient host session variables.

  Args:
    host: Explicit host flag (``auto``, ``claude``, ``codex``, ``antigravity``, ``agy``, ``dsh``) or None.

  Returns:
    Canonical caller host string (``claude``, ``codex``, ``antigravity``, or ``dsh``).
  """
  if host and host != "auto":
    return hosts.HOST_ALIASES.get(host, host)
  existing = os.environ.get("DELEGATE_CALLER_HOST", "").strip()
  if existing and existing != "auto":
    return hosts.HOST_ALIASES.get(existing, existing)
  if os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip() or os.environ.get("ANTIGRAVITY_CLI", "").strip():
    return "antigravity"
  if os.environ.get("CODEX_THREAD_ID", "").strip() or os.environ.get("CODEX_CI", "").strip():
    return "codex"
  if os.environ.get("DSH_SESSION_ID", "").strip() or os.environ.get("DSH_PROFILE", "").strip():
    return "dsh"
  if os.environ.get("CLAUDE_SESSION_ID", "").strip() or os.environ.get("CLAUDECODE", "").strip():
    return "claude"
  return "claude"


def set_host(host: str | None) -> None:
  """Preserve host namespace checking for both legacy and convenience commands."""
  if host:
    os.environ["DELEGATE_CALLER_HOST"] = resolve_caller_host(host)


def _normalize_file_args(raw_files: list[str] | None) -> list[str]:
  """Expand space- or comma-separated ``--files`` arguments into a deduplicated path list."""
  if not raw_files:
    return []
  items: list[str] = []
  for token in raw_files:
    for part in str(token).split(","):
      cleaned = part.strip()
      if cleaned and cleaned not in items:
        items.append(cleaned)
  return items


def _fallback_recommend(
  task: str,
  caller_host: str,
  workflow: str,
  files: list[str],
  estimated_lines: int | None,
  configured_agents: dict[str, Any],
) -> dict[str, Any]:
  """Provide zero-token deterministic routing advice when ``advisory`` module is unavailable."""
  haystack = " ".join([task, *files]).lower()
  sensitive = any(tok in haystack for tok in _SENSITIVE_FALLBACK_TOKENS)
  if estimated_lines is not None and estimated_lines <= 40 and workflow in {"auto", "frontend"}:
    return {
      "action": "keep_inline",
      "workflow": workflow,
      "agent": None,
      "model": None,
      "effort": None,
      "blind_context": False,
      "review_gate": False,
      "max_review_rounds": 2,
      "sensitive_scope": sensitive,
      "reason": "Small bounded edit (<=40 lines); keep inline to avoid delegation handoff overhead.",
    }
  wf = workflow
  if wf == "auto":
    if any(k in haystack for k in ("review", "audit", "gate", "verify")):
      wf = "gate-review"
    elif any(k in haystack for k in ("architecture", "design", "second opinion", "plan")):
      wf = "dual-plan"
    elif any(k in haystack for k in ("copy", "ux", "wording")):
      wf = "copy-ux"
    else:
      wf = "backend-module"
  if wf in {"dual-plan", "copy-ux"}:
    agent = "claude-reviewer" if caller_host == "antigravity" else (
      "agy-advisor" if "agy-advisor" in configured_agents else "codex-reviewer"
    )
    return {
      "action": "dual_opinion" if wf == "dual-plan" else "delegate",
      "workflow": wf,
      "agent": agent,
      "model": "gemini-4-neon-high" if agent.startswith("agy-") else "sonnet",
      "effort": "high",
      "blind_context": wf == "dual-plan",
      "review_gate": False,
      "max_review_rounds": 2,
      "sensitive_scope": sensitive,
      "reason": "Complementary cross-model perspective selected in 0 model tokens.",
    }
  if wf == "gate-review":
    return {
      "action": "delegate",
      "workflow": wf,
      "agent": "codex-reviewer",
      "model": "gpt-6.2-sol",
      "effort": "xhigh" if sensitive else "high",
      "blind_context": False,
      "review_gate": True,
      "max_review_rounds": 2,
      "sensitive_scope": sensitive,
      "reason": "2-tier BLOCKING/ADVISORY pre-merge gate review (max 2 rounds).",
    }
  return {
    "action": "delegate",
    "workflow": wf,
    "agent": "codex-builder" if "codex-builder" in configured_agents else "codex-reviewer",
    "model": "gpt-6.2-sol",
    "effort": "medium",
    "blind_context": False,
    "review_gate": False,
    "max_review_rounds": 2,
    "sensitive_scope": sensitive,
    "reason": "Self-contained implementation module routed to Codex Sol.",
  }


def _recommend(
  task: str,
  caller_host: str,
  workflow: str = "auto",
  files: list[str] | None = None,
  estimated_lines: int | None = None,
  task_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Invoke ``advisory.recommend`` lazily with graceful zero-token fallback."""
  cfg_agents = st.config().get("agents", {})
  req_files = files or []
  try:
    import advisory  # type: ignore[import-not-found]
    return advisory.recommend(
      task,
      caller_host=caller_host,
      workflow=workflow,
      required_files=req_files or None,
      estimated_lines=estimated_lines,
      configured_agents=cfg_agents,
      task_profile=task_profile,
    )
  except ImportError:
    return _fallback_recommend(task, caller_host, workflow, req_files, estimated_lines, cfg_agents)


def _fallback_contract_snippet(blind_context: bool = False, review_gate: bool = False) -> str:
  """Build compact contract instructions if ``advisory.contract_snippet`` is not yet loaded."""
  parts: list[str] = []
  if blind_context:
    parts.append(
      "BLIND OPINION: Form an independent plan from raw goal and verified code facts only; "
      "tag unverified assumptions [speculative]."
    )
  if review_gate:
    parts.append(
      "REVIEW GATE (2-tier): Mark BLOCKING only for concrete math/money bugs, data loss, "
      "auth/permission bypass, bad external mutation, or crash with trigger; all else ADVISORY."
    )
  return "\n".join(parts)


def _contract_snippet(workflow: str, blind_context: bool, review_gate: bool) -> str:
  """Return optional blind/review-gate contract snippet with 0 tokens on standard runs."""
  if not blind_context and not review_gate:
    return ""
  try:
    import advisory  # type: ignore[import-not-found]
    return str(
      advisory.contract_snippet(workflow=workflow, blind_context=blind_context, review_gate=review_gate)
    )
  except ImportError:
    return _fallback_contract_snippet(blind_context=blind_context, review_gate=review_gate)


def _format_advise_text(rec: dict[str, Any], caller_host: str, task: str, files: list[str] | None = None,
                        estimated_lines: int | None = None) -> str:
  """Format ``advisory.recommend`` output into a compact 2-3 line summary."""
  action = str(rec.get("action") or "delegate")
  wf = str(rec.get("workflow") or "auto")
  agent = rec.get("agent") or "inline"
  model = rec.get("model") or "-"
  effort = rec.get("effort") or "-"
  tags: list[str] = []
  if rec.get("blind_context"):
    tags.append("blind")
  if rec.get("review_gate"):
    tags.append(f"review-gate(max={rec.get('max_review_rounds', 2)})")
  if rec.get("sensitive_scope"):
    tags.append("sensitive")
  tag_suffix = (" [" + ", ".join(tags) + "]") if tags else ""
  line1 = f"[advise host={caller_host} workflow={wf} action={action}] {agent} {model}/{effort}{tag_suffix}"
  line2 = "reason: " + str(rec.get("reason") or "Deterministic zero-token route.")
  if action == "keep_inline":
    line3 = "next: keep inline in current host session (skip worker handoff)"
  elif action == "escalate_to_user" or not rec.get("agent"):
    line3 = "next: review round cap reached; summarize options and escalate decision to user"
  else:
    flags = " --host " + shlex.quote(caller_host)
    if wf and wf != "auto":
      flags += " --workflow " + shlex.quote(wf)
    if rec.get("blind_context"):
      flags += " --blind"
    if rec.get("review_gate"):
      flags += " --review-gate"
    if files:
      flags += " --files " + shlex.join(files)
    if estimated_lines is not None:
      flags += f" --lines {estimated_lines}"
    # Avoid turning a truncated preview into an executable task.
    prompt = shlex.quote(task) if task and len(task) <= 160 and "\n" not in task else "-"
    line3 = f"next: delegate-agent ask auto {prompt}{flags}"
  return "\n".join((line1, line2, line3))


def _ensure_host_session(caller_host: str, explicit_session_id: str | None, resolved_cwd: str) -> str:
  """Register or reuse a deterministic per-host ``session_id`` without manual ``delegate_host``."""
  os.environ["DELEGATE_CALLER_HOST"] = caller_host
  if explicit_session_id:
    sid = st.key(explicit_session_id)
    with st.locked():
      existing = st.read("session-" + sid + ".json")
      if existing is None:
        state = st.session(sid)
        state["host_kind"] = caller_host
        if caller_host == "codex":
          state["parent_provider"] = "codex"
        st.save_session(sid, state)
    hosts.check({"session_id": sid})
    return sid

  cwd_token = "cwd-" + hashlib.sha256(resolved_cwd.encode("utf-8")).hexdigest()[:24]
  if caller_host in hosts.NATIVE_HOSTS:
    env_var = {
      "antigravity": "ANTIGRAVITY_CONVERSATION_ID",
      "codex": "CODEX_THREAD_ID",
      "dsh": "DSH_SESSION_ID",
    }[caller_host]
    native = os.environ.get(env_var, "").strip() or cwd_token
    return str(hosts.connect(native_session_id=native[:200])["session_id"])

  raw_claude = os.environ.get("CLAUDE_SESSION_ID", "").strip()
  if raw_claude:
    try:
      valid_key = st.key(raw_claude)
      existing_claude = st.read("session-" + valid_key + ".json")
      if existing_claude is not None and existing_claude.get("host_kind", "claude") == "claude":
        return valid_key
    except ValueError:
      pass
  native_claude = raw_claude or cwd_token
  sid = "claude-" + hashlib.sha256(native_claude.encode("utf-8")).hexdigest()[:32]
  with st.locked():
    if st.read("session-" + sid + ".json") is None:
      state = st.session(sid)
      state["host_kind"] = "claude"
      st.save_session(sid, state)
  return sid


def _pick_deepseek_agent(cfg: dict[str, Any], write_mode: bool) -> str:
  """Select the best configured DeepSeek/Anthropic-bridge role for ``deepseek`` shorthand."""
  agents = cfg.get("agents", {})
  providers = cfg.get("providers", {})
  desired_ws = "worktree" if write_mode else "read-only"
  candidates: list[tuple[int, str]] = []
  for name, role in agents.items():
    prov_name = role.get("provider", "")
    prov = providers.get(prov_name, {})
    is_ds = "deepseek" in name.lower() or "deepseek" in prov_name.lower() or prov.get("kind") == "anthropic"
    if not is_ds:
      continue
    score = 0
    if role.get("enabled") and prov.get("enabled"):
      score += 4
    elif role.get("enabled"):
      score += 2
    if role.get("workspace") == desired_ws:
      score += 2
    if "deepseek" in name.lower() or "deepseek" in prov_name.lower():
      score += 1
    candidates.append((score, name))
  if candidates:
    candidates.sort(key=lambda item: (-item[0], item[1]))
    return candidates[0][1]
  return "deepseek-docs"


def resolve_ask_target(
  target: str,
  cfg: dict[str, Any],
  *,
  caller_host: str,
  task: str,
  workflow: str,
  files: list[str],
  permissions: str,
  operation: str | None = None,
  estimated_lines: int | None = None,
  task_profile: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any] | None]:
  """Map ``delegate-agent ask <target>`` shorthand to a concrete configured agent name.

  Args:
    target: Shorthand alias, auto for cross-provider planning, or exact configured agent name.
    cfg: Current delegate configuration dictionary.
    caller_host: Canonical caller host string.
    task: Task instruction string.
    workflow: Requested advisory workflow name.
    files: Normalized required file list.
    permissions: Normalized permission tier or ``auto``.
    operation: Optional explicit read or write intent.
    estimated_lines: Optional estimated changed line count for inline break-even check.

  Returns:
    Tuple of ``(agent_name, advisory_recommendation_or_none)``.

  Raises:
    ValueError: If ``target`` is empty or unrecognized.
  """
  agents = cfg.get("agents", {})
  providers = cfg.get("providers", {})
  key = (target or "").strip()
  if not key:
    raise ValueError("ask requires a non-empty target (e.g. codex-review, agy, claude, deepseek, auto)")
  if key in agents:
    return key, None

  norm_perms = capabilities.normalize_permissions(permissions)
  write_mode = operation == "write" if operation else norm_perms not in {"auto", "read-only"}
  lowered = key.lower()
  if lowered == "auto":
    rec = _recommend(
      task, caller_host=caller_host, workflow=workflow, files=files, estimated_lines=estimated_lines,
      task_profile=task_profile,
    )
    return "auto", rec

  direct_map = {
    "codex": "codex-builder" if write_mode and "codex-builder" in agents else "codex-reviewer",
    "codex-review": "codex-reviewer",
    "codex-build": "codex-builder",
    "agy": "agy-builder" if write_mode and "agy-builder" in agents else "agy-advisor",
    "antigravity": "agy-builder" if write_mode and "agy-builder" in agents else "agy-advisor",
    "gemini": "agy-builder" if write_mode and "agy-builder" in agents else "agy-advisor",
    "agy-review": "agy-advisor",
    "gemini-review": "agy-advisor",
    "agy-build": "agy-builder",
    "gemini-build": "agy-builder",
    "claude": (
      "claude-builder"
      if write_mode and "claude-builder" in agents
      else ("claude-reviewer" if "claude-reviewer" in agents else "claude-explorer")
    ),
    "claude-review": "claude-reviewer",
    "claude-build": "claude-builder",
  }
  if lowered in direct_map:
    mapped = direct_map[lowered]
    if mapped in agents:
      return mapped, None
    if lowered in {"agy", "antigravity", "gemini", "agy-review", "gemini-review", "agy-build", "gemini-build"}:
      for name, role in agents.items():
        if role.get("provider") == "antigravity":
          return name, None
    return mapped, None
  if lowered in {"deepseek", "dsh", "deepseek-review", "deepseek-build"}:
    ds_write = write_mode or lowered == "deepseek-build"
    return _pick_deepseek_agent(cfg, write_mode=ds_write), None
  raise ValueError(
    "Unknown target '" + key + "'; use codex, codex-review, codex-build, agy, gemini, deepseek, "
    "claude, claude-review, claude-build, auto, or an exact configured agent name"
  )


def _resolve_model_effort(
  agent_name: str,
  cfg: dict[str, Any],
  explicit_model: str | None,
  explicit_effort: str | None,
  advisory_rec: dict[str, Any] | None,
  review_gate: bool,
  files: list[str],
  task: str,
) -> tuple[str, str]:
  """Select ``(model, effort)`` preserving explicit CLI flags while handling Antigravity defaults."""
  role = cfg.get("agents", {}).get(agent_name, {})
  provider = cfg.get("providers", {}).get(role.get("provider", ""), {})
  model = (explicit_model or "").strip()
  effort = (explicit_effort or "").strip()
  if advisory_rec and advisory_rec.get("agent") == agent_name:
    if not model and isinstance(advisory_rec.get("model"), str):
      model = advisory_rec["model"]
    if not effort and isinstance(advisory_rec.get("effort"), str):
      effort = advisory_rec["effort"]
  if provider.get("kind") == "antigravity":
    import agy_worker
    if not explicit_model or explicit_model == "auto":
      if cfg.get("model_policy", {}).get("latest_only"):
        return "auto", effort or "auto"
    cat = agy_worker.catalog(provider)
    if not model or model == "auto":
      model = str(role.get("default_model") or cat.get("default_model") or agy_worker.DEFAULT_MODELS[0])
      if effort and effort != "auto" and agy_worker.pinned_effort(model) not in (None, effort):
        return "auto", effort
    if not effort or effort == "auto":
      effort = agy_worker.pinned_effort(model) or ("high" if role.get("workspace") == "read-only" else "medium")
    return model, effort
  if not model:
    if review_gate and provider.get("kind") == "codex":
      model = "auto"
    else:
      model = "auto"
  if not effort:
    if review_gate and provider.get("kind") == "codex":
      haystack = " ".join([task, *files]).lower()
      effort = "xhigh" if any(tok in haystack for tok in _SENSITIVE_FALLBACK_TOKENS) else "high"
    else:
      effort = "auto"
  return model, effort


def _run_ask(args: argparse.Namespace) -> int:
  """Execute ``delegate-agent ask`` and print ultra-compact worker output."""
  import service
  caller = resolve_caller_host(args.host)
  os.environ["DELEGATE_CALLER_HOST"] = caller
  workdir = str(Path(args.cwd or os.getcwd()).resolve(strict=True))
  sid = _ensure_host_session(caller, args.session_id, workdir)
  files = _normalize_file_args(args.files)
  task_text = read_text("-", 100000, "Task") if args.task == "-" else str(args.task)
  if not task_text.strip():
    raise ValueError("Task text cannot be empty")
  cfg = st.config()
  perms = capabilities.normalize_permissions(args.permissions)
  effective_wf = (
    "gate-review"
    if ((args.review_gate or args.review_of) and args.workflow == "auto")
    else ("dual-plan" if (args.blind and args.workflow == "auto") else args.workflow)
  )
  if args.target is None:
    service.qualify_implicit_route({"task": task_text, "task_profile": args.task_profile, "workflow": effective_wf,
      "operation": args.operation or "read", "permissions": perms, "required_files": files, "progress_file": args.progress_file,
      "acceptance": args.acceptance or "", "escalate": args.escalate, "review_of": args.review_of, "auto_extend": args.auto_extend})
  agent_name, adv_rec = resolve_ask_target(
    args.target or "auto",
    cfg,
    caller_host=caller,
    task=task_text,
    workflow=effective_wf,
    files=files,
    permissions=perms,
    operation=args.operation,
    estimated_lines=args.lines,
    task_profile=args.task_profile,
  )
  automatic = agent_name == "auto"
  pinned = any(value not in (None, "auto") for value in (args.model, args.effort))
  if automatic and not pinned and (adv_rec or {}).get("action") in {"keep_inline", "escalate_to_user"} and not (
      args.task_profile or args.operation or args.progress_file or files or perms != "auto" or args.review_gate or args.blind
      or effective_wf in {"dual-plan", "gate-review"}):
    act = str((adv_rec or {}).get("action"))
    wf = str((adv_rec or {}).get("workflow") or effective_wf or "auto")
    reason = str((adv_rec or {}).get("reason") or "Handle inline without spawning a worker.")
    print(f"[ask auto action={act} host={caller} workflow={wf}]")
    print("reason: " + reason)
    return 0
  blind = bool(args.blind or (adv_rec or {}).get("blind_context"))
  gate = bool(args.review_gate or (adv_rec or {}).get("review_gate"))
  if automatic:
    effective_wf = (adv_rec or {}).get("workflow") or effective_wf
    model, effort = args.model or "auto", args.effort or "auto"
  else:
    model, effort = _resolve_model_effort(agent_name, cfg, args.model, args.effort, None, gate, files, task_text)
  role_hint = (adv_rec or {}).get("agent") if automatic else agent_name
  role = cfg.get("agents", {}).get(role_hint, {})
  is_write = perms not in {"auto", "read-only"} or (perms == "auto" and role.get("workspace") == "worktree")
  operation = args.operation or ("write" if is_write else "read")
  if args.operation and (not automatic or perms != "auto") and (operation == "write") != is_write:
    raise ValueError("--operation conflicts with the selected role or --permissions")
  acceptance = args.acceptance or (
    "Return a 2-tier BLOCKING vs ADVISORY review with file:line evidence."
    if gate
    else "Complete the requested task and report concrete evidence concisely."
  )
  rationale = f"CLI ask ({caller} -> {agent_name}, workflow={effective_wf})"
  starter = getattr(service, "start", None) or service.run
  sig_params = inspect.signature(starter).parameters
  context_text = ""
  call_kwargs: dict[str, Any] = {
    "session_id": sid,
    "agent": agent_name,
    "model": model,
    "effort": effort,
    "task": task_text,
    "acceptance": acceptance,
    "rationale": rationale,
    "cwd": workdir,
    "one_shot": True,
    "operation": operation,
    "permissions": perms,
    "required_files": files or None,
    "background": bool(args.background),
  }
  if "workflow" in sig_params:
    call_kwargs["workflow"] = effective_wf
  if "blind_context" in sig_params:
    call_kwargs["blind_context"] = blind
  if "review_gate" in sig_params:
    call_kwargs["review_gate"] = gate
  if (blind or gate) and ("blind_context" not in sig_params or "review_gate" not in sig_params):
    context_text = _contract_snippet(effective_wf, blind, gate)
  call_kwargs["context"] = context_text
  if args.escalate:
    call_kwargs["escalate"] = True
  if args.review_of is not None:
    call_kwargs["review_of"] = args.review_of
  if args.capacity_wait_seconds is not None:
    call_kwargs["capacity_wait_seconds"] = args.capacity_wait_seconds
  if args.timeout_seconds is not None:
    call_kwargs["timeout_seconds"] = args.timeout_seconds
  if args.auto_extend is not None:
    call_kwargs["auto_extend"] = args.auto_extend
  for key in ("durable","resume_job","wake_mode"):
    if getattr(args,key) is not None:call_kwargs[key]=getattr(args,key)
  if args.request_id is not None:
    call_kwargs["request_id"] = args.request_id
  if args.work_item is not None:
    call_kwargs["work_item"] = args.work_item
  if args.progress_file is not None:
    call_kwargs["progress_file"] = args.progress_file
  if args.task_profile is not None:
    call_kwargs["task_profile"] = args.task_profile
  if args.lines is not None:
    call_kwargs["estimated_lines"] = args.lines

  receipt = starter(**call_kwargs)
  if not isinstance(receipt, dict) or "id" not in receipt or ("action" in receipt and "status" not in receipt):
    if isinstance(receipt, dict) and receipt.get("action") == "main":
      print("[ask auto action=main] " + str(receipt.get("reason", "")))
    else:
      print(result_delivery.serialize(receipt))
    return 0

  public = result_delivery.job_head(receipt) if receipt.get("session_id") else receipt
  job_id = str(receipt["id"])
  res_agent = str(receipt.get("agent") or agent_name)
  res_model = str(receipt.get("model") or model)
  res_effort = str(receipt.get("effort") or effort)
  coordinates = {k: public[k] for k in ("logical_task_id","attempt_id","attempt_number","wake_mode","scheduler_phase","status", "agent", "model", "effort", "route_origin", "selection",
    "dispatch_state", "request_id", "next_action", "next_call", "completion") if k in public}
  coordinates.update(session_id=sid, job_id=job_id)
  initial = result_delivery.serialize(coordinates)
  print(initial, file=sys.stdout if args.background else sys.stderr, flush=True)
  delivery.record_reply(job_id, len(initial.encode()), False)
  if args.background:
    return 0

  job = reconcile(job_id)
  if job["status"] in ACTIVE - {"orphaned"}:
    completion.wait({"session_id": sid, "job_id": job_id, "background": False})
    job = reconcile(job_id)
  observation = job.get("effort_observation") or {}
  if observation.get("status") == "mismatch":
    print(f"Claude effort mismatch: requested {observation['requested']}, reported {observation['reported']}", file=sys.stderr)
  if job["status"] != "completed":
    err = str(job.get("error") or ("Job ended with status=" + str(job["status"])))
    raise RuntimeError(f"[{res_agent} {res_model}/{res_effort} {job_id}] {job['status']}: {err}")

  text = str(job.get("result") or "")
  brief = result_delivery.report_brief(text)
  if brief and (len(text) > 1850 or "## Details" in text):
    delivered = result_delivery.deliver_brief(job, brief)
    shown = delivered.get("summary_text", delivered.get("result", brief))
    print(shown)
    info = result_delivery.serialize({k: delivered[k] for k in (
      "id", "session_id", "result_file", "result_sha256", "result_delivery_complete", "next_result_call") if k in delivered})
    print(info, flush=True)
    delivery.record_reply(job_id, len((shown + "\n" + info).encode()), delivered["result_delivery_complete"], calls=0)
    return 0
  header = f"[{job.get('agent', res_agent)} {job.get('model', res_model)}/{job.get('effort', res_effort)} {job_id}]"
  sys.stdout.write(header + "\n" + text)
  if text and not text.endswith("\n"):
    sys.stdout.write("\n")
  sys.stdout.flush()
  complete = result_delivery.acknowledge(
    job,
    result_delivery.fingerprint(text),
    0,
    len(text),
    len(text),
    source="CLI ask stdout delivery",
  )
  delivery.record_reply(job_id, len((header + "\n" + text).encode()), complete, calls=0)
  return 0


def guide_path() -> str:
  """Locate only the current installed package's bundled guide; never scan home directories."""
  candidates = [Path(__file__).resolve().parent.parent / "skills/delegate/references/cli.md"]
  if candidates[0].is_file():
    return str(candidates[0])
  try:
    registry = Path.home() / ".claude/plugins/installed_plugins.json"
    fd = os.open(registry, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "r", encoding="utf-8") as stream:
      info = os.fstat(stream.fileno())
      if not stat.S_ISREG(info.st_mode) or info.st_size > 1048576:
        return "Built-in: delegate-agent call --help"
      raw = stream.read(1048577)
    if len(raw) <= 1048576:
      value = json.loads(raw)
      plugins = value.get("plugins", {}) if isinstance(value, dict) else {}
      if isinstance(plugins, dict):
        for index, (name, entries) in enumerate(plugins.items()):
          if index >= 64 or len(candidates) >= 8:
            break
          if name.split("@")[0] == "delegate" and isinstance(entries, list):
            for entry in entries[:16]:
              if (isinstance(entry, dict) and entry.get("version") == runtime_image.VERSION
                  and isinstance(entry.get("installPath"), str) and 0 < len(entry["installPath"]) <= 4096):
                candidates.append(Path(entry["installPath"]) / "skills/delegate/references/cli.md")
                if len(candidates) >= 8:
                  break
  except (OSError, ValueError, TypeError, KeyError):
    pass
  for path in candidates:
    try:
      if path.is_file():
        return str(path)
    except (OSError, ValueError):
      pass
  return "Built-in: delegate-agent call --help"


def parser() -> argparse.ArgumentParser:
  """Build the small user CLI without exposing internal worker/controller modes."""
  root = argparse.ArgumentParser(
    prog="delegate-agent",
    description="Quota-aware delegation CLI",
    epilog=HELP,
    formatter_class=argparse.RawDescriptionHelpFormatter,
  )
  root.add_argument("--version", action="version", version="delegate-agent " + runtime_image.VERSION)
  commands = root.add_subparsers(dest="command")
  host_choices = ["codex", "dsh", "antigravity", "agy"]

  adv = commands.add_parser(
    "advise",
    help="Zero-token dispatch recommendation across Claude, Codex, AGY, and DeepSeek",
  )
  adv.add_argument("task", nargs="?", default="", help="Short task summary (optional)")
  adv.add_argument("--host", choices=ALL_HOST_CHOICES, default="auto", help="Caller host (default: auto)")
  adv.add_argument("--workflow", default="auto", help="Workflow hint (auto, dual-plan, gate-review, ...)")
  adv.add_argument("--files", nargs="*", action="extend", default=[], help="Relevant file paths")
  adv.add_argument("--lines", type=int, default=None, help="Estimated changed line count")
  adv.add_argument("--json", action="store_true", help="Output machine-readable JSON recommendation")

  ask = commands.add_parser(
    "ask",
    help="One-line cross-host dispatch returning only compact header + clean worker output",
  )
  ask.add_argument("target", nargs="?", help="Optional for bounded low-risk text reviews. Target shorthand (codex, codex-review, agy, gemini, deepseek, claude, auto)")
  ask.add_argument("task", help="Task prompt for the delegated worker ('-' reads stdin)")
  ask.add_argument("--host", choices=ALL_HOST_CHOICES, default="auto", help="Caller host (default: auto)")
  ask.add_argument("--session-id", default=None, help="Optional explicit delegate session ID")
  ask.add_argument("--cwd", default=None, help="Working directory (default: current directory)")
  ask.add_argument("--model", default=None, help="Explicit model override")
  ask.add_argument("--effort", default=None, help="auto or exact provider effort. Claude 5.6: low, medium, high, xhigh, max (manual only)")
  ask.add_argument("--progress-file", help="Cwd-relative computation progress output for a write job")
  ask.add_argument("--operation", choices=["read", "write"], help="Read-only analysis or isolated edits")
  ask.add_argument("--task-profile", type=json.loads, metavar="JSON", help="Structured task_profile used by delegate_run")
  ask.add_argument("--escalate", action="store_true", help="Authorize policy-eligible model escalation")
  ask.add_argument("--workflow", default="auto", help="Advisory workflow tag")
  ask.add_argument("--blind", action="store_true", help="Enforce blind independent second-opinion contract")
  ask.add_argument("--acceptance", help="Evidence required from this worker")
  ask.add_argument("--capacity-wait-seconds", type=int, help="Wait in code for a free worker slot (0..86400)")
  ask.add_argument("--timeout-seconds", type=int, help="Total job time under configured limits")
  ask.add_argument("--auto-extend", type=json.loads, metavar="JSON", help="One-time Codex grant with seconds and max_observed_tokens")
  ask.add_argument("--durable",action="store_true",default=None,help="Require a durable scheduler receipt")
  ask.add_argument("--resume-job",help="Resume a retained job or logical task")
  ask.add_argument("--wake-mode",choices=["auto","native","checkpoint"])
  ask.add_argument("--request-id", help="Stable ID for one submission; repeat it to recover the same job")
  ask.add_argument("--work-item", help="Stable work item shared by revisions")
  ask.add_argument("--review-of", help="Review a revised subject under the original job's work item")
  ask.add_argument("--review-gate", action="store_true", help="Enforce 2-tier BLOCKING vs ADVISORY review gate")
  ask.add_argument("--permissions", default="auto", help="Subagent permission tier (auto, read-only, ...)")
  ask.add_argument("--files", nargs="*", action="extend", default=[], help="Required file paths")
  ask.add_argument("--lines", type=int, default=None, help="Estimated changed line count")
  ask.add_argument("--background", action="store_true", help="Detach immediately instead of waiting for output")

  for name in ("call", "wait", "loop-wait"):
    sub = commands.add_parser(
      name,
      help="JSON request on stdin or --input",
      epilog=HELP,
      formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub.add_argument("host", nargs="?", choices=host_choices)
    sub.add_argument("--input", metavar="FILE", help="JSON request file; - reads stdin")
  for name in ("result", "verify", "status"):
    sub = commands.add_parser(
      name,
      help={
        "result": "Read/export a report",
        "verify": "Record verdict without report echo",
        "status": "Inspect metadata without report text",
      }[name],
    )
    sub.add_argument("job_id", nargs="?" if name == "status" else None)
    sub.add_argument("--session-id", required=True)
    sub.add_argument("--host", choices=["claude", *host_choices])
    if name == "result":
      sub.add_argument(
        "--view",
        choices=["auto", "page", "summary", "file", "trace"],
        default="auto",
        help="auto suppresses repeats; file exports a full private report",
      )
      sub.add_argument("--offset", type=int, default=0)
      sub.add_argument("--limit", type=int, default=result_delivery.DEFAULT_LIMIT)
      sub.add_argument("--sha256", default="")
      group = sub.add_mutually_exclusive_group()
      group.add_argument("--output", metavar="FILE", help="Export the FULL UTF-8 report; print only an acknowledgement")
      group.add_argument("--all", action="store_true", help="Explicit full text on stdout; host limits may apply")
      sub.add_argument("--force", action="store_true", help="Explicitly replace an existing export file")
    if name == "verify":
      sub.add_argument("--verdict", metavar="{" + ",".join(at.REPORT_VERDICTS) + "}", required=True,
        help="Acceptance of the worker deliverable")
      sub.add_argument("--subject-evidence", default="", help="Evidence specific to the reviewed subject")
      sub.add_argument("--subject-verdict", metavar="{" + ",".join(at.SUBJECT_VERDICTS) + "}", help="Outcome for the reviewed subject")
      group = sub.add_mutually_exclusive_group(required=True)
      group.add_argument("--evidence")
      group.add_argument("--evidence-file")
  import quota_preference
  sub = commands.add_parser("preference", help="Inspect or set global subscription routing preferences")
  sub.add_argument("mode", nargs="?", default="status", choices=["status", "clear", "prefer", "preserve", *quota_preference.BASES])
  sub.add_argument("pool", nargs="?", choices=quota_preference.POOLS)
  sub.add_argument("--hours", type=float, help="Temporary override duration in hours (default 48)")
  sub.add_argument("--floor", type=float, help="Stop favoring a pool at this remaining percent (default 20)")
  sub.add_argument("--expected-reset", help="Prefer until a user-supplied ISO timestamp with timezone")
  sub.add_argument("--until-reset", action="store_true", help="Expire at the observed long-window reset")
  sub = commands.add_parser("doctor", help="Inspect this CLI's version and capabilities; no provider probes")
  sub.add_argument("--session-id")
  sub.add_argument("--host", choices=["claude", *host_choices])
  sub = commands.add_parser("schema", help="Show the exact current tool input schema")
  sub.add_argument("tool", nargs="?")
  commands.add_parser("scheduler", help="Durable queue, executor status and retention; use scheduler --help")
  sub = commands.add_parser("history-repair", help="Preview or archive exact Delegate worker conversations")
  sub.add_argument("--apply", action="store_true", help="Apply verified native archival")
  sub.add_argument("--job", action="append", help="Exact job ID; repeat for multiple jobs")
  sub.add_argument("--tasks", type=int, default=30, help="Number of recent retained tasks to inspect, 1..1000")
  sub = commands.add_parser("gc", help="Inspect or reclaim expired state; dry-run by default")
  sub.add_argument("--apply", action="store_true", help="Delete expired state, orphaned WAL files, and unused runtimes")
  sub.add_argument("--retention-days", type=int, default=14, help="Age in days before terminal artifacts expire")
  return root


def main(
  argv: list[str],
  dispatch: Callable[[str, dict[str, Any]], Any],
  tool_list: Callable[[], list[dict[str, Any]]],
) -> int:
  """Run user commands with clear errors; never turn help/empty input into an MCP stream."""
  if argv[:1]==["scheduler"]:
    if os.environ.get("DELEGATE_WORKER"):
      raise ValueError("Workers cannot administer the scheduler")
    import scheduler_cli
    try:
      return scheduler_cli.main(argv[1:])
    except Exception as exc:
      print(json.dumps({"error":str(exc)}),file=sys.stderr)
      return 2
  root = parser()
  if not argv or argv == ["help"]:
    root.print_help()
    return 0
  args = root.parse_args(argv)
  try:
    if args.command == "advise":
      if os.environ.get("DELEGATE_WORKER"):
        raise ValueError("Delegated workers cannot recursively call delegate")
      caller = resolve_caller_host(args.host)
      os.environ["DELEGATE_CALLER_HOST"] = caller
      task_text = read_text("-", 100000, "Task") if args.task == "-" else str(args.task or "")
      files = _normalize_file_args(args.files)
      rec = _recommend(
        task_text,
        caller_host=caller,
        workflow=args.workflow,
        files=files,
        estimated_lines=args.lines,
      )
      if args.json:
        print(result_delivery.serialize(rec))
      else:
        print(_format_advise_text(rec, caller, task_text, files, args.lines))
      return 0
    if args.command == "ask":
      if os.environ.get("DELEGATE_WORKER"):
        raise ValueError("Delegated workers cannot recursively call delegate")
      return _run_ask(args)
    set_host(getattr(args, "host", None))
    if args.command in {"call", "wait", "loop-wait"}:
      value = payload(args.input)
      if args.command == "call":
        if (not isinstance(value.get("name"), str)
            or not isinstance(value.get("arguments", {}), dict)
            or set(value) - {"name", "arguments"}):
          raise ValueError('call expects {"name":"TOOL","arguments":{...}}; see call --help')
        result = dispatch(value["name"], value.get("arguments", {}))
      else:
        hosts.check(value)
        result = completion.wait(value) if args.command == "wait" else persistent_tasks.wait(value)
    elif args.command == "schema":
      rows = tool_list()
      result = next((t for t in rows if t["name"] == args.tool), None) if args.tool else rows
      if result is None:
        raise ValueError("Unknown tool; run schema to list current names")
    elif args.command == "preference":
      import quota_preference
      result = quota_preference.configure(args.mode, args.pool, args.hours, args.floor, until_reset=args.until_reset,
                                           expected_reset=args.expected_reset)
    elif args.command == "doctor":
      if args.session_id:
        hosts.check({"session_id": args.session_id})
      result = {
        "cli_version": runtime_image.VERSION,
        "validation_last_7_days": dispatch_metrics.recent_validation(),
        "scripts": str(Path(__file__).resolve().parent),
        "connected_mcp_version": "unknown: check the CONNECTED MCP delegate_control status server_runtime.version",
        "capabilities": [
          "source_inputs", "required_files", "task_profile", "paged_results", "compact_verify",
          "full_report_export", "persistent_tasks", "source_inputs_base", "advise_cli", "ask_cli",
          *runtime_gate.CAPABILITIES,
        ],
        "input_format": {
          "name": "delegate_job",
          "arguments": {"session_id": args.session_id or "SID", "action": "result", "job_id": "JOB"},
        },
        "help": "delegate-agent advise --help; delegate-agent ask --help; delegate-agent call --help",
        "documentation": guide_path(),
      }
    elif args.command in {"status", "verify", "result"}:
      arguments: dict[str, Any] = {"session_id": args.session_id, "job_id": args.job_id, "action": args.command}
      if args.command == "status" and not args.job_id:
        result = dispatch("delegate_control", {"session_id": args.session_id, "action": "status"})
      elif args.command == "verify":
        evidence = read_text(args.evidence_file, 65536, "Evidence") if args.evidence_file is not None else args.evidence
        if args.subject_evidence:
          arguments["subject_evidence"] = args.subject_evidence
        if args.subject_verdict is not None:
          arguments["subject_verdict"] = args.subject_verdict
        result = dispatch("delegate_job", {**arguments, "verdict": args.verdict, "evidence": evidence})
      elif args.command == "result" and (args.output is not None or args.all):
        if args.output is not None and not args.output.strip():
          raise ValueError("--output requires a nonempty report destination; no report was collected")
        hosts.check({"session_id": args.session_id})
        if args.view not in {"auto", "file"} or args.offset or args.sha256 or args.force and not args.output:
          raise ValueError("Full export uses the entire current result; no paging args, and --force requires --output")
        if args.all:
          import handoff
          raw = st.job(args.job_id)
          if raw["session_id"] != args.session_id and not handoff.is_adopted(args.session_id, raw):
            raise ValueError("Job belongs to another session")
          job = reconcile(args.job_id)
          if job["session_id"] != args.session_id and not handoff.is_adopted(args.session_id, job):
            raise ValueError("Job belongs to another session")
          if job["status"] in ACTIVE - {"orphaned"}:
            raise ValueError("Job is still active; use wait before requesting its full terminal report")
          if job.get("retention_state")=="tombstone":raise ValueError("Full report expired")
          text = job.get("result") or ""
          sys.stdout.write(text)
          sys.stdout.flush()
          if not result_delivery.acknowledge(
            job, result_delivery.fingerprint(text), 0, len(text), len(text),
            source="CLI explicit full stdout delivery", caller_session_id=args.session_id
          ):
            raise ValueError("A full snapshot was printed, but the current result changed; fetch its new version")
          delivery.record_reply(args.job_id, len(text.encode()), True, caller_session_id=args.session_id)
          return 0
        result = result_delivery.export(args.session_id, args.job_id, args.output, args.force)
      else:
        if args.command == "result":
          if args.force:
            raise ValueError("--force requires --output")
          arguments.update(
            result_view=args.view, result_offset=args.offset, result_limit=args.limit, result_sha256=args.sha256
          )
        result = dispatch("delegate_job", arguments)
    elif args.command == "history-repair":
      if os.environ.get("DELEGATE_WORKER"):
        raise ValueError("Workers cannot administer conversation history")
      import history_repair
      result = history_repair.repair(args.job, apply=args.apply, tasks=args.tasks)
    elif args.command == "gc":
      result = gc_store.collect_garbage(apply=args.apply, retention_days=args.retention_days)
    else:
      root.print_help()
      return 0
    rendered = result_delivery.serialize(result)
    print(rendered)
    if args.command == "call":
      delivery.record_tool_reply(value["name"], result, rendered)
    elif args.command in {"status", "result", "verify"}:
      delivery.record_tool_reply("delegate_job", result, rendered)
    return 0
  except at.JobActionError as exc:
    print(result_delivery.serialize({**exc.details, "cli_version": runtime_image.VERSION}), file=sys.stderr)
    return 2
  except Exception as exc:
    print(
      json.dumps(
        {
          "error": str(exc),
          "type": type(exc).__name__,
          "cli_version": runtime_image.VERSION,
          "hint": "delegate-agent --help or delegate-agent call --help; keep the original session_id",
        },
        ensure_ascii=False,
      ),
      file=sys.stderr,
    )
    return 2
