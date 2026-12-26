"""Session controls, provider catalog, and accountable background task dispatch."""
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import Request, urlopen
import contextlib
import copy
import hashlib
import inspect
import json
import os
import re
import subprocess
import sys
import time
import uuid

import storage as st
import advisory
from codex_rpc import CodexRPC, models
from lifecycle import ACTIVE, watch_child, execution_host, alive, identity, reconcile, cancel_orphan, group_running, has_active_group
import budget
import quota_preference
import gc_store
import handoff
import thread_cleanup
import credentials
import accounting
import optimizer
import registration
import dispatch_metrics
import scheduler
import retention
import commits
import runtime
import runtime_image
import attempts as at
import math
import capabilities
import source_inputs as drafts
import dispatch_policy
import runtime_gate
import result_delivery
import completion
import delivery
import routing_policy as policy
import input_contract
import persistent_tasks
import workspaces
import hosts



_DEFAULT_WORKFLOWS: tuple[str, ...] = (
  "auto", "dual-plan", "frontend", "copy-ux",
  "backend-module", "gate-review", "bulk-cheap", "browser-research",
)
_BLIND_LEAK_RE = re.compile(
  r"\b(?:my\s+draft(?:\s+plan)?|parent\s+draft|my\s+proposed\s+plan|claude'?s\s+draft)\b"
  r"|我的草稿|我的方案草稿|我先写的方案",
  re.I,
)


def _agy_efforts() -> list[str]:
  """Return supported Antigravity CLI reasoning efforts."""
  try:
    import agy_worker
    return list(agy_worker.DEFAULT_EFFORTS)
  except ImportError:
    return ["low", "medium", "high", "xhigh", "max"]


def _workflows() -> tuple[str, ...]:
  """Return canonical zero-token advisory workflow identifiers."""
  try:
    import advisory
    return tuple(advisory.WORKFLOWS)
  except ImportError:
    return _DEFAULT_WORKFLOWS


def _validate_advisory_args(
  workflow: str,
  blind_context: bool,
  review_gate: bool,
  estimated_lines: int | None,
) -> str:
  """Validate optional workflow, blind-context, review-gate, and line-count hints."""
  workflows = _workflows()
  if not isinstance(workflow, str):
    raise ValueError("workflow must be one of: " + ", ".join(workflows))
  try:
    import advisory
    norm = advisory.normalize_workflow(workflow)
  except ImportError:
    norm = workflow.strip().lower().replace("_", "-") or "auto"
    if norm not in workflows:
      raise ValueError("workflow must be one of: " + ", ".join(workflows))
  if type(blind_context) is not bool or type(review_gate) is not bool:
    raise ValueError("blind_context and review_gate must be booleans")
  if estimated_lines is not None and (type(estimated_lines) is not int or not 0 <= estimated_lines <= 1000000):
    raise ValueError("estimated_lines must be an integer in 0..1000000 or null")
  return norm


def _review_rounds(session_id: str, work_item: str) -> int:
  """Count needs-work rounds for the still-open subject gate on this work item."""
  state = st.session(session_id)
  task = persistent_tasks.task_for(session_id) or (
    accounting.load(state["active_task"]) if state.get("active_task") else None
  )
  if not task:
    return 0
  jobs = []
  for jid in task.get("jobs", []):
    try:
      rec = st.job(jid)
    except ValueError:
      continue
    if optimizer.matches_work_item(rec, work_item):
      jobs.append(rec)
  return len(optimizer.open_gate_rounds(jobs))


def _recommend_advisory(
  task: str,
  *,
  caller_host: str,
  workflow: str,
  task_profile: dict[str, Any] | None,
  required_files: list[str] | None,
  output_files: list[str] | None,
  estimated_lines: int | None,
  configured_agents: dict[str, Any] | None,
  review_round: int = 0,
) -> dict[str, Any]:
  """Compute deterministic zero-token advisory recommendation via ``advisory.recommend``."""
  try:
    import advisory
    return advisory.recommend(
      task,
      caller_host=caller_host,
      workflow=workflow,
      task_profile=task_profile,
      required_files=required_files,
      output_files=output_files,
      estimated_lines=estimated_lines,
      configured_agents=configured_agents,
      review_round=review_round,
    )
  except ImportError:
    if estimated_lines is not None and estimated_lines <= 40:
      return {
        "action": "keep_inline", "workflow": workflow, "agent": None,
        "model": None, "effort": None, "blind_context": False,
        "review_gate": False, "max_review_rounds": 2, "sensitive_scope": False,
        "reason": "Small change (<=40 lines); keep inline to avoid handoff overhead.",
      }
    return {
      "action": "delegate", "workflow": workflow, "agent": "auto",
      "model": "auto", "effort": "auto", "blind_context": workflow == "dual-plan",
      "review_gate": workflow == "gate-review", "max_review_rounds": 2,
      "sensitive_scope": False, "reason": "Standard bounded delegation.",
    }


def _contract_snippet(workflow: str, *, blind_context: bool, review_gate: bool) -> str:
  """Return compact contract snippet only when ``blind_context`` or ``review_gate`` is active."""
  if not blind_context and not review_gate:
    return ""
  try:
    import advisory
    return advisory.contract_snippet(
      workflow=workflow, blind_context=blind_context, review_gate=review_gate,
    )
  except ImportError:
    parts: list[str] = []
    if blind_context:
      parts.append(
        "BLIND SECOND OPINION: Derive an independent plan strictly from raw user intent "
        "and verified code facts; mark unverified assumptions [speculative]."
      )
    if review_gate:
      parts.append(
        "REVIEW GATE (2-TIER): Classify findings as BLOCKING (concrete money/math error, "
        "data loss, auth bypass, wrong external mutation, or crash with trigger path) "
        "or ADVISORY (non-blocking notes)."
      )
    return "\n".join(parts)


def _default_model(provider: dict[str, Any]) -> str | None:
  """Return explicit or implicit DeepSeek flash default model when configured."""
  if provider.get("default_model"):
    return provider["default_model"]
  models_list = provider.get("models") or []
  if "deepseek-flash" in models_list:
    return "deepseek-flash"
  return None


def catalog(provider_name: str = "codex", refresh: bool = False, agent_name: str = "") -> dict[str, Any]:
  """Discover role names alongside each provider's model and effort catalog."""
  cfg = st.config()
  if agent_name:
    if agent_name not in cfg["agents"]:
      raise ValueError("Unknown agent_name; catalog agents lists exact configured role names")
    provider_name = cfg["agents"][agent_name]["provider"]
  value = _catalog(provider_name, refresh)
  agents = [{"name": name, **role} for name, role in cfg["agents"].items()]
  if cfg["providers"][provider_name]["kind"] == "claude":
    role = cfg["agents"].get(agent_name, {})
    allowed = role.get("efforts", value["efforts"])
    value["model_details"] = [
      {"id": model, "effort": {"supported_levels": [level for level in value["efforts"] if level in allowed
         and (model in policy.CLAUDE_CURRENT or model in policy.CLAUDE_CURRENT.values()
              or level in {"low", "medium", "high"})]}}
      for model in value["models"] if model in role.get("models", value["models"])
    ]
    value["automatic_effort_ceiling"] = policy.MAX_AUTO_EFFORT
    if agent_name:
      value["models"] = [row["id"] for row in value["model_details"]]
      value["efforts"] = [e for e in value["efforts"] if e in allowed]
  return {**value, "agents": agents, "selected_provider_agents": [r for r in agents if r["provider"] == provider_name],
          "catalog_scope": "models/efforts belong to the selected provider; agents lists all configured roles",
          "configured_providers": [{"name": name, "enabled": p["enabled"],
            **({"default_model": _default_model(p)} if _default_model(p) else {}),
            "models": p.get("models", []), "efforts": p.get("efforts", [])} for name, p in cfg["providers"].items()],
          "timeout_seconds": runtime.bounds(cfg["max_timeout_seconds"])}


def _catalog(provider_name: str, refresh: bool) -> dict[str, Any]:
  """Return supported models/efforts, caching successful Codex discovery for five minutes."""
  provider = st.config()["providers"].get(provider_name)
  if not provider:
    raise ValueError("Unknown provider")
  default_model = _default_model(provider)
  if provider["kind"] == "antigravity":
    import agy_worker
    raw = agy_worker.catalog(provider, refresh=refresh)
    discovered = [m for m in raw.get("models", []) if isinstance(m, str) and m]
    allow_models = provider.get("models") or []
    models_list = [m for m in discovered if not allow_models or m in allow_models]
    raw_efforts = [e for e in raw.get("efforts", _agy_efforts()) if isinstance(e, str) and e]
    allow_efforts = provider.get("efforts") or []
    if allow_efforts:
      eff_filtered = [e for e in allow_efforts if not raw_efforts or e in raw_efforts]
      efforts_list = eff_filtered if eff_filtered else list(allow_efforts)
    else:
      efforts_list = raw_efforts or _agy_efforts()
    details: list[dict[str, Any]] = []
    for item in raw.get("model_details") or []:
      if not isinstance(item, dict):
        continue
      mid = item.get("id") or item.get("model")
      if isinstance(mid, str) and mid in models_list:
        details.append({**item, "id": mid})
    eff_default = default_model or raw.get("default_model")
    if eff_default not in models_list:
      eff_default = next(iter(models_list), None)
    return {
      "provider": provider_name,
      "provider_kind": "antigravity",
      "agy_account_id": raw.get("agy_account_id"), "account_alias": raw.get("account_alias","cli"),
      "source": raw.get("source", "agy models"),
      "observed_at": raw.get("observed_at", time.time()),
      "enabled": provider["enabled"],
      "models": models_list,
      "efforts": efforts_list,
      "model_details": details,
      "launch_available": raw.get("launch_available"),
      **({"default_model": eff_default} if eff_default else {}),
    }
  if provider["kind"] == "anthropic" and provider.get("models_url"):
    credentials.environment(provider)
    cache_name = "catalog-" + st.key(provider_name) + ".json"
    cached = st.read(cache_name)
    if not refresh and cached and time.time() - cached["observed_at"] < 300:
      return cached
    try:
      response = credentials.get_json(provider, provider["models_url"])
      rows = [r for r in response.get("data", []) if r.get("id") in provider.get("models", [])]
      if not rows:
        raise ValueError("Provider catalog does not advertise any configured model")
      value = {"provider": provider_name, "source": "provider models endpoint", "observed_at": time.time(),
               "enabled": provider["enabled"], "credential_present": True, "models": [r["id"] for r in rows],
               "efforts": provider.get("efforts", []), "model_details": rows,
               **({"default_model": default_model} if default_model else {})}
    except ValueError as exc:
      value = {"provider": provider_name, "source": "configured allowlist; discovery unavailable",
               "observed_at": time.time(), "enabled": provider["enabled"], "credential_present": True,
               "models": provider.get("models", []), "efforts": provider.get("efforts", []),
               **({"default_model": default_model} if default_model else {}),
               "discovery_error": str(exc), "note": "Metadata errors do not establish inference failure"}
    st.write(cache_name, value)
    return value
  if provider["kind"] != "codex":
    return {"provider": provider_name, "source": "configured allowlist; inference availability checked separately",
            "enabled": provider["enabled"], "models": provider.get("models", []),
            "efforts": provider.get("efforts", []),
            **({"default_model": default_model} if default_model else {}),
            "credential_present": credentials.present(provider)
            if provider["kind"] == "anthropic" else None}
  cache_name = "catalog-" + st.key(provider_name) + ".json"
  cached = st.read(cache_name)
  if not refresh and cached and time.time() - cached["observed_at"] < 300:
    return cached
  value = {"provider": provider_name, "observed_at": time.time(), "source": "codex model/list",
           "models": models(provider["command"])}
  st.write(cache_name, value)
  return value


def model_cooldown(provider_name: str, model: str) -> dict[str, Any] | None:
  """Keep transient model capacity separate from account quota refreshes."""
  value = st.read("cooldown-" + st.key(provider_name) + "-" + hashlib.sha256(model.encode()).hexdigest() + ".json")
  return value if value and value.get("expires_at", 0) > time.time() else None


def quota(provider_name: str = "codex", refresh: bool = False, session_id: str = "") -> dict[str, Any]:
  """Read quota without inference; unknown values never become zero usage."""
  provider = st.config()["providers"].get(provider_name)
  if not provider:
    raise ValueError("Unknown provider")
  if provider["kind"] == "claude":
    if refresh or budget.read_claude(session_id).get("status") in {"unknown", "stale"}:
      budget.refresh_cli(force=refresh)
    return budget.read_claude(session_id)
  profile = {}
  if provider["kind"] == "antigravity":
    import agy_account
    profile = agy_account.resolve(provider)
  cache_name = "quota-" + st.key(provider_name) + ".json"
  cached = st.read(cache_name)
  if not refresh and cached and cached.get("agy_account_id") == profile.get("id") and time.time() - cached["observed_at"] < 60:
    return cached
  try:
    if provider["kind"] == "codex":
      with CodexRPC(provider["command"]) as rpc:
        account = rpc.call("account/read", {"refreshToken": False}).get("account")
        if not account or account.get("type") != "chatgpt":
          raise ValueError("Codex must be logged in with ChatGPT; API fallback is disabled")
        raw = rpc.call("account/rateLimits/read")
        raw.pop("accountId", None)
    elif provider["kind"] == "antigravity":
      import agy_worker
      raw = agy_worker.subscription_usage(provider, profile)
    elif provider["kind"] == "anthropic" and provider.get("balance_url"):
      raw = credentials.get_json(provider, provider["balance_url"])
    else:
      raise ValueError("This provider has no configured balance endpoint")
    value = {"status": "known", "observed_at": time.time(), "provider": provider_name, "data": raw}
  except Exception as exc:
    value = {"status": "unknown", "observed_at": time.time(), "provider": provider_name,
             "reason": str(exc)}
  if profile:
    value.update(agy_account_id=profile["id"], account_alias=profile["alias"])
  st.write(cache_name, value)
  return value


def server_identity() -> dict[str, Any] | None:
  """Return the outer front-door MCP server identity when running via a hot-reloaded backend.

  Returns:
    Process identity dictionary of the live outer MCP server or current process.
  """
  raw = os.environ.get("DELEGATE_MCP_OUTER_IDENTITY")
  if raw:
    try:
      parsed = json.loads(raw)
      if (isinstance(parsed, dict) and type(parsed.get("pid")) is int and parsed["pid"] > 0
          and isinstance(parsed.get("start"), str) and isinstance(parsed.get("boot"), str)
          and alive(parsed)):
        return parsed
    except (ValueError, TypeError, OSError):
      pass
  return identity(os.getpid())


def control(session_id: str, action: str = "status", agents: list[str] | None = None,
            strategy: str | None = None, detail: bool = False) -> dict[str, Any]:
  """Change only one session; off never cancels existing tasks."""
  if action not in {"status", "on", "off", "manual", "gc"}:
    raise ValueError("action must be status/on/off/manual/gc")
  if action == "gc":
    st.key(session_id)
    return gc_store.collect_garbage(apply=False)
  if strategy is not None and strategy not in {"balanced", "preserve-claude", "preserve-parent", "quality-first"}:
    raise ValueError("Unknown strategy")
  cfg = st.config()
  if agents is not None and any(name not in cfg["agents"] for name in agents):
    raise ValueError("Unknown agent in allowed pool")
  with st.locked():
    state = st.session(session_id)
    if action != "status":
      state["mode"] = "auto" if action == "on" else action
      state["mode_revision"] = state.get("mode_revision", 0) + 1
      if agents is not None:
        state["agents"] = agents
      if strategy is not None:
        state["strategy"] = strategy
      st.save_session(session_id, state)
    public = {k: v for k, v in state.items() if k not in {"dispatch_requests","lifecycle_heads","lifecycle_attempts"}}
    if detail:
      public["configured_agents"] = cfg["agents"]
    else:
      for key in ("jobs", "pending_jobs", "pending_jobs_seen"):
        public[key + "_count"] = len(public.pop(key, []) or [])
      public.pop("runtime_handshakes", None)
      public["enabled_agents"] = [n for n, a in cfg["agents"].items() if a["enabled"]]
    return {"session_id": session_id, **public,
          "server_runtime": {"scripts": str(Path(__file__).resolve().parent),
            "version": runtime_image.VERSION,
            "capabilities": [
              *runtime_gate.CAPABILITIES,
              "idempotent-dispatch",
              "subagent-permissions",
              "quota-efficiency-v26-6",
              "parent-sandbox-controls-v26-7",
              "mcp-hot-reload",
              "deepseek-flash-default-v26-9",
              "astra-complex-only-v26-9",
              "antigravity-host-v27-0",
              "claude-subagents-v27-0",
              "agy-worker-v28-0",
              "review-subject-verdict", "cross-backend-ask-auto", "native-wait-checkpoints", "git-admission",
              "parent-deadline-notice", "phased-codex-report", "review-lineage", "effective-workflow",
              "advisory-dispatch-v28-0",
            ],
            "identity": server_identity(),
            "hot_reloaded": os.environ.get("DELEGATE_MCP_BACKEND") == "1",
            "frozen": (Path(__file__).resolve().parent / "runtime-image.json").is_file(),
            "legacy_session_fallback": "delegate-agent call with JSON name/arguments and the same session_id"},
          "worktree_timeout_seconds": cfg.get("worktree_timeout_seconds", 600),
          "timeout_seconds": runtime.bounds(cfg["max_timeout_seconds"]),
          "execution_profiles": {"default": "sandboxed", "available": sorted(capabilities.PROFILES),
            "authorization": "Per-role execution_profiles; host requires explicit selection and a worktree role. No automatic escalation."},
          "subagent_permissions": {
            "default": "auto",
            "available": capabilities.PERMISSION_CHOICES,
            "extra_controls": ["writable_roots", "network_access"],
            "override": "Parent permissions/writable_roots/network_access set subagent sandbox and tool scope",
          },
          "model_policy": {"preferences": policy.PREFERENCES, "max_auto_effort": policy.MAX_AUTO_EFFORT,
            "selection": {**policy.SELECTION_POLICY, "objective": cfg["routing"]["objective"]}, "enforcement": cfg.get("model_policy", {}),
            "assessment": "Parent reasons once using task_profile; no classifier model call. Explicit model/effort remain authoritative."},
          "persistent_tasks": state.get("loops", []),
          "routing": ({"mode":"host-aware planning", "parent_provider":state.get("parent_provider") or "unknown"}
            if state.get("host_kind") in hosts.NATIVE_HOSTS else budget.recommendation(session_id)),
          "quota_preference": quota_preference.current(),
          "optimization_objective": cfg["routing"]["objective"],
          "configuration": str(st.root() / "config.json"), "default_for_new_sessions": cfg.get("default_mode", "off")}


def validate_config(cfg: dict[str, Any], *, check_bridge_credentials: bool = True) -> None:
  """Validate config before committing any change; never store credential values."""
  mode = cfg.get("default_mode", "off")
  if not isinstance(mode, str) or mode not in {"off", "manual", "auto"}:
    raise ValueError("default_mode must be off/manual/auto")
  seconds = cfg.get("worktree_timeout_seconds", 600)
  if type(seconds) is not int or not 10 <= seconds <= 86400:
    raise ValueError("worktree_timeout_seconds must be 10..86400 seconds")
  for field, upper in [("max_concurrency", 16), ("max_session_jobs", 1000), ("max_timeout_seconds", 14400)]:
    if type(cfg.get(field)) is not int or not 1 <= cfg[field] <= upper:
      raise ValueError("Invalid " + field)
  if not 0 <= cfg.get("quota_reserve_percent", -1) < 100:
    raise ValueError("Invalid quota reserve")
  routing = {**budget.DEFAULTS, **cfg.get("routing", {})}
  if set(routing) - set(budget.DEFAULTS) or type(routing["prefer_external_when_unknown"]) is not bool:
    raise ValueError("Invalid routing policy")
  if type(routing["fast_trial_percent"]) is not int or not 0 <= routing["fast_trial_percent"] <= 25:
    raise ValueError("routing.fast_trial_percent must be an integer from 0 to 25")
  if routing["objective"] not in ("parent-work", "total-work"):
    raise ValueError("routing.objective must be parent-work or total-work")
  low, critical = routing["claude_low_remaining_percent"], routing["claude_critical_remaining_percent"]
  if not budget.valid_percent(low) or not budget.valid_percent(critical) or not critical <= low:
    raise ValueError("Invalid Claude routing thresholds")
  dispatch_policy.validate(cfg.get("model_policy", {}))
  model_tiers = cfg.get("model_tiers", {})
  if (not isinstance(model_tiers, dict)
      or any(not isinstance(k, str) or not k.strip() or type(v) is not int or v not in {0, 1, 2}
             for k, v in model_tiers.items())):
    raise ValueError("model_tiers must map model names to integer tiers 0..2")
  default_providers: list[str] = []
  for name, provider in cfg["providers"].items():
    st.key(name)
    allowed = {"kind", "enabled", "command", "models", "efforts", "base_url", "api_key_env", "balance_url",
               "models_url", "bridge_account", "bridge_state_dir", "is_default", "deny_models", "default_model", "agy_account"}
    if "agy_account" in provider:
      import agy_account
      if provider.get("kind") != "antigravity":
        raise ValueError("agy_account requires Antigravity")
      agy_account.validate(provider["agy_account"])
    if set(provider) - allowed:
      raise ValueError("Unknown provider fields; secrets must use api_key_env")
    dispatch_policy.validate({"deny_models": provider.get("deny_models", [])})
    if "is_default" in provider and type(provider["is_default"]) is not bool:
      raise ValueError("Provider is_default must be a boolean")
    if provider.get("enabled") and provider.get("is_default"):
      default_providers.append(name)
    if provider.get("kind") not in {"codex", "claude", "anthropic", "antigravity"}:
      raise ValueError("Supported provider kinds: codex, claude, anthropic, antigravity")
    if type(provider.get("enabled")) is not bool or not isinstance(provider.get("command"), str):
      raise ValueError("Provider needs enabled and command")
    for field in ("models", "efforts"):
      if field in provider and (not isinstance(provider[field], list)
                                or any(not isinstance(item, str) for item in provider[field])):
        raise ValueError(field + " must be a string list")
    if "default_model" in provider:
      default_model = provider["default_model"]
      if not isinstance(default_model, str) or not default_model.strip():
        raise ValueError("Provider default_model must be a non-empty string")
      if provider.get("models") and default_model not in provider["models"]:
        raise ValueError("Provider default_model must be listed in provider models")
    if provider["kind"] == "anthropic":
      if provider.get("bridge_account"):
        if provider.get("api_key_env") or not provider.get("bridge_state_dir"):
          raise ValueError("Bridge authentication must have a state directory and cannot mix auth sources")
        if check_bridge_credentials:
          credentials.bridge(provider)
      else:
        env_name = provider.get("api_key_env", "")
        st.key(env_name)
        if not env_name.isidentifier():
          raise ValueError("Invalid credential environment variable name")
      for field in ("base_url", "balance_url", "models_url"):
        if field in provider:
          url = urlparse(provider[field])
          schemes = {"https", "http"} if provider.get("bridge_account") else {"https"}
          if url.scheme not in schemes or not url.hostname or url.username or url.password or url.query or url.fragment:
            raise ValueError(field + " must be an HTTPS URL without embedded credentials")
          base = urlparse(provider["base_url"])
          if field != "base_url" and (url.scheme, url.netloc) != (base.scheme, base.netloc):
            raise ValueError("Metadata endpoint must use the provider's pinned origin")
      if not provider.get("base_url"):
        raise ValueError("base_url is required")
    if provider["kind"] == "antigravity" and provider["enabled"]:
      if not provider.get("efforts"):
        raise ValueError("Enabled Antigravity provider needs effort allowlist")
      if set(provider["efforts"]) - set(_agy_efforts()):
        raise ValueError("Unsupported Antigravity CLI effort")
    elif provider["kind"] != "codex" and provider["enabled"]:
      if not provider.get("models") or not provider.get("efforts"):
        raise ValueError("Enabled provider needs model and effort allowlists")
      if set(provider["efforts"]) - {"low", "medium", "high", "xhigh", "max"}:
        raise ValueError("Unsupported Claude CLI effort")
  if len(default_providers) > 1:
    raise ValueError("At most one enabled provider can set is_default")
  workflow_names = set(_workflows()) - {"auto"}
  for name, agent in cfg["agents"].items():
    st.key(name)
    dispatch_policy.validate({"deny_models": agent.get("deny_models", [])})
    if set(agent) - {"provider", "enabled", "automatic", "workspace", "instructions", "models", "efforts",
                     "execution_profiles", "gpu_devices", "deny_models", "permissions", "default_model", "automatic_workflows"}:
      raise ValueError("Unknown agent field")
    workflows = agent.get("automatic_workflows")
    if workflows is not None and (not isinstance(workflows, list) or not workflows or any(
        not isinstance(w, str) or w not in workflow_names for w in workflows)):
      raise ValueError("automatic_workflows must list explicit Delegate workflow names")
    if agent.get("provider") not in cfg["providers"]:
      raise ValueError("Unknown agent provider")
    if agent.get("workspace") not in {"read-only", "worktree"}:
      raise ValueError("Workspace must be read-only or worktree")
    if "permissions" in agent:
      if agent["permissions"] not in capabilities.PERMISSIONS:
        raise ValueError(
          "Agent permissions must be read-only/workspace-write/workspace-shell/"
          "network-shell/full-access"
        )
      if (agent["permissions"] == "read-only") != (agent["workspace"] == "read-only"):
        raise ValueError("Agent permissions must match workspace read-only vs worktree")
    if any(type(agent.get(field)) is not bool for field in ("enabled", "automatic")):
      raise ValueError("Agent enabled/automatic must be boolean")
    if not isinstance(agent.get("instructions"), str):
      raise ValueError("Agent instructions must be a string")
    profiles = agent.get("execution_profiles", ["sandboxed"])
    if not isinstance(profiles, list) or not profiles or any(not isinstance(p, str) or p not in capabilities.PROFILES for p in profiles):
      raise ValueError("execution_profiles must list sandboxed/network/host")
    if "host" in profiles and agent["workspace"] != "worktree":
      raise ValueError("host execution profile cannot be granted to a read-only role")
    if cfg["providers"][agent["provider"]]["kind"] != "codex" and profiles != ["sandboxed"]:
      raise ValueError("File-tool providers do not support expanded execution profiles")
    if "gpu_devices" in agent:
      capabilities.normalize({"gpu": bool(agent["gpu_devices"]), "gpu_devices": agent["gpu_devices"]})
    for field in ("models", "efforts"):
      if field in agent and (not isinstance(agent[field], list)
                             or any(not isinstance(item, str) for item in agent[field])):
        raise ValueError("Agent " + field + " must be a string list")
    if "default_model" in agent:
      default_model = agent["default_model"]
      if not isinstance(default_model, str) or not default_model.strip():
        raise ValueError("Agent default_model must be a non-empty string")
      allowed_models = agent.get("models") or cfg["providers"][agent["provider"]].get("models")
      if allowed_models and default_model not in allowed_models:
        raise ValueError("Agent default_model must be in allowed agent/provider models")


def configure(section: str = "show", name: str = "", value: dict[str, Any] | None = None) -> dict[str, Any]:
  """Upsert a role/provider or limits only when the user requests configuration."""
  with st.locked():
    cfg = st.config()
    if section == "show":
      return cfg
    if section in {"agents", "providers"}:
      st.key(name)
      if not isinstance(value, dict):
        raise ValueError("value must be an object")
      cfg[section][name] = {**cfg[section].get(name, {}), **value}
    elif section == "limits" and isinstance(value, dict):
      if set(value) - {"max_concurrency", "max_session_jobs", "max_timeout_seconds", "quota_reserve_percent", "worktree_timeout_seconds"}:
        raise ValueError("Unknown limit")
      cfg.update(value)
    elif section == "defaults" and isinstance(value, dict):
      if set(value) != {"default_mode"}:
        raise ValueError("defaults requires exactly default_mode")
      cfg.update(value)
    elif section == "routing" and isinstance(value, dict):
      cfg["routing"] = {**cfg.get("routing", {}), **value}
    elif section == "model_policy" and isinstance(value, dict):
      cfg["model_policy"] = {**cfg.get("model_policy", {}), **value}
    elif section == "model_tiers" and isinstance(value, dict):
      cfg["model_tiers"] = {**cfg.get("model_tiers", {}), **value}
    else:
      raise ValueError("section must be show/agents/providers/limits/routing/defaults/model_tiers/model_policy")
    # A selector-only update never changes the credentials of unrelated API providers.
    account_only = (section == "providers" and set(value or {}) == {"agy_account"}
                    and cfg["providers"][name].get("kind") == "antigravity")
    validate_config(cfg, check_bridge_credentials=not account_only)
    if account_only:
      import agy_account
      agy_account.resolve(cfg["providers"][name])
    st.write("config.json", cfg)
  return cfg


def automatic_allowed(role: dict[str, Any], workflow: str, workspace: str) -> bool:
  """Limit an opted-in role to its configured workflows and workspace when a scope is set."""
  workflows = role.get("automatic_workflows")
  return bool(role.get("enabled") and role.get("automatic") and
    (workflows is None or (workflow in workflows and workspace == role["workspace"])))


def choose(agent: dict[str, Any], provider: dict[str, Any], provider_name: str,
           model: str, effort: str) -> str | None:
  """Require an explicit, supported model-effort pair for every task."""
  for field, selected in (("models", model), ("efforts", effort)):
    if field in agent and selected not in agent[field]:
      raise ValueError("Choice is outside this agent's " + field + " allowlist; allowed: " + ", ".join(agent[field]))
  data = catalog(provider_name)
  if provider["kind"] == "antigravity" and data.get("launch_available") is False:
    raise ValueError("No eligible models confirmed by agy models; check the native CLI and refresh the catalog")
  if provider["kind"] == "codex":
    row = next((row for row in data["models"] if row.get("model") == model or row.get("id") == model), None)
    if row is None:
      raise ValueError("Model is absent from live Codex catalog; refresh catalog")
    allowed = [entry["reasoningEffort"] for entry in row.get("supportedReasoningEfforts", [])]
    if effort not in allowed:
      raise ValueError("Unsupported effort; available: " + ", ".join(allowed))
  elif model not in data["models"] or effort not in data["efforts"]:
    raise ValueError("Model/effort is outside provider allowlist; inspect delegate_catalog for " + provider_name
                     + ". Configured efforts: " + ", ".join(data["efforts"]))
  elif data.get("model_details"):
    row = next(
      (r for r in data["model_details"] if (r.get("id") or r.get("model")) == model),
      None,
    )
    if row is not None:
      levels = (
        (row.get("effort") or {}).get("supported_levels")
        if isinstance(row.get("effort"), dict)
        else row.get("supported_efforts") or row.get("efforts")
      )
      if levels is not None and effort not in levels:
        raise ValueError("Provider model does not support this effort: " + ", ".join(levels))
  return data.get("agy_account_id")


def summary(value: dict[str, Any], result: bool = False) -> dict[str, Any]:
  """Return compact public job information without repeatedly sending task context."""
  fields = (
    "id", "session_id", "request_id", "agent", "provider_name", "model", "effort", "rationale", "status",
    "task_id", "work_item", "review_round_number", "review_of", "plan_id", "route_origin", "complexity", "category", "permissions", "writable_roots",
    "workflow", "blind_context", "review_gate", "estimated_lines", "blind_context_warning",
    "created_at", "finished_at", "cwd", "source_cwd", "thread_id", "turn_id", "error", "result",
    "effort_observation", "report_source", "trace_message_count", "trace_storage_failed", "usage", "usage_delta", "agy_usage", "model_usage", "acceptance", "review", "subject_verdict", "subject_evidence", "review_evidence", "messages",
    "last_event", "resume_job", "cancel_requested", "codex_session", "cli_session", "agy_session", "account_alias", "allow_commit",
    "git_commit", "runtime_image", "timeout_warning", "auto_extend", "auto_extension", "runtime_stop_detail", "workspace_setup", "recovery",
    "await_completion", "delivery_check", "execution_environment", "selection", "source_inputs",
    "source_snapshot", "task_profile", "task_assessment", "worker_wait", "worker_wait_total_seconds",
    "progress_file", "wait_checkpoint", "progress_checkpoint", "last_wait_artifact", "computation_progress",
  )
  output = {field: value[field] for field in fields if field in value and (field != "result" or result)}
  denials = value.get("permission_denials")
  if isinstance(denials, list) and denials:
    output["permission_denials"] = denials[:8]
  output["job_runtime_version"] = runtime_image.job_version(value)
  output["server_runtime_version"] = runtime_image.VERSION
  for field in ("required_files", "output_files", "input_access"):
    if field in value:
      output[field] = value[field]
  if value.get("delivery_check"):
    report = value["delivery_check"]
    output["delivery_check"] = {k: v for k, v in report.items() if k != "findings"}
    output["delivery_check"]["findings"] = report.get("findings", [])[:5]
    output["delivery_check"]["findings_in_record"] = len(report.get("findings", []))
  if value.get("shutdown_observation"):
    observation = value["shutdown_observation"]
    output["shutdown_observation"] = {k: observation[k] for k in (
      "available", "observation_version", "live_child_count", "runtime_helper_count", "workload_or_unknown_count",
      "omitted", "observed_at", "note", "cleanup") if k in observation}
    output["shutdown_observation"]["active_commands"] = observation.get("active_commands", [])[:8]
    output["shutdown_observation"]["processes"] = [
      {k: row.get(k) for k in ("pid", "ppid", "name", "command_line", "command_line_status", "cwd", "arguments_truncated",
                              "executable", "process_kind", "classification_reason")}
      for row in sorted(observation.get("processes", []), key=lambda row: row.get("process_kind") == "runtime_helper")[:8]]
    output["shutdown_observation"]["processes_omitted_from_summary"] = max(0, observation.get("live_child_count", 0) - 8)
    output["shutdown_observation"]["detail_action"] = "delegate_job inspect"
  output["runtime"] = runtime.observe(value)
  if warning := delivery.parent_deadline_status(value):
    output["parent_deadline_warning"] = warning
  output["background"] = not value.get("await_completion", True)
  polls = value.get("parent_polls") or {}
  repeated = polls.get("status", 0) + polls.get("result", 0) >= 1
  if (value.get("completion_mode") == "notify" or value.get("completion_waiters")
      or (value["status"] in ACTIVE - {"orphaned"} and (repeated or value.get("wait_count")))):
    output["completion_mode"] = value.get("completion_mode", "wait")
    output["completion"] = completion.describe(value)
  output["attempt"] = at.describe(value)
  advice = at.recovery_advice(value)
  if advice is not None:
    output["recovery_advice"] = advice
  if meta := value.get("schedule"):
    output.update(logical_task_id=meta["logical_id"], attempt_id=value["id"], attempt_number=meta["attempt"],
      wake_mode=meta.get("wake_mode"), scheduler_phase=value.get("phase"), retention_state=value.get("retention_state","hot"))
    if value["status"]=="scheduled":
      sample=st.read("scheduler-heartbeat-"+st.key(meta["node"])+".json",{}) or {}
      queue=sample.get("next_waiting",[]) if sample.get("store")==meta["store"] else []
      active = st.read("active.json", [])
      limit = st.config()["max_concurrency"]
      reason = "global_limit" if len(active) >= limit else "awaiting_scheduler"
      if sample.get("store") != meta["store"] or time.time() - (sample.get("at") or 0) > 30:
        reason = "heartbeat_stale"
      output["queue"]={"executor":meta["node"],"observed_at":sample.get("at"),
                       "reason":reason, "active_count":len(active), "global_limit":limit,
                       "elapsed_seconds":round(max(0, time.time() - value["created_at"]), 2),
                       "sample_position":queue.index(value["id"])+1 if value["id"] in queue else None}
  output["record_path"] = str(st.root() / ("job-" + value["id"] + ".json"))
  return output


def check_quota(value: dict[str, Any], reserve: float) -> None:
  """Block observed exhausted/reserved Codex quota; missing data stays unknown."""
  if value.get("status") != "known":
    return
  data = value["data"]
  if data.get("ordinaryUsageAllowed") is False:
    raise ValueError("Ordinary Codex usage is unavailable; no paid fallback will be used")
  bucket = data.get("rateLimits", {})
  if bucket.get("spendControlReached") or bucket.get("rateLimitReachedType"):
    raise ValueError("Codex reported a reached usage limit")
  for window in (bucket.get("primary"), bucket.get("secondary")):
    if window and window.get("usedPercent", 0) >= 100 - reserve:
      raise ValueError("Codex quota reserve reached; choose another allowed provider or wait for reset")


def _progress_output(path: str, outputs: list[str] | None) -> tuple[str, list[str]]:
  """Validate a computation manifest as an explicit cwd-relative worker output."""
  name = drafts.validate([path])[0]
  files = input_contract.normalize(outputs, "output_files")
  return name, input_contract.normalize([*files, name], "output_files")


def plan_task(
  session_id: str,
  work_item: str = "main",
  operation: str = "read",
  estimated_main_tokens: int = 0,
  context_chars: int = 0,
  refresh: bool = False,
  complexity: str = "",
  category: str = "",
  requirements: dict[str, Any] | None = None,
  execution_profile: str = "auto",
  task_profile: dict[str, Any] | None = None,
  cwd: str = "",
  required_files: list[str] | None = None,
  output_files: list[str] | None = None,
  escalate: bool = False,
  permissions: str = "auto",
  writable_roots: list[str] | None = None,
  network_access: bool | None = None,
  workflow: str = "auto",
  blind_context: bool = False,
  review_gate: bool = False,
  estimated_lines: int | None = None,
  requested_model: str = "auto",
  requested_effort: str = "auto",
  task_hint: str = "",
  progress_file: str | None = None,
  request_id: str | None = None,
  resume_job: str | None = None,
  auto_extend: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Plan subtask routing and attach zero-token advisory dispatch guidance.

  Args:
    session_id: Owning parent session ID.
    work_item: Logical subtask identifier.
    operation: ``read`` or ``write`` intent when ``permissions`` is ``auto``.
    estimated_main_tokens: Optional parent token estimate.
    context_chars: Character length of context payload.
    refresh: Whether to bypass cached quota/catalog reads.
    complexity: Minimum complexity level or empty/``auto``.
    category: Subtask category label.
    requirements: Optional GPU, SSH, or network declarations.
    execution_profile: Sandbox profile (``auto``/``sandboxed``/``network``/``host``).
    task_profile: Structured subtask assessment signals.
    cwd: Execution directory for file-contract checks.
    required_files: Declared required input file paths.
    output_files: Declared output artifact paths.
    escalate: Explicit Astra escalation flag under ``sol-first``.
    permissions: Explicit subagent permission tier.
    writable_roots: Optional shared writable directories outside ``cwd``.
    network_access: Optional explicit network boolean override.
    workflow: Optional dispatch workflow preset (``auto``/``dual-plan``/``gate-review``/...).
    blind_context: Whether independent blind-context second opinion is requested.
    review_gate: Whether 2-tier BLOCKING/ADVISORY review gate is requested.
    estimated_lines: Optional estimated diff line count for inline break-even gating.
    requested_model: Optional exact model constraint when choosing a role.
    requested_effort: Optional exact effort constraint.
    task_hint: Short task description for workflow and sensitive-scope assessment.
    progress_file: Cwd-relative manifest monitored during execution.

  Returns:
    Planner decision dictionary enriched with zero-token ``advisory`` guidance.

  Raises:
    ValueError: If planning or advisory arguments fail validation.
  """
  if auto_extend is not None:
    runtime.validate_auto_extend(auto_extend, runtime.PARENT_WARNING_MIN_RUNTIME, st.config()["max_timeout_seconds"])
  st.key(session_id)
  if progress_file is not None:
    progress_file, output_files = _progress_output(progress_file, output_files)
  norm_workflow = _validate_advisory_args(workflow, blind_context, review_gate, estimated_lines)
  if norm_workflow == "dual-plan":
    blind_context = True
  if norm_workflow == "gate-review":
    review_gate = True
  base_kwargs: dict[str, Any] = {
    "work_item": work_item,
    "operation": operation,
    "estimated_main_tokens": estimated_main_tokens,
    "context_chars": context_chars,
    "refresh": refresh,
    "complexity": complexity,
    "category": category,
    "requirements": requirements,
    "execution_profile": execution_profile,
    "task_profile": task_profile,
    "cwd": cwd,
    "required_files": required_files,
    "output_files": output_files,
    "escalate": escalate,
    "permissions": permissions,
    "writable_roots": writable_roots,
    "network_access": network_access,
  }
  plan_params = inspect.signature(optimizer.plan).parameters
  extra_candidates = {
    "workflow": norm_workflow,
    "blind_context": blind_context,
    "review_gate": review_gate,
    "estimated_lines": estimated_lines,
    "requested_model": requested_model,
    "requested_effort": requested_effort,
    "task_hint": task_hint,
    "metered_extension": auto_extend is not None,
    "request_id": request_id,
    "resume_job": resume_job,
  }
  for key, val in extra_candidates.items():
    if key in plan_params and plan_params[key].kind != inspect.Parameter.VAR_KEYWORD:
      base_kwargs[key] = val
  decision = optimizer.plan(session_id, **base_kwargs)
  if isinstance(decision.get("advisory"), dict):
    rec = dict(decision["advisory"])
  else:
    norm_profile = policy.normalize(task_profile)
    state = st.session(session_id)
    caller = state.get("host_kind") or hosts.caller_host("claude")
    rounds = _review_rounds(session_id, work_item)
    task_hint = (norm_profile or {}).get("reason", "") or category or work_item
    eff_wf = "gate-review" if (review_gate and norm_workflow == "auto") else norm_workflow
    rec = _recommend_advisory(
      task_hint,
      caller_host=caller,
      workflow=eff_wf,
      task_profile=norm_profile,
      required_files=required_files,
      output_files=output_files,
      estimated_lines=estimated_lines,
      configured_agents=st.config().get("agents"),
      review_round=rounds,
    )
  if blind_context:
    rec = {**rec, "blind_context": True}
  if review_gate:
    rec = {**rec, "review_gate": True}
  enriched = {**decision, "advisory": rec, "progress_file": progress_file}
  plan_id = decision.get("id")
  if isinstance(plan_id, str) and (st.root() / ("plan-" + plan_id + ".json")).is_file():
    st.write("plan-" + plan_id + ".json", enriched)
  return _dispatch_receipt(session_id, enriched)


def qualify_implicit_route(arguments: dict[str, Any]) -> None:
  """Permit omitted targets only on the bounded read pilot; all spending still goes through run admission."""
  profile = policy.normalize(arguments.get("task_profile"))
  sensitive = advisory.is_sensitive_scope(input_contract.normalize(arguments.get("required_files"), "required_files"),
    " ".join(str(arguments.get(k, "")) for k in ("task", "acceptance", "context")))
  if (not policy.lightweight_read(profile, arguments.get("workflow", "auto"), sensitive)
      or optimizer.normalize_operation(arguments.get("operation", "read")) != "read"
      or arguments.get("permissions", "auto") not in {"auto", "read-only"}
      or arguments.get("execution_profile", "auto") not in {"auto", "sandboxed"}
      or arguments.get("complexity") == "complex"
      or any(arguments.get(k) for k in ("escalate", "review_of", "blind_context", "writable_roots", "network_access", "allow_commit", "output_files",
        "source_inputs", "snapshot_required_files", "progress_file", "resume_job", "plan_id", "auto_extend"))
      or any(capabilities.normalize(arguments.get("requirements")).values())):
    raise ValueError("Omitting agent is for bounded low-risk read-only documentation, copy or inspection reviews. "
                     "For other work specify agent (including auto) and the required capabilities.")


def _job_category(category: str, plan: dict[str, Any], previous: dict[str, Any] | None,
                  ledger: dict[str, Any] | None, profile: dict[str, Any] | None, workflow: str) -> str:
  """Use the same classification to select with history and to record a new sample."""
  value = category or plan.get("category") or (previous or {}).get("category") or (ledger or {}).get("category", "general")
  if not category and not plan and not previous and value == "general":
    value = (profile or {}).get("kind") or (workflow if workflow != "auto" else "general")
  return value[:80]


CAPACITY_WAIT_SECONDS = 20


def active_slots_locked() -> list[str]:
  """Prune settled references while preserving concurrent registrations and job results."""
  indexed = st.read("active.json", [])
  active = [jid for jid in dict.fromkeys(indexed) if st.job(jid)["status"] in ACTIVE]
  if active != indexed:
    st.write("active.json", active)
  return active


def sweep_active() -> list[str]:
  for jid in dict.fromkeys(st.read("active.json", [])):
    reconcile(jid, reap=True)
  with st.locked():
    return active_slots_locked()


def _dispatch_receipt(session_id: str, receipt: dict[str, Any]) -> dict[str, Any]:
  """Attach the next existing-job call to both admissions and work-item guard decisions."""
  if receipt.get("status") and receipt.get("id"):
    jid = receipt["id"]
    active = receipt["status"] in ACTIVE
  elif receipt.get("action") in {"wait", "collect", "reuse"}:
    jid = receipt.get("job_id") or next(iter(receipt.get("job_ids", [])), None)
    active = receipt["action"] == "wait"
  else:
    return receipt
  if jid:
    next_call = receipt.get("next_result_call")
    if (next_call is None and not receipt.get("result_delivery_complete")
        and receipt.get("next_action") not in {"await_notification", "waiter_running"}):
      next_call = {"name": "delegate_job", "arguments": {
        "session_id": session_id, "job_id": jid, "action": "status" if active else "result"}}
    receipt.update(session_id=session_id, job_id=jid, next_call=next_call)
  return receipt


def run(session_id: str, agent: str, model: str, effort: str, task: str, acceptance: str,
        rationale: str, cwd: str, context: str = "", one_shot: bool = False,
        timeout_seconds: int = 900, resume_job: str | None = None, work_item: str = "",
        plan_id: str = "", category: str = "", complexity: str = "", operation: str = "read",
        estimated_main_tokens: int = 0, wait_seconds: int = 0,
        await_completion: bool = True, allow_commit: bool = False,
        commit_message: str = "", commit_paths: list[str] | None = None,
        background: bool = False, requirements: dict[str, Any] | None = None,
        execution_profile: str = "auto", source_inputs: list[str] | None = None,
        notify: bool = False, task_profile: dict[str, Any] | None = None,
        required_files: list[str] | None = None, output_files: list[str] | None = None, escalate: bool = False,
        source_inputs_base: str | None = None, snapshot_required_files: bool | None = None,
        permissions: str = "auto", writable_roots: list[str] | None = None,
        network_access: bool | None = None, workflow: str = "auto",
        blind_context: bool = False, review_gate: bool = False,
        estimated_lines: int | None = None, progress_file: str | None = None, review_of: str | None = None,
        request_id: str | None = None,
        auto_extend: dict[str, Any] | None = None, capacity_wait_seconds: int = CAPACITY_WAIT_SECONDS,
        durable: bool | None = None, wake_mode: str | None = None) -> dict[str, Any]:
  """Dispatch under the resume guard, then wait without blocking worker archival.

  Args:
    session_id: Owning parent session ID.
    agent: Role name or ``auto``.
    model: Model identifier or ``auto``.
    effort: Reasoning effort level or ``auto``.
    task: Bounded task instructions for the worker.
    acceptance: Required verifiable acceptance criteria.
    rationale: Short selection rationale.
    cwd: Source working directory path.
    context: Optional focused context string.
    one_shot: Authorize a single explicit dispatch while session mode is off/manual.
    timeout_seconds: Total wall-clock cap (``0`` for unbounded).
    resume_job: Optional prior finished job ID to continue.
    work_item: Optional logical work-item key.
    request_id: Stable per-session identifier for a single dispatch, reusable on transport retries.
    plan_id: Optional precomputed plan identifier.
    category: Optional subtask category label.
    complexity: Optional minimum complexity label.
    operation: ``read`` or ``write`` when ``permissions`` is ``auto``.
    estimated_main_tokens: Optional main-agent token estimate for planning.
    wait_seconds: Initial synchronous wait duration (``0..50``).
    await_completion: Whether parent completion tracking waits for this job.
    allow_commit: Explicitly authorize scoped local commit on completion.
    commit_message: Commit message when ``allow_commit`` is True.
    commit_paths: Relative paths eligible for local commit.
    background: Explicitly detach without blocking parent completion.
    requirements: Optional declared GPU, SSH, or network requirements.
    execution_profile: Sandbox profile (``auto``/``sandboxed``/``network``/``host``).
    source_inputs: Optional repository-root-relative draft file paths to snapshot.
    notify: Arm completion notification while returning immediately.
    task_profile: Structured subtask assessment signals.
    required_files: Declared required input file paths.
    output_files: Declared output artifact paths.
    escalate: Explicit Astra escalation authorization under ``sol-first``.
    source_inputs_base: Explicit base (``repo`` or ``cwd``) for ``source_inputs``.
    snapshot_required_files: Opt-in snapshot of dirty/untracked ``required_files``.
    permissions: Parent-selected permission tier
      (``auto``/``read-only``/``workspace-write``/``workspace-shell``/``network-shell``/``full-access``).
    writable_roots: Extra existing directory paths writable outside ``cwd``.
    network_access: Optional explicit boolean overriding sandbox network access.
    workflow: Optional dispatch workflow preset (``auto``/``dual-plan``/``gate-review``/...).
    blind_context: Enforce independent second opinion without parent drafts.
    review_gate: Enforce 2-tier BLOCKING vs ADVISORY review rubric.
    estimated_lines: Optional estimated diff line count.
    progress_file: Optional cwd-relative output manifest for no-inference progress monitoring.
    review_of: A prior job whose outstanding findings the current revision addresses.

  Returns:
    Job receipt, planner decision, or collected result dictionary.

  Raises:
    ValueError: If arguments, permissions, contracts, or authorization checks fail.
  """
  if type(capacity_wait_seconds) is not int or not 0 <= capacity_wait_seconds <= 86400:
    raise ValueError("capacity_wait_seconds must be 0..86400")
  if type(wait_seconds) is not int or not 0 <= wait_seconds <= 50:
    raise ValueError("wait_seconds must be 0..50")
  if type(background) is not bool:
    raise ValueError("background must be a boolean")
  if type(notify) is not bool:
    raise ValueError("notify must be a boolean")
  if background:
    await_completion = False
    wait_seconds = 0
  if notify:
    wait_seconds = 0
  arguments = locals().copy()
  arguments.pop("background")
  arguments.pop("wait_seconds")
  arguments.pop("capacity_wait_seconds")
  if request_id is not None and (not isinstance(request_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", request_id)):
    raise ValueError("request_id must contain 1..100 letters, digits, underscores or hyphens")
  signature = registration.fingerprint(arguments) if request_id else ""
  deadline = time.monotonic() + capacity_wait_seconds
  expected_task = None
  while True:
    if request_id is None:
      receipt = _dispatch(**arguments, capacity_task=expected_task)
    else:
      with registration.submission(session_id):
        prior = registration.previous_submission(session_id, request_id, signature)
        receipt = ({**summary(reconcile(prior["id"])), "dispatch_state": "replayed"} if prior is not None
                   else _dispatch(**arguments, request_signature=signature, capacity_task=expected_task))
    if receipt.get("action") != "wait_capacity":
      break
    expected_task = receipt["task_id"]
    next_sweep = time.monotonic() + 5
    while time.monotonic() < deadline:
      time.sleep(min(2, max(0, deadline - time.monotonic())))
      if time.monotonic() >= next_sweep:
        active = sweep_active()
        next_sweep = time.monotonic() + 5
      else:
        active = st.read("active.json", [])
      state = st.session(session_id)
      owned = set(state["jobs"])
      receipt.update(active_count=len(active), limit=st.config()["max_concurrency"],
                     session_jobs=[jid for jid in active if jid in owned])
      if (request_id and request_id in state.get("dispatch_requests", {})) or len(active) < receipt["limit"]:
        break
    else:
      if request_id:
        existing = registration.previous_submission(session_id, request_id, signature)
        if existing:
          receipt = {**summary(reconcile(existing["id"])), "dispatch_state": "replayed"}
      break
  if wait_seconds and receipt.get("id") and "action" not in receipt:
    waited = jobs(session_id, "result", receipt["id"], wait_seconds=wait_seconds)
    waited.update({k: receipt[k] for k in ("request_id", "dispatch_state") if k in receipt})
    receipt = waited
  if receipt.get("action") and not receipt.get("status"):
    receipt.update(dispatch_state="not_created", session_id=session_id)
    if request_id is not None:
      receipt["request_id"] = request_id
  return _dispatch_receipt(session_id, receipt)


def start(session_id: str, agent: str, model: str, effort: str, task: str, acceptance: str,
          rationale: str, cwd: str, context: str = "", one_shot: bool = False,
          timeout_seconds: int = 900, resume_job: str | None = None, work_item: str = "",
          plan_id: str = "", category: str = "", complexity: str = "", operation: str = "read",
          estimated_main_tokens: int = 0, wait_seconds: int = 0,
          await_completion: bool = True, allow_commit: bool = False,
          commit_message: str = "", commit_paths: list[str] | None = None,
          background: bool = False, requirements: dict[str, Any] | None = None,
          execution_profile: str = "auto", source_inputs: list[str] | None = None,
          notify: bool = False, task_profile: dict[str, Any] | None = None,
          required_files: list[str] | None = None, output_files: list[str] | None = None,
          escalate: bool = False, source_inputs_base: str | None = None,
          snapshot_required_files: bool | None = None, permissions: str = "auto",
          writable_roots: list[str] | None = None, network_access: bool | None = None,
          workflow: str = "auto", blind_context: bool = False, review_gate: bool = False,
          estimated_lines: int | None = None, progress_file: str | None = None, review_of: str | None = None,
        request_id: str | None = None,
        auto_extend: dict[str, Any] | None = None, capacity_wait_seconds: int = CAPACITY_WAIT_SECONDS,
        durable: bool | None = None, wake_mode: str | None = None) -> dict[str, Any]:
  """Start a delegated task via ``run()`` with optional workflow/blind/review-gate contracts.

  Args:
    session_id: Owning parent session ID.
    agent: Role name or ``auto``.
    model: Model identifier or ``auto``.
    effort: Reasoning effort level or ``auto``.
    task: Bounded task instructions for the worker.
    acceptance: Required verifiable acceptance criteria.
    rationale: Short selection rationale.
    cwd: Source working directory path.
    context: Optional focused context string.
    one_shot: Authorize a single explicit dispatch while session mode is off/manual.
    timeout_seconds: Total wall-clock cap (``0`` for unbounded).
    resume_job: Optional prior finished job ID to continue.
    work_item: Optional logical work-item key.
    request_id: Stable per-session identifier for a single dispatch, reusable on transport retries.
    plan_id: Optional precomputed plan identifier.
    category: Optional subtask category label.
    complexity: Optional minimum complexity label.
    operation: ``read`` or ``write`` when ``permissions`` is ``auto``.
    estimated_main_tokens: Optional main-agent token estimate for planning.
    wait_seconds: Initial synchronous wait duration (``0..50``).
    await_completion: Whether parent completion tracking waits for this job.
    allow_commit: Explicitly authorize scoped local commit on completion.
    commit_message: Commit message when ``allow_commit`` is True.
    commit_paths: Relative paths eligible for local commit.
    background: Explicitly detach without blocking parent completion.
    requirements: Optional declared GPU, SSH, or network requirements.
    execution_profile: Sandbox profile (``auto``/``sandboxed``/``network``/``host``).
    source_inputs: Optional repository-root-relative draft file paths to snapshot.
    notify: Arm completion notification while returning immediately.
    task_profile: Structured subtask assessment signals.
    required_files: Declared required input file paths.
    output_files: Declared output artifact paths.
    escalate: Explicit Astra escalation authorization under ``sol-first``.
    source_inputs_base: Explicit base (``repo`` or ``cwd``) for ``source_inputs``.
    snapshot_required_files: Opt-in snapshot of dirty/untracked ``required_files``.
    permissions: Parent-selected permission tier.
    writable_roots: Extra existing directory paths writable outside ``cwd``.
    network_access: Optional explicit boolean overriding sandbox network access.
    workflow: Optional dispatch workflow preset.
    blind_context: Enforce independent second opinion without parent drafts.
    review_gate: Enforce 2-tier BLOCKING vs ADVISORY review rubric.
    estimated_lines: Optional estimated diff line count.
    progress_file: Optional cwd-relative output manifest for no-inference progress monitoring.
    review_of: A prior job whose outstanding findings the current revision addresses.

  Returns:
    Job receipt, planner decision, or collected result dictionary.

  Raises:
    ValueError: If arguments, permissions, contracts, or authorization checks fail.
  """
  return run(**locals())


@thread_cleanup.guard_resume
def _dispatch(session_id: str, agent: str, model: str, effort: str, task: str, acceptance: str,
        rationale: str, cwd: str, context: str = "", one_shot: bool = False,
        timeout_seconds: int = 900, resume_job: str | None = None, work_item: str = "",
        plan_id: str = "", category: str = "", complexity: str = "", operation: str = "read",
        estimated_main_tokens: int = 0, await_completion: bool = True, allow_commit: bool = False,
        commit_message: str = "", commit_paths: list[str] | None = None,
        requirements: dict[str, Any] | None = None, execution_profile: str = "auto",
        source_inputs: list[str] | None = None, notify: bool = False,
        task_profile: dict[str, Any] | None = None, required_files: list[str] | None = None,
        output_files: list[str] | None = None, escalate: bool = False,
        source_inputs_base: str | None = None, snapshot_required_files: bool | None = None,
        permissions: str = "auto", writable_roots: list[str] | None = None,
        network_access: bool | None = None, workflow: str = "auto",
        blind_context: bool = False, review_gate: bool = False,
        estimated_lines: int | None = None, progress_file: str | None = None, review_of: str | None = None,
        request_id: str | None = None, request_signature: str = "",
        auto_extend: dict[str, Any] | None = None, capacity_task: str | None = None,
        durable: bool | None = None, wake_mode: str | None = None) -> dict[str, Any]:
  """Validate authorization and selection, then start a detached bounded worker."""
  st.key(session_id)
  scfg = scheduler.config()
  if durable is not None and type(durable) is not bool:
    raise ValueError("durable must be boolean")
  if wake_mode not in {None,"auto","native","checkpoint"} or (wake_mode and not resume_job):
    raise ValueError("wake_mode requires resume_job and must be auto/native/checkpoint")
  if durable is True and not scheduler.policy(scfg):
    raise ValueError("Durable scheduler is not active on this execution host")
  managed = scheduler.policy(scfg)
  if scfg and scfg["mode"]=="drain" and scheduler.local_node() in scfg["nodes"]:
    raise ValueError("Scheduler draining; no new work admitted")
  if managed and durable is False:
    raise ValueError("This host uses durable admission; direct launch is disabled")
  if resume_job and resume_job.startswith("l"):
    resume_job = st.session(session_id).get("lifecycle_heads",{}).get(st.key(resume_job))
    if not resume_job:raise ValueError("Unknown logical task in this session")

  sweep_active()
  workflow = _validate_advisory_args(workflow, blind_context, review_gate, estimated_lines)
  independent = bool(request_id and (blind_context or workflow == "dual-plan") and not resume_job and not review_of)
  launch = persistent_tasks.context(session_id)
  operation = optimizer.normalize_operation(operation)
  permissions = capabilities.normalize_permissions(permissions)
  permissions_explicit = permissions != "auto"
  roots_declared = writable_roots is not None
  net_declared = network_access is not None
  if type(escalate) is not bool or (snapshot_required_files is not None and type(snapshot_required_files) is not bool):
    raise ValueError("escalate and snapshot_required_files must be booleans")
  if source_inputs_base not in {None, "repo", "cwd"}:
    raise ValueError("source_inputs_base must be repo or cwd")
  input_paths = drafts.validate(source_inputs)
  profile_supplied = task_profile is not None
  task_profile = policy.normalize(task_profile)
  required_declared, output_declared = required_files is not None, output_files is not None
  required_files = input_contract.normalize(required_files, "required_files")
  output_files = input_contract.normalize(output_files, "output_files")
  if any(not isinstance(s, str) for s in (task, context, acceptance)) or len(task) + len(context) + len(acceptance) > 100000:
    raise ValueError("Task packet must be text up to 100000 characters; pass focused context")
  if not required_declared:
    required_files = input_contract.normalize(input_contract.discover(task + "\n" + context + "\n" + acceptance), "required_files")
  selection_plan = st.read("plan-" + st.key(plan_id) + ".json", {}) if plan_id else {}
  previous = st.job(resume_job) if resume_job else None
  if previous and previous["session_id"] != session_id:
    raise ValueError("Resume must use the same session")
  wake_parent = previous if previous and previous.get("schedule") else None
  restore_kind = "new"
  if wake_parent:
    if agent=="auto" and (st.session(session_id)["mode"]!="auto" or not wake_parent["configured_role"].get("automatic")):
      raise ValueError("Automatic wake requires an enabled automatic role; use an explicitly authorized one-shot role")
    if not managed or wake_parent["schedule"]["store"] != scfg["identity"]:
      raise ValueError("Wake this managed attempt through its active scheduler")
    if (wake_parent["status"] in ACTIVE or not wake_parent.get("finished_at") or
        wake_parent.get("retention_state")=="tombstone" or wake_parent.get("loop_id") or
        has_active_group(wake_parent) or alive(wake_parent.get("worker_identity"))):
      raise ValueError("Attempt cannot be woken until settled and retained; use loop controls for loop children")
    limits=retention.windows(wake_parent,scfg)
    if time.time() >= limits["archive_until"] and not wake_parent.get("lifecycle_pin"):
      raise ValueError("Wake evidence retention expired")
    if str(Path(cwd).resolve())!=wake_parent["source_cwd"] or (agent!="auto" and agent!=wake_parent["agent"]):
      raise ValueError("Wake must retain the original source workspace and role")
    if not request_id:
      raise ValueError("Managed wake needs a new stable request_id")
    agent = wake_parent["agent"]
    current_cfg = st.config()
    if (current_cfg["providers"].get(wake_parent["provider_name"]) != wake_parent["provider"]
        or current_cfg["agents"].get(agent) != wake_parent["configured_role"]):
      raise ValueError("Wake provider/role grant changed; inspect before starting different work")
    if work_item and work_item != wake_parent["work_item"]:
      raise ValueError("Wake must retain the original work item")
    work_item = wake_parent["work_item"]
    old_env = capabilities.from_job(wake_parent)
    if permissions_explicit and permissions != wake_parent["permissions"]:
      raise ValueError("Wake permission changed")
    if roots_declared and capabilities.normalize_writable_roots(writable_roots, base_cwd=str(Path(cwd).resolve())) != old_env["writable_roots"]:
      raise ValueError("Wake roots changed")
    if net_declared and capabilities.normalize_network_access(network_access) != old_env.get("network_access_requested"):
      raise ValueError("Wake network scope changed")
    if requirements is not None and capabilities.normalize(requirements) != old_env["requirements"]:
      raise ValueError("Wake requirements changed")
    if execution_profile not in {"auto", old_env["profile"]}:
      raise ValueError("Wake profile changed")
    restore_kind = scheduler.restore_kind(wake_parent, wake_mode or "auto", limits)
    if restore_kind == "checkpoint":
      context = (context + "\n\n" + retention.checkpoint(wake_parent)).strip()
      if len(context) + len(task) + len(acceptance) > 100000:
        raise ValueError("Checkpoint handoff exceeds packet limit")
      permissions, permissions_explicit = wake_parent["permissions"], True
      writable_roots, roots_declared = list(old_env["writable_roots"]), True
      network_access = old_env.get("network_access_requested")
      net_declared = network_access is not None
      requirements = old_env["requirements"]
      required_files = input_contract.normalize(list(dict.fromkeys([*wake_parent.get("required_files", []), *required_files])), "required_files")
      if old_env["profile"] in capabilities.PROFILES:
        execution_profile = old_env["profile"]
      if source_inputs is not None and input_paths != wake_parent.get("source_inputs", []):
        raise ValueError("Wake source_inputs changed")
      input_paths = list(wake_parent.get("source_inputs", []))
      source_inputs_base = source_inputs_base or wake_parent.get("source_inputs_base")
      if snapshot_required_files is None:
        snapshot_required_files = wake_parent.get("snapshot_required_files", False)
      if not output_declared:
        output_files = list(wake_parent.get("output_files", []))
      previous = None
      resume_job = None
  elif wake_mode:
    raise ValueError("wake_mode requires a scheduler-managed attempt")
  if review_of is not None:
    prior_review = st.job(st.key(review_of))
    active_task = st.session(session_id).get("active_task")
    if (not active_task or active_task != prior_review.get("task_id")
        or prior_review.get("session_id") != session_id or launch):
      raise ValueError("review_of must belong to the original open task in this session")
    work_item = optimizer.review_key(accounting.load(active_task), prior_review, session_id, work_item)
    if (resume_job or operation != "read" or permissions not in {"auto", "read-only"} or writable_roots
        or workflow not in {"auto", "gate-review"} or (Path(cwd).resolve() !=
        Path(prior_review.get("source_cwd") or prior_review["cwd"]).resolve())):
      raise ValueError("review_of requires a fresh read-only gate review in the original source cwd")
    permissions, permissions_explicit, workflow = "read-only", True, "gate-review"
  if selection_plan.get("workflow") and workflow not in {"auto", selection_plan["workflow"]}:
    raise ValueError("Workflow differs from its plan; obtain a fresh plan")
  blind_context = blind_context or bool(selection_plan.get("blind_context"))
  review_gate = review_gate or bool(selection_plan.get("review_gate"))
  if workflow == "auto" and selection_plan.get("workflow"):
    workflow = selection_plan["workflow"]
  if workflow == "auto" and previous:
    workflow = previous.get("workflow", "auto")
  planning_workflow = workflow
  if agent == "auto":
    workflow = advisory.effective_workflow(workflow, task, task_profile or (previous or {}).get("task_profile"),
                                           [*required_files, *output_files], blind_context=blind_context, review_gate=review_gate)
  blind_context = blind_context or workflow == "dual-plan"
  review_gate = review_gate or workflow == "gate-review"
  if blind_context:
    if resume_job:
      raise ValueError(
        "blind_context=True forbids resume_job; start a fresh conversation for an independent opinion"
      )
    if input_paths:
      raise ValueError(
        "blind_context=True forbids source_inputs drafts; pass only raw user request and verified facts"
      )
    if _BLIND_LEAK_RE.search(task) or _BLIND_LEAK_RE.search(context):
      raise ValueError(
        "blind_context=True rejects parent draft in task/context; pass only raw user intent and neutral facts"
      )
  blind_warning = (
    "Large context passed with blind_context=True; ensure parent drafts were excluded"
    if (blind_context and len(context) > 4000) else None
  )
  if blind_context or review_gate:
    snippet = _contract_snippet(
      workflow, blind_context=blind_context, review_gate=review_gate,
    )
    if snippet:
      context = (context.rstrip() + "\n\n" + snippet) if context.strip() else snippet
  if len(task) + len(context) + len(acceptance) > 100000:
    raise ValueError("Task packet exceeds 100000 characters; pass focused context")
  workdir = Path(cwd).resolve(strict=True)
  if not workdir.is_dir():
    raise ValueError("cwd must be a directory")
  norm_roots = capabilities.normalize_writable_roots(writable_roots, base_cwd=str(workdir))
  net_req = capabilities.normalize_network_access(network_access)
  if complexity == "auto":
    complexity = ""
  if type(one_shot) is not bool or type(await_completion) is not bool:
    raise ValueError("one_shot and await_completion must be booleans")
  cfg = st.config()
  runtime.validate_auto_extend(auto_extend, timeout_seconds, cfg["max_timeout_seconds"])
  if previous and agent != "auto" and previous["agent"] != agent:
    raise ValueError("Resume must use the same session and role")
  if previous and task_profile is None:
    task_profile = previous.get("task_profile")
  if previous:
    if not required_declared:
      required_files = input_contract.normalize(previous.get("required_files", []) + required_files, "required_files")
    if not output_declared:
      output_files = input_contract.normalize(previous.get("output_files"), "output_files")
    old_inputs = previous.get("source_inputs", [])
    if source_inputs is not None and input_paths != old_inputs:
      raise ValueError("Resume preserves its existing source_inputs snapshot; use a fresh task to select new inputs")
    input_paths = old_inputs
  if previous:
    if source_inputs_base is not None and source_inputs_base != previous.get("source_inputs_base", "repo"):
      raise ValueError("Resume cannot change source_inputs_base")
    if snapshot_required_files is not None and snapshot_required_files != previous.get("snapshot_required_files", False):
      raise ValueError("Resume cannot replace its input snapshot")
  if progress_file is None:
    progress_file = (previous or {}).get("progress_file")
  source_inputs_base = source_inputs_base or (previous or {}).get("source_inputs_base", "repo")
  snapshot_required_files = snapshot_required_files if snapshot_required_files is not None else (previous or {}).get("snapshot_required_files", False)
  if snapshot_required_files and not required_files:
    raise ValueError("snapshot_required_files requires nonempty required_files")
  requirements_declared = requirements is not None
  if previous:
    prior_execution = capabilities.from_job(previous)
    if not permissions_explicit:
      permissions = previous.get("permissions") or prior_execution["permissions"]
    if not roots_declared:
      norm_roots = list(previous.get("writable_roots") or prior_execution.get("writable_roots") or [])
    if not net_declared:
      net_req = prior_execution.get("network_access_requested")
    if requirements is None:
      requirements = prior_execution["requirements"]
    if execution_profile == "auto":
      if permissions_explicit or net_declared:
        execution_profile = "auto"
      else:
        execution_profile = (
          prior_execution["profile"]
          if prior_execution["profile"] not in {"file-tools", "workspace-shell"} else "sandboxed"
        )
  capabilities.normalize(requirements)
  capabilities.validate_profile(execution_profile)
  planned_progress = selection_plan.get("progress_file")
  if progress_file is None:
    progress_file = planned_progress
  if progress_file is not None:
    progress_file, output_files = _progress_output(progress_file, output_files if output_declared else
                                                  selection_plan.get("output_files", output_files))
    if plan_id and planned_progress != progress_file:
      raise ValueError("progress_file differs from its plan; obtain a fresh plan")
    output_declared = True
  if not previous and not permissions_explicit and agent != "auto" and "permissions" in selection_plan:
    permissions = selection_plan["permissions"]
  if not previous and not roots_declared and "writable_roots" in selection_plan:
    norm_roots = list(selection_plan["writable_roots"])
  if not previous and not net_declared and "network_access_requested" in selection_plan:
    net_req = selection_plan["network_access_requested"]
  if permissions != "auto":
    operation = "read" if permissions == "read-only" else "write"
  elif norm_roots:
    operation = "write"
  if complexity and complexity not in {"trivial", "simple", "standard", "complex"}:
    raise ValueError("Invalid complexity")
  automatic = agent == "auto"
  if automatic:
    if (input_paths or snapshot_required_files) and operation != "write":
      raise ValueError("source_inputs requires operation='write' for automatic builder selection")
    if plan_id:
      raise ValueError("Automatic agent selection cannot reuse a preselected plan")
    if st.session(session_id)["mode"] != "auto":
      raise ValueError("Automatic selection requires session opt-in; use explicit role/model for a one-shot request")
    if complexity and complexity not in {"trivial", "simple", "standard", "complex"}:
      raise ValueError("Invalid complexity")
    state = st.session(session_id)
    root_task = persistent_tasks.task_for(session_id) or (accounting.load(state["active_task"]) if state.get("active_task") else accounting.begin(session_id))
    with st.locked():
      root_task = accounting.load(root_task["id"])
      if not root_task["jobs"]:
        root_task["label"] = task.splitlines()[0][:120] if task.strip() else root_task["label"]
        accounting.save(root_task)
    work_item = work_item or (previous.get("work_item", "main") if previous else
      optimizer.default_work_item(task, acceptance, context, str(workdir), operation,
        required_files, output_files, input_paths, source_inputs_base, snapshot_required_files,
        permissions, norm_roots, net_req))
    decision = plan_task(
      session_id, work_item, operation, estimated_main_tokens, len(task) + len(acceptance) + len(context),
      complexity=complexity, category=category, requirements=requirements,
      execution_profile=execution_profile, task_profile=task_profile, cwd=str(workdir),
      required_files=required_files, output_files=output_files, escalate=escalate,
      permissions=permissions, writable_roots=norm_roots, network_access=net_req,
      workflow=planning_workflow, blind_context=blind_context, review_gate=review_gate,
      estimated_lines=estimated_lines, requested_model=model, requested_effort=effort,
      task_hint=task, progress_file=progress_file, request_id=request_id if independent else None, resume_job=resume_job,
      auto_extend=auto_extend,
    )
    if decision["action"] != "delegate":
      return decision
    agent, model, effort, plan_id = decision["agent"], decision["model"], decision["effort"], decision["id"]
    selection_plan = st.read("plan-" + st.key(plan_id) + ".json", {})
    if not permissions_explicit:
      permissions = decision.get("permissions", "auto")
    if not roots_declared and "writable_roots" in decision:
      norm_roots = list(decision["writable_roots"])
    rationale = rationale + " | " + decision["reason"]
  configured_role = cfg["agents"].get(agent)
  if not configured_role or not configured_role["enabled"]:
    names = [name for name, row in cfg["agents"].items() if row["enabled"]]
    raise ValueError("Agent is missing or disabled; enabled agent names: " + ", ".join(names) +
                     ". Use delegate_catalog(provider_name=...) for roles/models/efforts")
  provider_name = configured_role["provider"]
  provider = cfg["providers"][provider_name]
  if auto_extend is not None and provider["kind"] != "codex":
    raise ValueError("auto_extend requires a Codex worker with live per-job token counters")
  if not provider["enabled"]:
    raise ValueError("Provider is disabled")
  role = capabilities.effective_role(
    configured_role, provider, permissions, writable_roots=norm_roots, base_cwd=str(workdir),
  )
  resolved_permissions = role["permissions"]
  if (input_paths or snapshot_required_files) and role["workspace"] != "worktree":
    raise ValueError(
      "source_inputs is for isolated worktree builders; read-only reviewers already see current source files"
    )
  commits.validate(allow_commit, commit_message, commit_paths, role["workspace"])
  if any(not isinstance(s, str) or not s.strip() for s in (model, effort, task, acceptance, rationale)):
    raise ValueError("model, effort, task, acceptance and selection rationale are required")
  if len(task) + len(context) + len(acceptance) > 100000:
    raise ValueError("Task packet exceeds 100000 characters; pass focused context")
  workdir = Path(cwd).resolve(strict=True)
  if not workdir.is_dir():
    raise ValueError("cwd must be a directory")
  runtime.validate(timeout_seconds, cfg["max_timeout_seconds"])

  def authorize(state: dict[str, Any]) -> None:
    if automatic or not one_shot:
      current_role = st.config()["agents"].get(agent, {})
      if state["mode"] != "auto" or not current_role.get("automatic"):
        raise ValueError("Delegation is off/manual or this role is manual-only; explicit one-shot request required")
      if not automatic_allowed(current_role, workflow, role["workspace"]):
        allowed = ", ".join(current_role.get("automatic_workflows") or [])
        raise ValueError("Automatic role is outside its configured workflow/workspace scope: "
                         f"{agent} allows {allowed} in {current_role['workspace']}; requested {workflow} "
                         f"in {role['workspace']}. Choose an eligible role/workflow for the actual task.")
    if state["agents"] is not None and agent not in state["agents"]:
      raise ValueError("Agent is outside this session's allowed pool")
    if launch and agent not in launch["authorized_agents"]:
      raise ValueError("Agent is outside the persistent task's original pool")

  authorize(st.session(session_id))
  selection_state = st.session(session_id)
  selection_task = persistent_tasks.task_for(session_id) or (accounting.load(selection_state["active_task"]) if selection_state.get("active_task") else None)
  if not work_item:
    work_item = (previous.get("work_item", "main") if previous else selection_plan.get("work_item") or
      optimizer.default_work_item(task, acceptance, context, str(workdir),
        "write" if role["workspace"] == "worktree" else "read",
        required_files, output_files, input_paths, source_inputs_base, snapshot_required_files,
        permissions if permissions_explicit else "auto", norm_roots, net_req))
  item = work_item
  attempts = [st.job(j) for j in selection_task["jobs"] if optimizer.matches_work_item(st.job(j), item)] if selection_task else []
  last_attempt = next((j for j in reversed(attempts) if at.model_attempted(j)), None)
  if "required_files" in selection_plan:
    expected_paths = {(workdir / name).resolve() for name in selection_plan["required_files"]}
    current_paths = {(workdir / name).resolve() for name in required_files}
    if ((required_declared and current_paths != expected_paths)
        or (not required_declared and not current_paths <= expected_paths)):
      raise ValueError("required_files differs from its plan; obtain a fresh plan")
    if output_declared and output_files != selection_plan["output_files"]:
      raise ValueError("output_files differs from its plan; obtain a fresh plan")
    if ("writable_roots" not in selection_plan and norm_roots) or (
        "network_access_requested" not in selection_plan
        and (net_req is not None or resolved_permissions in {"network-shell", "full-access"})
    ):
      raise ValueError("Plan predates parent sandbox controls; obtain a fresh plan")
    if roots_declared and "writable_roots" in selection_plan and norm_roots != selection_plan["writable_roots"]:
      raise ValueError("writable_roots differs from its plan; obtain a fresh plan")
    if (net_declared and "network_access_requested" in selection_plan
        and net_req != selection_plan["network_access_requested"]):
      raise ValueError("network_access differs from its plan; obtain a fresh plan")
    required_files, output_files = selection_plan["required_files"], selection_plan["output_files"]
    if selection_plan["cwd"] and str(workdir) != selection_plan["cwd"]:
      raise ValueError("cwd differs from its file-access plan; obtain a fresh plan")
  elif selection_plan and (required_files or output_files):
    raise ValueError("Plan predates file-access checks; obtain a fresh plan")
  if selection_plan.get("assessment"):
    assessment = selection_plan["assessment"]
    if profile_supplied and task_profile != assessment["profile"]:
      raise ValueError("task_profile differs from its plan; obtain a fresh plan")
    if complexity and policy.LEVELS[complexity] > policy.LEVELS[assessment["complexity"]]:
      raise ValueError("complexity exceeds its plan; obtain a fresh plan")
    task_profile = assessment["profile"]
  else:
    if not profile_supplied and attempts and attempts[-1].get("task_profile") is not None:
      task_profile = policy.normalize(attempts[-1]["task_profile"])
    inherited = selection_plan.get("complexity") or (previous or {}).get("complexity") or (
      attempts[-1].get("complexity") if attempts else None) or (selection_task or {}).get("complexity", "standard")
    assessment = policy.assess(task_profile, complexity, inherited)
  complexity = assessment["complexity"]
  if (assessment["requires_shell"] and provider["kind"] != "codex"
      and resolved_permissions not in {"workspace-shell", "network-shell", "full-access"}):
    raise ValueError(
      "Task assessment requires shell/tests/replay; this selected role has file tools only. "
      "Pass permissions='workspace-shell'|'network-shell'|'full-access' or choose an execution role explicitly"
    )
  execution_cwd = previous["cwd"] if previous else str(workdir)
  execution = capabilities.select(
    configured_role, provider, requirements, execution_profile,
    permissions=resolved_permissions, writable_roots=norm_roots, network_access=net_req,
  )
  access = input_contract.check(
    provider, role["workspace"], execution_cwd, required_files, output_files,
    permissions=resolved_permissions, writable_roots=norm_roots,
    unrestricted_fs=capabilities.is_unrestricted_fs(execution),
  )
  if not previous and role["workspace"] == "worktree":
    workspaces.preflight_source(
      str(workdir), input_paths, source_inputs_base, required_files, bool(snapshot_required_files), commit_paths,
    )
  if previous:
    old = capabilities.from_job(previous)
    execution["declared"] = requirements_declared or old.get("declared", False)
    if role["workspace"] != previous["role"]["workspace"]:
      raise ValueError("Resume cannot switch between read-only source cwd and an isolated worktree; start a new task")
    parent_override = permissions_explicit or roots_declared or net_declared
    if (execution["requirements"] != old["requirements"]
        or (not parent_override and execution["profile"] != old["profile"])):
      raise ValueError("Resume cannot change execution profile/resource requirements; create a new task with explicit handoff")
  if model_cooldown(provider_name, model):
    raise ValueError("Model is temporarily at capacity; wait for the 60-second cooldown or choose another allowed model")
  route_origin = "cross_backend_plan" if plan_id else "role_auto" if "auto" in (model, effort) else "fixed_pair"
  selection = selection_plan.get("route_comparison") or None
  if model == "auto" or effort == "auto":
    requested = {"model": model, "effort": effort}
    recommended = (policy.claude_effort(assessment) if provider["kind"] == "claude"
                   else assessment.get("recommended_effort", ""))
    model, effort = optimizer.role_pair(role, provider, catalog(provider_name), model, effort,
                                        complexity, provider_name, last_attempt, escalate=escalate,
                                        recommended_effort=recommended, agent_name=agent,
                                        parent_task={"category": _job_category(category, selection_plan, previous, selection_task, task_profile, workflow),
                                          "complexity": complexity,
                                          "parent_host": selection_state.get("host_kind", "claude")})
    selection = {"requested": requested, "objective": cfg["routing"]["objective"], "model": model, "effort": effort, "complexity": complexity,
                 "model_family": policy.family(model), "assessment": assessment,
                 "scope": "Selected role/provider only; capability tiers are heuristics"}
  rejection = dispatch_policy.reason(model, role, provider, escalate, last_attempt, cfg, complexity=complexity)
  if rejection:
    raise ValueError(rejection)
  catalog_identity = choose(role, provider, provider_name, model, effort)
  quota_snapshot = quota(provider_name, session_id=session_id)
  if provider["kind"] == "antigravity":
    import agy_worker
    if catalog_identity != quota_snapshot.get("agy_account_id"):
      raise ValueError("AGY account changed between catalog and quota check; replan")
    prior_account = wake_parent or previous
    if prior_account and prior_account.get("agy_account_id") != catalog_identity:
      raise ValueError("AGY continuation requires the original account")
    agy_worker.check_subscription(quota_snapshot, model, cfg["quota_reserve_percent"])
  if quota_snapshot.get("status") == "limited" and quota_snapshot.get("model") == model:
    raise ValueError("Provider recently reported this model's limit: " + str(quota_snapshot.get("reason")))
  if provider["kind"] == "codex":
    check_quota(quota_snapshot, cfg["quota_reserve_percent"])
  available = budget.remaining(quota_snapshot, "codex" if provider["kind"] == "codex" else "claude")
  if available is not None and available <= cfg["quota_reserve_percent"]:
    raise ValueError("Known quota is at or below the configured reserve; choose another allowed provider or wait")
  if provider["kind"] == "anthropic":
    credentials.environment(provider)
    if quota_snapshot.get("status") == "known" and quota_snapshot.get("data", {}).get("is_available") is False:
      raise ValueError("Provider reports insufficient API balance")
  usage_baseline = {}
  if previous:
    if previous["session_id"] != session_id or previous["agent"] != agent:
      raise ValueError("Resume must use the same session and role")
    previous = reconcile(resume_job)
    if has_active_group(previous):
      raise ValueError("Previous backend cleanup is unconfirmed; resume is blocked")
    if previous["status"] in ACTIVE or not previous.get("finished_at") or not previous.get("thread_id"):
      raise ValueError("Resume requires a finished job with a backend session ID")
    if (previous["provider_name"] != provider_name
        or previous.get("configured_role", previous["role"]) != configured_role
        or previous["provider"] != provider):
      raise ValueError("Role changed; create a new task with explicit handoff")
    if str(workdir) != previous["source_cwd"]:
      raise ValueError("Resume cwd must match original source_cwd")
    if role["workspace"] == "worktree":
      workspaces.preflight_resume(previous["cwd"], previous.get("worktree"), commit_paths or [])
    # A manual cleanup can orphan an older attempt no longer in active.json.
    # The per-thread guard spans this check and registration of the new job.
    siblings = []
    active_ids = set(st.read("active.json", []))
    for sibling_id in dict.fromkeys([resume_job, *st.session(session_id)["jobs"], *active_ids]):
      sibling = st.read("job-" + st.key(sibling_id) + ".json")
      if sibling is None and sibling_id in active_ids:
        raise ValueError("Active job record missing; backend cleanup is unconfirmed")
      if sibling is None or sibling.get("thread_id") != previous["thread_id"]:
        continue
      if sibling.get("session_id") != session_id:
        raise ValueError("Conflicting backend thread owner; resume is blocked")
      siblings.append(sibling)
      sibling = reconcile(sibling_id)
      if sibling["status"] in ACTIVE or has_active_group(sibling):
        raise ValueError("This backend thread already has an active job or unconfirmed cleanup")
    latest = siblings[-1]  # Session registration order is stable; cleanup can rewrite finished_at.
    usage_baseline = (latest.get("usage") or {}).get("total")
  job_id = "j" + uuid.uuid4().hex[:16]
  image = runtime_image.freeze(Path(__file__).resolve().parent)
  parent_state = st.session(session_id)
  parent_task = persistent_tasks.task_for(session_id) or (accounting.load(parent_state["active_task"]) if parent_state.get("active_task") else accounting.begin(session_id))
  work_item = work_item or (previous.get("work_item", "main") if previous else "main")
  st.key(work_item)
  classification = st.read("plan-" + st.key(plan_id) + ".json", {}) if plan_id else {}
  job_complexity = complexity or classification.get("complexity") or (previous or {}).get("complexity") or parent_task["complexity"]
  job_category = _job_category(category, classification, previous, parent_task, task_profile, workflow)
  if previous and workflow == "auto" and previous.get("workflow"):
    workflow = previous["workflow"]
  value = {"parent_polls": {"status": 0, "result": 0, "during_native_wait": 0},
           "execution_environment": execution, "runtime_image": image, "inference_state": "not_started",
           "worker_wait_supported": previous.get("worker_wait_supported", False) if previous else True,
           "worker_wait_checkpoint_supported": previous.get("worker_wait_checkpoint_supported", False) if previous else True,
           "delegate_version": runtime_image.VERSION, "required_files": required_files, "output_files": output_files,
           "progress_file": progress_file, "input_access": access, "permissions": resolved_permissions, "writable_roots": norm_roots,
           "workflow": workflow, "blind_context": blind_context, "review_gate": review_gate,
           **({"estimated_lines": estimated_lines} if estimated_lines is not None else {}),
           **({"blind_context_warning": blind_warning} if blind_warning else {}),
           "configured_role": copy.deepcopy(configured_role),
           "allow_commit": allow_commit, "commit_message": commit_message, "commit_paths": commit_paths,
           "worktree": previous.get("worktree") if previous else None, "complexity": job_complexity, "category": job_category[:80], "id": job_id, "session_id": session_id, "await_completion": await_completion, "agent": agent, "role": copy.deepcopy(role),
           "provider_name": provider_name, "provider": copy.deepcopy(provider), "model": model, "effort": effort,
           "task": task, "context": context, "acceptance": acceptance, "rationale": rationale,
           "selection": selection, "route_origin": route_origin, "review_of": review_of,
           "task_profile": task_profile, "task_assessment": assessment,
           "completion_mode": "notify" if notify else "wait",
           "escalate": escalate, "quality_escalation_from": last_attempt["id"] if last_attempt else None,
           "source_inputs_base": source_inputs_base, "snapshot_required_files": snapshot_required_files,
           "source_inputs": input_paths, "source_snapshot": previous.get("source_snapshot") if previous else None,
           "source_cwd": str(workdir), "cwd": previous["cwd"] if previous else str(workdir),
           "timeout_seconds": timeout_seconds, "runtime_control_version": 1, "runtime_revision": 0,
           "runtime_ack_expected": True, "created_at": time.time(), "status": "queued",
           "quota_before": quota_snapshot, "cancel_requested": False, "messages": [], "review": "pending",
           "task_id": parent_task["id"], "work_item": work_item, "plan_id": plan_id or None,
           "resume_job": resume_job, "thread_id": previous["thread_id"] if previous else None,
           "backend_config_dir": previous.get("backend_config_dir") if previous else None,
           "usage_before": usage_baseline}
  if provider["kind"] == "antigravity" and catalog_identity:
    value.update(agy_account_id=catalog_identity, account_alias=quota_snapshot["account_alias"])
  if auto_extend is not None:
    value["auto_extend"] = auto_extend
  if request_id is not None:
    value.update(request_id=request_id, request_signature=request_signature,
                 independent_review=independent and resolved_permissions == "read-only" and not launch)
  if launch:
    value.update(loop_id=launch["loop_id"], loop_cycle=launch["cycle"], loop_attempt=launch["attempt"], loop_launch_key=launch["key"])
  if managed:
    scheduler.enqueue_fields(value,scfg,wake_parent,restore_kind,automatic,one_shot)
  value["execution_host"] = execution_host()
  value["launcher_identity"] = identity(os.getpid())
  with st.locked():
    registration.recover_locked()
    state = st.session(session_id)
    authorize(state)
    if capacity_task and (parent_task["id"] != capacity_task or (not launch and state.get("active_task") != capacity_task)):
      raise ValueError("Parent task changed during capacity wait; replan in the current task")
    current_scheduler = scheduler.config()
    if scheduler.policy(current_scheduler) != managed or (managed and scfg["identity"] != current_scheduler["identity"]):
      raise ValueError("Scheduler mode changed during admission; retry the same request")
    if managed:
      scheduler.validate_head(value,state)
    active = active_slots_locked()
    if decision := optimizer.validate_locked(parent_task, value, plan_id):
      return decision
    limit = st.config()["max_concurrency"]
    if not managed and len(active) >= limit:
      return {"action": "wait_capacity", "limit": limit, "active_count": len(active), "task_id": parent_task["id"],
              "session_jobs": [jid for jid in active if jid in state["jobs"]], "retry_after_seconds": 10,
              "reason": "All slots are occupied. Retry the same submission after capacity frees."}
    if len(state["jobs"]) >= cfg["max_session_jobs"]:
      raise ValueError("Session job limit reached; change the limit explicitly to continue")
    if previous and any(st.job(j).get("thread_id") == previous["thread_id"] for j in active):
      raise ValueError("This backend thread already has an active job")
    if launch:
      persistent_tasks.validate_launch_locked(launch, value)
    registration.commit_locked(value)
  if managed:
    scheduler.wake(current_scheduler)
    return {**summary(st.job(job_id)), "dispatch_state":"created"}
  try:
    child = subprocess.Popen([sys.executable, str(Path(image["path"]) / "worker.py"), job_id],
                             env=st.worker_environment(),
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
  except OSError as exc:
    # Registration already succeeded. Return its coordinates even when the OS refused the worker.
    failed = st.update_job(job_id, status="failed", error=str(exc), finished_at=time.time(),
                           inference_state="not_started", failure_kind="infrastructure")
    return {**summary(failed), "dispatch_state": "created"}
  with st.locked():
    registered = st.job(job_id)
    registered.update(worker_pid=child.pid, worker_identity=registered.get("worker_identity") or identity(child.pid),
                      launcher_identity=None)
    st.write("job-" + job_id + ".json", registered)
  watch_child(child, job_id)
  return {**summary(st.job(job_id)), "dispatch_state": "created"}


def _compact_job_item(value: dict[str, Any]) -> dict[str, Any]:
  """Return high-signal job metadata for action=list when detail=False."""
  item = {
    k: value[k]
    for k in (
      "id", "session_id", "request_id", "task_id", "work_item", "review_of", "review_round_number", "route_origin", "status", "agent",
      "provider_name", "model", "effort", "permissions", "review", "subject_verdict",
      "collected_at", "created_at", "finished_at",
    )
    if k in value
  }
  if value.get("error"):
    item["error"] = str(value["error"])[:240]
  advice = at.recovery_advice(value)
  if advice is not None:
    item["recovery_advice"] = advice
  return item


def jobs(session_id: str, action: str = "list", job_id: str = "", message: str = "",
         wait_seconds: int = 0, verdict: str = "", evidence: str = "", detail: bool = False,
         timeout_seconds: int | None = None, extend_seconds: int | None = None,
         result_offset: int = 0, result_limit: int = result_delivery.DEFAULT_LIMIT,
         result_sha256: str = "", result_view: str = "auto", subject_verdict: str | None = None, subject_evidence: str = "",
         since: str = "", retain_days: int | None = None, pin: bool | None = None) -> Any:
  """List, inspect, interrupt, steer, or record parent verification of a task."""
  if since and (action != "status" or not isinstance(since, str) or not re.fullmatch(r"[0-9a-f]{20}", since)):
    raise ValueError("since must be a status_cursor from delegate_job status")
  if action != "verify" and (subject_verdict is not None or subject_evidence or not isinstance(subject_evidence, str)):
    raise ValueError("subject_verdict is only for verify and must be passed, needs-work, or blocked")
  state = st.session(session_id)
  if action == "list":
    items = []
    for jid in state["jobs"][-50:]:
      if st.read("job-" + st.key(jid) + ".json") is None:
        continue
      rec = reconcile(jid)
      items.append(summary(rec) if detail else _compact_job_item(rec))
    for jid, meta in list((state.get("adopted_jobs") or {}).items())[-50:]:
      raw_j = st.read("job-" + st.key(jid) + ".json")
      if not isinstance(raw_j, dict) or raw_j.get("session_id") != meta.get("origin_session_id"):
        continue
      rec = reconcile(jid)
      view = handoff.job_view_for_caller(rec, session_id)
      row = summary(view) if detail else _compact_job_item(view)
      row["adopted"] = True
      if meta.get("am_task_id"):
        row["am_task_id"] = meta["am_task_id"]
      items.append(row)
    return items
  if job_id.startswith("l"):
    resolved_id = state.get("lifecycle_heads", {}).get(job_id, "")
    if not resolved_id:
      for ajid, meta in (state.get("adopted_jobs") or {}).items():
        origin_state = st.read("session-" + st.key(str(meta.get("origin_session_id") or "")) + ".json") or {}
        if origin_state.get("lifecycle_heads", {}).get(job_id) == ajid:
          resolved_id = ajid
          break
    job_id = resolved_id
    if not job_id:raise ValueError("Unknown logical task in this session")
  raw_job = st.job(job_id)
  is_owner = raw_job["session_id"] == session_id
  adopted_meta = None if is_owner else handoff.is_adopted(session_id, raw_job)
  if not is_owner and not adopted_meta:
    raise ValueError("Job belongs to another session")
  if not is_owner:
    if action in {"detach", "archive", "retain"}:
      raise ValueError("Action requires the original session")
    if action in {"cancel", "runtime", "extend", "tell", "verify"} and not handoff.verify_live_adopt_epoch(session_id, raw_job):
      raise ValueError("Adopted job control requires an active current AM lease epoch")
  def _fenced_lock() -> tuple[Any, str | None]:
    if is_owner or not adopted_meta:
      return contextlib.nullcontext(), None
    locked_root = str(Path(str(adopted_meta["am_root"])).resolve())
    return handoff.am_store_lock(locked_root), locked_root
  value = reconcile(job_id)
  view = value if is_owner else handoff.job_view_for_caller(value, session_id)
  if is_owner and value["status"] == "orphaned" and action in {"status", "inspect", "result", "watch"}:
    value = reconcile(job_id, reap=True)
    view = value
  if action=="history":
    if not value.get("schedule"):raise ValueError("Only scheduler attempts have a logical history")
    logical=value["schedule"]["logical_id"]
    owner_state = state if is_owner else st.session(value["session_id"])
    ids=[i for i in owner_state.get("lifecycle_attempts",{}).get(logical,[job_id])
         if (st.read("job-"+st.key(i)+".json") or {}).get("session_id")==value["session_id"]]
    return {"logical_task_id":logical,"latest":owner_state.get("lifecycle_heads",{}).get(logical),"attempts":[
      {"attempt_id":v["id"],"attempt_number":v["schedule"]["attempt"],"parent_attempt":v["schedule"].get("parent_attempt"),
       "status":v["status"],"wake_mode":v["schedule"].get("wake_mode"),"retention_state":v.get("retention_state","hot")}
      for v in (st.job(i) for i in ids)]}
  if action=="retain":
    if retain_days is not None and (type(retain_days) is not int or not 1 <= retain_days <= 3650):
      raise ValueError("retain_days must be 1..3650")
    if (pin is not None and type(pin) is not bool) or (pin is None and retain_days is None):
      raise ValueError("Set pin or retain_days explicitly")
    with st.locked():
      value=st.job(job_id)
      if not value.get("schedule") or value.get("retention_state")=="tombstone":
        raise ValueError("Only a retained scheduler attempt can be pinned/extended")
      if pin is not None:value["lifecycle_pin"]=pin
      if retain_days:value["lifecycle_keep_until"]=max(value.get("lifecycle_keep_until",0),time.time()+retain_days*86400)
      st.write("job-"+job_id+".json",value)
    return {"id":job_id,"pin":value.get("lifecycle_pin",False),"keep_until":value.get("lifecycle_keep_until")}
  if value.get("retention_state") == "tombstone":
    return {"id":job_id,"session_id":session_id,"status":value["status"],"retention_state":"tombstone",
            "logical_task_id":value["schedule"]["logical_id"],"proof":value.get("lifecycle_evidence",{}),
            "reason":"Full report expired; this attempt cannot be resumed"}
  if action == "status":
    status = summary(view)
    dispatch_metrics.capture_poll(value)
    if is_owner and (followup := result_delivery.review_followup(value)):
      status["review_followup"] = followup
    return status
  if action == "watch":
    if not is_owner:
      return summary(view)
    return summary(st.update_job(job_id, completion_mode="notify"))
  if action == "inspect":
    return {**summary(view), "inspection": runtime.inspect(value)}
  if action in {"runtime", "extend"}:
    maximum = st.config()["max_timeout_seconds"]
    if type(wait_seconds) is not int or not 0 <= wait_seconds <= 50:
      raise ValueError("wait_seconds must be 0..50")
    if timeout_seconds is not None and extend_seconds is not None:
      raise ValueError("Choose timeout_seconds (total from start) OR extend_seconds (additional time)")
    if action == "extend" and extend_seconds is None:
      raise ValueError("action=extend requires positive integer extend_seconds")
    if extend_seconds is not None and (type(extend_seconds) is not int or extend_seconds <= 0):
      raise ValueError(f"extend_seconds must be a positive integer. Finite total range: 10..{maximum} seconds; 0 removes the total limit explicitly.")
    if timeout_seconds is not None:
      runtime.validate(timeout_seconds, maximum)
    if timeout_seconds is not None or extend_seconds is not None:
      lock_ctx, locked_root = _fenced_lock()
      with lock_ctx, st.locked():
        current = st.job(job_id)
        if not is_owner and not handoff.verify_live_adopt_epoch(session_id, current, expected_am_root=locked_root):
          raise ValueError("Adopted job control requires an active current AM lease epoch")
        if current.get("runtime_control_version") != 1:
          raise ValueError("Worker predates live runtime controls and cannot safely extend in place. "
            "Do not assume a record edit changes its running code; collect/resume only after it ends. "
            "For new jobs use the installed CLI/new session. " + f"Allowed totals: 0 or 10..{maximum} seconds.")
        if current["status"] not in {"scheduled", "queued", "running"} or current.get("cancel_requested") or current.get("execution_finished_at"):
          raise ValueError("Runtime changes require an active execution before cancellation/teardown begins; an interrupted backend cannot be revived by extending its timer")
        before = current["timeout_seconds"]
        if extend_seconds is not None:
          if before == 0:
            raise ValueError("Job already has timeout_seconds=0 (no total limit); no extension is needed")
          elapsed = math.ceil(max(0, time.time() - current["execution_started_at"])) if current.get("execution_started_at") else 0
          timeout_seconds = max(before, elapsed) + extend_seconds
          runtime.validate(timeout_seconds, maximum)
        current["timeout_seconds"] = timeout_seconds
        current["execution_deadline"] = (current["execution_started_at"] + timeout_seconds
          if current.get("execution_started_at") and timeout_seconds else None)
        current["runtime_revision"] = current.get("runtime_revision", 0) + 1
        current["runtime_changed_at"] = time.time()
        current["runtime_change"] = {"previous_timeout_seconds": before, "timeout_seconds": timeout_seconds,
          "operation": "extend" if extend_seconds is not None else "set_total", "extend_seconds": extend_seconds}
        st.write("job-" + st.key(job_id) + ".json", current)
      value = current
    requested_revision = value.get("runtime_revision", 0)
    if wait_seconds and (value.get("runtime_ack_expected") or value.get("runtime_ack_version") == 1):
      until = time.monotonic() + wait_seconds
      while time.monotonic() < until:
        applied = value.get("runtime_applied_revision")
        if (value.get("runtime_revision", 0) != requested_revision or value["status"] not in {"queued", "running"}
            or (applied is not None and applied >= requested_revision
                and value.get("runtime_applied_timeout_seconds") == value["timeout_seconds"])):
          break
        time.sleep(min(0.25, max(0, until-time.monotonic())))
        value = st.job(job_id)
    result = summary(value if is_owner else handoff.job_view_for_caller(value, session_id))
    result["runtime"]["allowed_timeout_seconds"] = runtime.bounds(maximum)
    result["runtime"]["last_change"] = value.get("runtime_change")
    result["runtime"]["request_superseded"] = value.get("runtime_revision", 0) != requested_revision
    return result
  if action == "detach":
    return summary(st.update_job(job_id, await_completion=False))
  if action == "archive":
    thread_cleanup.archive(job_id)
    return result_delivery.receipt(st.job(job_id))
  if action == "result":
    if result_view not in {"auto", "page", "summary", "file", "trace"}:
      raise ValueError("result_view must be auto/page/summary/file/trace; page explicitly rereads text, file exports the whole report")
    result_delivery.validate(result_offset, result_limit, result_sha256)
    if result_view in {"file", "trace", "summary"} and (result_offset or result_sha256):
      raise ValueError("Use page for result paging; omit offset and digest on other views")
    if type(wait_seconds) is not int or not 0 <= wait_seconds <= 50:
      raise ValueError("wait_seconds must be 0..50")
    deadline = time.monotonic() + wait_seconds
    while value["status"] in ACTIVE and value["status"] != "orphaned" and time.monotonic() < deadline:
      time.sleep(min(1, max(0, deadline - time.monotonic())))
      value = reconcile(job_id)
    anti_polling = False
    if value["status"] in ACTIVE - {"orphaned"} and wait_seconds:
      with st.locked():
        value = st.job(job_id)
        if value["status"] in ACTIVE - {"orphaned"}:
          if is_owner:
            value["wait_count"] = value.get("wait_count", 0) + 1
            st.write("job-" + st.key(job_id) + ".json", value)
          anti_polling = True
    dispatch_metrics.capture_poll(value)
    view = value if is_owner else handoff.job_view_for_caller(value, session_id)
    if anti_polling and not is_owner:
      view["wait_count"] = 1
    def _with_wait_hint(payload: dict[str, Any]) -> dict[str, Any]:
      if anti_polling:
        notice = payload.get("completion") or completion.describe(view)
        if not notice["watcher_active"]:
          payload["anti_polling_notice"] = (
            f"Still running. Run `{notice['wait_command']}` once in host background using completion.wait_stdin."
          )
          payload.setdefault("completion", notice)
      return payload
    if result_view == "auto" and not detail and not result_offset and not result_sha256 and value["status"] in ACTIVE - {"orphaned"}:
      active = result_delivery.job_head(summary(view))
      return _with_wait_hint({**active, "result_view": "status", "result_text_included": False,
                              "result_delivery_complete": False})
    if result_view == "file":
      if value["status"] in ACTIVE - {"orphaned"}:
        return _with_wait_hint(result_delivery.receipt(view))
      return result_delivery.artifact(session_id, job_id)
    digest, ranges, complete = result_delivery.proof(view)
    if result_view == "summary":
      return _with_wait_hint(result_delivery.report_preview(view))
    if result_view == "trace":
      return _with_wait_hint(result_delivery.trace_receipt(view))
    if result_view == "auto" and not result_offset and not result_sha256 and ranges:
      return result_delivery.receipt(view, unchanged=True)
    if result_view == "auto" and not detail and not result_offset and not result_sha256 and value["status"] == "completed":
      if brief := result_delivery.report_brief(value.get("result") or ""):
        return result_delivery.deliver_brief(view, brief)
    result = summary(view, result=True)
    if not detail:
      usage = accounting.job_usage(value)
      result["observed_tokens"] = accounting.totals([usage]) if usage else None
      for field in (
        "usage", "usage_delta", "model_usage", "rationale", "acceptance", "messages",
        "task_assessment", "task_profile", "selection", "execution_environment",
        "input_access", "runtime_image", "workspace_setup", "source_snapshot",
      ):
        result.pop(field, None)
    return _with_wait_hint(result_delivery.page(view, result, result_offset, result_limit, result_sha256))
  if action == "cancel":
    lock_ctx, locked_root = _fenced_lock()
    with lock_ctx:
      need_orphan_cancel = False
      with st.locked():
        current = st.job(job_id)
        if not is_owner and not handoff.verify_live_adopt_epoch(session_id, current, expected_am_root=locked_root):
          raise ValueError("Adopted job control requires an active current AM lease epoch")
        if current.get("phase") == "waiting_capacity" and current["status"] == "scheduled":
          scheduler.settle_locked(current, "cancelled", "Cancelled by parent before admission")
          return summary(current if is_owner else handoff.job_view_for_caller(current, session_id))
        if current["status"] == "orphaned":
          need_orphan_cancel = True
        elif current["status"] not in ACTIVE:
          return summary(current if is_owner else handoff.job_view_for_caller(current, session_id))
        else:
          current["cancel_requested"] = True
          st.write("job-" + st.key(job_id) + ".json", current)
          return summary(current if is_owner else handoff.job_view_for_caller(current, session_id))
      if need_orphan_cancel:
        cancelled = cancel_orphan(job_id)
        return summary(cancelled if is_owner else handoff.job_view_for_caller(cancelled, session_id))
  if action == "tell":
    if not message.strip() or len(message) > 20000:
      raise ValueError("Message must contain 1..20000 characters")
    if value["provider"]["kind"] != "codex":
      raise ValueError("This backend cannot steer live; collect the result then resume with the instruction")
    lock_ctx, locked_root = _fenced_lock()
    with lock_ctx, st.locked():
      value = st.job(job_id)
      if not is_owner and not handoff.verify_live_adopt_epoch(session_id, value, expected_am_root=locked_root):
        raise ValueError("Adopted job control requires an active current AM lease epoch")
      if value["status"] not in ACTIVE:
        raise ValueError("Job ended; use delegate_run with resume_job")
      value["messages"].append({"text": message, "status": "queued", "created_at": time.time()})
      st.write("job-" + st.key(job_id) + ".json", value)
    return summary(value if is_owner else handoff.job_view_for_caller(value, session_id))
  if action == "verify":
    err_target = value if is_owner else view
    if not isinstance(subject_evidence, str) or (subject_evidence and subject_verdict is None):
      raise at.VerificationError(err_target, "subject_evidence", "subject_evidence requires an explicit subject_verdict")
    if subject_verdict is not None and subject_verdict not in at.SUBJECT_VERDICTS:
      raise at.VerificationError(err_target, "subject_verdict", "choose passed, needs-work, or blocked for the reviewed subject")
    if value["status"] in ACTIVE:
      raise at.VerificationError(err_target, "status", f"job is {value['status']}; wait for a terminal result", action="status")
    if verdict not in at.REPORT_VERDICTS:
      raise at.VerificationError(err_target, "verdict", "choose accepted, needs-work, or blocked for the delivered report")
    if not isinstance(evidence, str) or not evidence.strip():
      raise at.VerificationError(err_target, "evidence", "give concrete evidence from the job or your checks")
    lock_ctx, locked_root = _fenced_lock()
    with lock_ctx, st.locked():
      value = st.job(job_id)
      if not is_owner and not handoff.verify_live_adopt_epoch(session_id, value, expected_am_root=locked_root):
        raise ValueError("Adopted job control requires an active current AM lease epoch")
      if (verdict == "accepted" or subject_verdict == "passed") and (
          value["status"] != "completed" or value.get("error")):
        field = "verdict" if verdict == "accepted" else "subject_verdict"
        raise at.VerificationError(value if is_owner else handoff.job_view_for_caller(value, session_id),
                                   field, "Only successfully completed jobs can supply an accepted report or passing subject")
      if subject_verdict is not None:
        value["subject_evidence"] = (subject_evidence.strip() or evidence)[:4000]
      elif value.get("subject_verdict") and "subject_evidence" not in value:
        value["subject_evidence"] = str(value.get("review_evidence") or "")[:4000]
      value.update(review=verdict, review_evidence=evidence,
                   subject_verdict=subject_verdict if subject_verdict is not None else value.get("subject_verdict"))
      st.write("job-" + st.key(job_id) + ".json", value)
      if value.get("task_id"):
        ledger = st.read("task-" + st.key(value["task_id"]) + ".json", {})
        if ledger.get("status") == "closed" and ledger.get("session_id") == value["session_id"] and job_id in ledger.get("jobs", []):
          accounting.calibrate_locked(ledger)
    return result_delivery.receipt(value if is_owner else handoff.job_view_for_caller(value, session_id))
  raise ValueError("Unknown job action")
