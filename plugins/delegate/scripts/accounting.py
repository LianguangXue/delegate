"""Task-level observed usage; bounded transcript reads and no prompt persistence."""
from pathlib import Path
from typing import Any
import json
import os
import statistics
import time
import uuid

import storage as st
from lifecycle import ACTIVE
import attempts as at
import hosts

FIELDS = ("uncached_input", "cached_input", "cache_write", "output")
READ_LIMIT = 2 * 1024 * 1024


def normalize(raw: dict[str, Any] | None, kind: str = "claude") -> dict[str, int] | None:
  """Normalize counters without counting cached/reasoning subsets twice."""
  if not isinstance(raw, dict):
    return None
  if kind == "codex":
    if not all(k in raw for k in ("inputTokens", "outputTokens")):
      return None
    values = [raw["inputTokens"] - raw.get("cachedInputTokens", 0) - raw.get("cacheWriteInputTokens", 0),
              raw.get("cachedInputTokens", 0), raw.get("cacheWriteInputTokens", 0), raw["outputTokens"]]
  else:
    if not all(k in raw for k in ("input_tokens", "output_tokens")):
      return None
    values = [raw["input_tokens"], raw.get("cache_read_input_tokens", 0),
              raw.get("cache_creation_input_tokens", 0), raw["output_tokens"]]
  if any(type(n) is not int or n < 0 for n in values):
    return None
  return dict(zip(FIELDS, values))


def totals(rows: list[dict[str, int]]) -> dict[str, int]:
  """Report raw token volume separately from a cache-excluding proxy, never as money."""
  result = {key: sum(row.get(key, 0) for row in rows) for key in FIELDS}
  result["processed_tokens"] = sum(result.values())
  result["uncached_plus_output_tokens"] = result["uncached_input"] + result["cache_write"] + result["output"]
  return result


def load(task_id: str) -> dict[str, Any]:
  """Read one known task record."""
  task = st.read("task-" + st.key(task_id) + ".json")
  if task is None:
    raise ValueError("Unknown task")
  return task


def save(task: dict[str, Any]) -> None:
  """Persist only accounting metadata, never copied transcript bodies."""
  st.write("task-" + st.key(task["id"]) + ".json", task)


def begin(session_id: str, label: str = "Current user task", category: str = "general",
          complexity: str = "standard", case_key: str = "", arm: str = "optimized",
          token_budget: int = 0, max_attempts: int = 3, activate: bool = True) -> dict[str, Any]:
  """Start a root task; explicit baseline measurement does not enable delegation."""
  if complexity not in {"trivial", "simple", "standard", "complex"} or arm not in {"baseline", "optimized"}:
    raise ValueError("Invalid task complexity or comparison arm")
  if type(token_budget) is not int or token_budget < 0 or type(max_attempts) is not int or not 1 <= max_attempts <= 10:
    raise ValueError("Invalid task budget or attempt limit")
  if len(label) > 300 or len(category) > 80 or len(case_key) > 200:
    raise ValueError("Use compact task labels and case keys")
  with st.locked():
    state = st.session(session_id)
    if activate and state.get("active_task"):
      return load(state["active_task"])
    context = st.read("meter-" + st.key(session_id) + ".json", {})
    task = {"id": "t" + uuid.uuid4().hex[:16], "session_id": session_id, "label": label,
            "category": category, "complexity": complexity, "case_key": case_key, "arm": arm,
            "created_at": time.time(), "status": "open", "verdict": "unrated", "evidence": "",
            "token_budget": token_budget, "max_attempts": max_attempts, "jobs": [], "requests": {},
            "native": {}, "issues": [], "transcript_path": context.get("path"),
            "offset": context.get("turn_start", context.get("offset", 0)), "parent_observed": False,
            "detached_controller": not activate}
    if not activate:
      task.update(transcript_path=None, offset=0)
    task.update(parent_complete=False, unmetered_messages={}, source_identity={})
    if not task["transcript_path"]:
      task["issues"].append("parent transcript unavailable")
    save(task)
    if activate:
      state["active_task"] = task["id"]
      st.save_session(session_id, state)
    index = st.read("task-index.json", [])
    st.write("task-index.json", (index + [task["id"]])[-1000:])
    return task


def scan(task: dict[str, Any], path: str, source: str, offset: int = 0,
         max_bytes: int = READ_LIMIT, end_offset: int | None = None) -> tuple[int, bool]:
  """Read one bounded transcript suffix, retaining only IDs, models and token counters."""
  consumed = 0
  complete = False
  try:
    with Path(path).open("rb") as stream:
      info = os.fstat(stream.fileno())
      identity = [info.st_dev, info.st_ino]
      previous_identity = task.setdefault("source_identity", {}).get(source)
      if previous_identity and previous_identity != identity:
        task["issues"].append(source + " transcript replaced")
        return offset, False
      task["source_identity"][source] = identity
      size = stream.seek(0, 2)
      if end_offset is not None and size < end_offset:
        task["issues"].append(source + " frozen transcript tail was truncated")
        return offset, False
      if size < offset:
        task["issues"].append(source + " transcript truncated/rotated")
        return offset, False
      stream.seek(offset)
      end = min(size, end_offset) if end_offset is not None else size
      while consumed < max_bytes and offset < end:
        start = stream.tell()
        line = stream.readline(min(1024 * 1024, max_bytes - consumed, end - offset))
        if not line:
          complete = True
          break
        consumed += len(line)
        if not line.endswith(b"\n"):
          stream.seek(start)
          task["issues"].append(source + " transcript read bound or partial line")
          break
        offset = stream.tell()
        try:
          event = json.loads(line)
        except ValueError:
          task["issues"].append(source + " invalid transcript JSON")
          continue
        if not isinstance(event, dict):
          task["issues"].append(source + " invalid transcript event")
          continue
        if event.get("type") != "assistant" or (source == "parent" and event.get("isSidechain")):
          continue
        message = event.get("message", {})
        if not isinstance(message, dict):
          task["issues"].append(source + " invalid assistant message")
          continue
        message_id = message.get("id") or event.get("request_id") or event.get("requestId")
        raw = normalize(message.get("usage"))
        if not raw:
          if message_id and message.get("model") != "<synthetic>":
            task.setdefault("unmetered_messages", {})[source + ":" + message_id] = True
          continue
        if not message_id:
          task["issues"].append(source + " usage without deduplication ID")
          continue
        key = source + ":" + message_id
        task.setdefault("unmetered_messages", {}).pop(key, None)
        old = task["requests"].get(key, {})
        # Streaming fragments may repeat input usage and grow output usage.
        task["requests"][key] = {"source": source, "model": message.get("model", "unknown"),
          "usage": {k: max(raw[k], old.get("usage", {}).get(k, 0)) for k in FIELDS}}
        if source == "parent":
          task["parent_observed"] = True
      complete = offset >= end
  except OSError:
    task["issues"].append(source + " transcript unreadable")
  if complete:
    task["issues"] = [i for i in task["issues"] if i not in {
      source + " transcript read bound or partial line", source + " transcript unreadable"}]
  task["issues"] = list(dict.fromkeys(task["issues"]))
  return offset, complete


def native_stopped(child: dict[str, Any]) -> bool:
  """Separate observed execution completion from usage-file completeness, including legacy Stop records."""
  if child.get("execution_state") is not None:
    return child["execution_state"] == "stopped"
  # Prior versions only wrote path on SubagentStop (including path=None).
  return "path" in child or child.get("complete") is True


def native_details(task: dict[str, Any]) -> list[dict[str, Any]]:
  """Expose blockers and honest measurement coverage without copying native transcripts."""
  return [{"agent_id": aid, "execution_state": "stopped" if native_stopped(child) else "unconfirmed",
    "completion_source": child.get("completion_source") or ("legacy-stop-record" if native_stopped(child) else "awaiting-stop"),
    "usage_status": "complete" if child.get("complete") and child.get("observed") else "partial" if child.get("observed") else "unknown",
    "transcript_path": child.get("path"), "usage_complete": bool(child.get("complete") and child.get("observed")),
    "recovery": "Execution ended; missing usage stays unknown and does not block finish" if native_stopped(child) else
      "Confirm the native agent finished using host evidence, then call delegate_task resolve-native with this agent_id as native_agent_id and evidence"}
    for aid, child in task["native"].items()]


def collect(task: dict[str, Any]) -> None:
  """Update an open task from known transcript paths only."""
  if task.get("transcript_path") and (task["status"] != "closed" or not task.get("parent_complete")):
    task["offset"], task["parent_complete"] = scan(task, task["transcript_path"], "parent", task["offset"],
                                                 end_offset=task.get("end_offset"))
  for agent_id, child in task["native"].items():
    if child.get("path") and not child.get("complete"):
      child["offset"], child["complete"] = scan(task, child["path"], "native:" + agent_id,
                                               child.get("offset", 0))
      child["observed"] = any(r["source"] == "native:" + agent_id for r in task["requests"].values())


def hook(payload: dict[str, Any]) -> None:
  """Meter opt-in tasks and observe final responses without blocking Stop or spawning inference."""
  sid, event = payload.get("session_id"), payload.get("hook_event_name")
  if not sid:
    return
  if payload.get("agent_id") and event not in {"SubagentStart", "SubagentStop"}:
    return
  state = st.session(sid)
  path = payload.get("transcript_path")
  if event in {"SessionStart", "UserPromptSubmit"} and path:
    try:
      size = Path(path).stat().st_size
    except OSError:
      size = 0
    st.write("meter-" + st.key(sid) + ".json", {"path": path, "turn_start": size, "offset": size})
  if not state.get("active_task") and state["mode"] == "auto" and event in {"UserPromptSubmit", "PostToolUse"}:
    begin(sid)
    state = st.session(sid)
  task_id = state.get("active_task")
  if not task_id:
    return
  with st.locked():
    task = load(task_id)
    if not task.get("transcript_path") and path:
      task["transcript_path"] = path
      task["offset"] = st.read("meter-" + sid + ".json", {}).get("turn_start", 0)
      task["issues"] = [i for i in task["issues"] if i != "parent transcript unavailable"]
    if event == "SubagentStart" and payload.get("agent_id"):
      task["native"].setdefault(payload["agent_id"], {}).update(
        execution_state="running", complete=False, started_at=time.time(), completion_source="SubagentStart")
    if event == "SubagentStop" and payload.get("agent_id"):
      task["native"].setdefault(payload["agent_id"], {}).update(path=payload.get("agent_transcript_path"),
        execution_state="stopped", stopped_at=time.time(), completion_source="SubagentStop")
    collect(task)
    if event == "StopFailure":
      task["issues"].append("parent API failure; unreported partial usage may be missing")
    if event in {"Stop", "StopFailure"}:
      live = (any(st.job(j).get("await_completion", True)
                  and (not st.job(j).get("collected_at") or st.job(j)["status"] in ACTIVE - {"orphaned"})
                  for j in task["jobs"])
              or any(not native_stopped(child) for child in task["native"].values()))
      if not live:
        if task.get("transcript_path"):
          try:
            task["end_offset"] = Path(task["transcript_path"]).stat().st_size
          except OSError:
            task["issues"].append("parent transcript unreadable at close")
          task["parent_complete"] = task.get("parent_complete", False) and task["offset"] == task.get("end_offset")
        task.update(status="closed", finished_at=time.time())
        if event == "StopFailure":
          task["verdict"] = "failed"
        state = st.session(sid)
        if state.get("active_task") == task_id:
          state.pop("active_task", None)
          st.save_session(sid, state)
    save(task)
    calibrate_locked(task)


def job_usage(job: dict[str, Any]) -> dict[str, int] | None:
  """Use per-turn Codex deltas and per-invocation Claude totals, including failed attempts."""
  if not at.model_attempted(job):
    return {field: 0 for field in FIELDS}
  if job["provider"]["kind"] == "codex":
    return normalize(job.get("usage_delta"), "codex")
  return normalize(job.get("usage"))


def report(task: dict[str, Any]) -> dict[str, Any]:
  """Aggregate parent, native and delegated work with explicit completeness boundaries."""
  groups: dict[str, list] = {}
  issues = list(task["issues"])
  for request in task["requests"].values():
    name = "claude:" + request["model"]
    groups.setdefault(name, []).append(request["usage"])
  children = []
  for job_id in task["jobs"]:
    job = st.job(job_id)
    usage = job_usage(job)
    if usage is None:
      issues.append("missing usage for " + job_id)
    else:
      groups.setdefault(job["provider_name"] + ":" + job["model"], []).append(usage)
    children.append({"id": job_id, "status": job["status"], "review": job.get("review"),
                     "routing_objective": (job.get("selection") or {}).get("objective"),
                     "subject_verdict": job.get("subject_verdict"), "subject_evidence": str(job.get("subject_evidence") or "")[:1000],
                     "work_item": job.get("work_item", "main"), "model": job["model"], "effort": job["effort"],
                     "complexity": job.get("complexity", task["complexity"]),
                     "category": job.get("category", task["category"]), **at.describe(job)})
  if not task["parent_observed"]:
    issues.append("parent usage not observed")
  if not task.get("parent_complete"):
    issues.append("parent transcript not completely metered")
  if task.get("unmetered_messages"):
    issues.append("assistant messages with missing usage")
  if any(not native_stopped(child) for child in task["native"].values()):
    issues.append("native execution completion unconfirmed")
  if any(not child.get("complete") for child in task["native"].values()):
    issues.append("native subagent usage incomplete")
  if any(not child.get("observed") for child in task["native"].values()):
    issues.append("native subagent usage not observed")
  if any(child["status"] in ACTIVE for child in children):
    issues.append("jobs still active")
  if task.get("persistent_task_ids"):
    issues.append("persistent worker tasks are separately reported; this is not complete whole-goal accounting")
  by_model = {name: totals(rows) for name, rows in groups.items()}
  parent = totals([r["usage"] for r in task["requests"].values() if r["source"] == "parent"])
  native_parent = (
    st.session(task["session_id"]).get("host_kind") in hosts.NATIVE_HOSTS
    or task.get("detached_controller")
  )
  if native_parent:
    parent = None
  return {k: task[k] for k in ("id", "session_id", "label", "category", "complexity", "case_key", "arm",
                               "status", "verdict", "evidence", "token_budget", "max_attempts")} | {
    "parent": parent, "parent_metering": "unavailable" if native_parent else "transcript",
    "total_scope": "persistent worker usage; parent coordination separately reported" if task.get("detached_controller") else
      "observed parent/direct-worker usage; persistent_task_ids separately reported" if task.get("persistent_task_ids") else
      "observed worker usage; native parent excluded" if native_parent else "observed parent and worker usage",
    "by_provider_model": by_model, "native_agents": native_details(task),
    "persistent_task_ids": task.get("persistent_task_ids", []),
    "total": totals([r for rows in groups.values() for r in rows]), "jobs": children,
    "elapsed_seconds": round(task.get("finished_at", time.time()) - task["created_at"], 3),
    "measurement_complete": not issues and task["status"] == "closed", "issues": sorted(set(issues)),
    "final_response_pending": task["status"] != "closed",
    "parent_final_response_metered": not task.get("final_response_unmetered", False) and task["status"] == "closed" and task.get("parent_complete", False),
    "units": "observed tokens; cache subsets separate; not billed dollars or equivalent quota credits",
    "record_path": str(st.root() / ("task-" + task["id"] + ".json"))}


def calibrate_locked(task: dict[str, Any]) -> None:
  """Maintain a compact sample index at task close, avoiding history scans during routing."""
  if task["status"] != "closed":
    return
  result = report(task)
  rows = []
  for job_id in task["jobs"]:
    job = st.job(job_id)
    usage = job_usage(job)
    model_attempted = at.model_attempted(job)
    failed = job["status"] in {"failed", "timed_out", "cancelled"}
    ambiguous = not failed and at.ambiguous_review(job)
    accepted = model_attempted and job["status"] == "completed" and not job.get("error") and job.get("review") == "accepted"
    quality_known = model_attempted and (accepted or failed or (
      not ambiguous and job.get("review") in {"needs-work", "blocked"}))
    communication = st.read("delivery-" + st.key(job_id) + ".json", {}).get("parent_communication", {})
    rows.append({"agent": job["agent"], "model": job["model"], "effort": job["effort"],
                 "parent_calls": (communication.get("through_delivery") or {}).get("calls"),
                 "category": job.get("category", task["category"]), "complexity": job.get("complexity", task["complexity"]),
                 "tokens": totals([usage])["processed_tokens"] if usage else None,
                 "accepted": accepted, "quality_known": quality_known, "model_attempted": model_attempted,
                 "review_ambiguous": ambiguous})
  history = st.read("optimization-samples.json", {})
  model_attempts = sum(row["model_attempted"] for row in rows)
  history[task["id"]] = {"parent_host": st.session(task["session_id"]).get("host_kind", "claude"), "category": task["category"], "complexity": task["complexity"], "rows": rows,
    "parent_share": result["parent"]["processed_tokens"] / model_attempts
      if result["measurement_complete"] and result["parent"] is not None and model_attempts else None,
    "main_models": sorted({r["model"] for r in task["requests"].values() if r["source"] == "parent"}),
    "measurement_complete": result["measurement_complete"],
    "total": result["total"]["processed_tokens"], "arm": task["arm"], "verdict": task["verdict"]}
  st.write("optimization-samples.json", dict(list(history.items())[-500:]))


def task_tool(session_id: str, action: str = "report", task_id: str = "", label: str | None = None,
              category: str | None = None, complexity: str | None = None, case_key: str | None = None,
              arm: str | None = None, token_budget: int = 0, max_attempts: int = 3,
              verdict: str = "", evidence: str = "", accepted_jobs: list[str] | None = None,
              reference_task_id: str = "", native_agent_id: str = "") -> Any:
  """Begin/update/finish/report tasks, or compare accepted complete matched cases."""
  if action == "begin":
    return report(begin(session_id, label if label is not None else "Current user task",
      category if category is not None else "general", complexity if complexity is not None else "standard",
      case_key if case_key is not None else "", arm if arm is not None else "optimized", token_budget, max_attempts))
  if action == "compare":
    return compare(case_key or "", reference_task_id)
  state = st.session(session_id)
  if action == "list":
    return [{k: load(t)[k] for k in ("id", "label", "status", "verdict")} for t in st.read("task-index.json", [])[-100:]
            if load(t)["session_id"] == session_id]
  task_id = task_id or state.get("active_task", "")
  if not task_id:
    raise ValueError("No active task; specify task_id or begin one")
  with st.locked():
    state = st.session(session_id)
    task = load(task_id)
    if task["session_id"] != session_id:
      raise ValueError("Task belongs to another session")
    collect(task)
    if action == "update":
      classification = {k: v for k, v in dict(label=label, category=category, complexity=complexity,
        case_key=case_key, arm=arm).items() if v is not None}
      if (task["jobs"] or task["status"] != "open") and any(task[k] != v for k, v in classification.items()):
        raise ValueError("Task classification is frozen after dispatch; use accepted_jobs and evidence to record reviews")
      if (complexity is not None and complexity not in {"trivial", "simple", "standard", "complex"}
          or arm is not None and arm not in {"baseline", "optimized"}):
        raise ValueError("Invalid task classification")
      for field, limit in (("label", 300), ("category", 80), ("case_key", 200)):
        if field in classification:
          classification[field] = classification[field][:limit]
    elif action == "finish":
      if verdict not in {"accepted", "needs-work", "blocked"} or not evidence.strip():
        raise ValueError("Finish requires a verdict and actual validation evidence")
      if any(st.job(j)["status"] in ACTIVE for j in task["jobs"]):
        raise ValueError("Collect all task jobs before finishing")
      pending = [aid for aid, child in task["native"].items() if not native_stopped(child)]
      if pending:
        raise ValueError("Native execution completion unconfirmed: " + ", ".join(pending) +
          ". Use delegate_task report for details; after confirming terminal host evidence use resolve-native with native_agent_id and evidence. Missing usage alone does not block finish.")
      incomplete_native = any(not child.get("complete") or not child.get("observed") for child in task["native"].values())
      if incomplete_native:
        missing = [jid for jid in task["jobs"] if st.job(jid).get("await_completion", True)
          and not st.job(jid).get("collected_at")]
        if missing:
          raise ValueError("Required task results remain uncollected: " + ", ".join(missing) +
            ". Collect complete result pages or export the full report before finishing; acceptance is not collection.")
    elif action == "resolve-native":
      if native_agent_id not in task["native"] or not evidence.strip():
        raise ValueError("resolve-native requires an existing native_agent_id and concrete terminal execution evidence")
      if accepted_jobs is not None:
        raise ValueError("resolve-native does not accept plugin jobs")
      task["native"][native_agent_id].update(execution_state="stopped", completion_resolved_at=time.time(),
        completion_source="parent-confirmed", execution_evidence=evidence[:4000])
    elif action != "report":
      raise ValueError("Unknown task action")
    if accepted_jobs is not None:
      if action not in {"update", "finish"}:
        raise ValueError("accepted_jobs is supported by update and finish")
      if not isinstance(accepted_jobs, list) or any(not isinstance(j, str) for j in accepted_jobs):
        raise ValueError("accepted_jobs must be a list of job IDs")
      if accepted_jobs and not evidence.strip():
        raise ValueError("Accepting jobs requires actual validation evidence")
      jobs = []
      for job_id in dict.fromkeys(accepted_jobs):
        if job_id not in task["jobs"]:
          raise ValueError("Accepted job is outside this task")
        job = st.job(job_id)
        if job["session_id"] != session_id or job.get("task_id") != task_id:
          raise ValueError("Accepted job belongs to another session or task")
        if job["status"] != "completed" or job.get("error"):
          raise ValueError("Only successfully completed jobs can be accepted")
        jobs.append(job)
      for job in jobs:
        if job.get("review") != "accepted" or not job.get("review_evidence"):
          job.update(review="accepted", review_evidence=evidence[:4000])
          st.write("job-" + job["id"] + ".json", job)
    if action == "update":
      task.update(classification)
    elif action == "finish":
      task.update(verdict=verdict, evidence=evidence[:4000])
      if task["status"] != "closed":
        if state.get("host_kind") in hosts.NATIVE_HOSTS or incomplete_native:
          task.update(status="closed", finished_at=time.time())
          if incomplete_native and state.get("host_kind", "claude") == "claude":
            # Old loaded hooks still gate on complete. Close here without falsifying usage,
            # and freeze the parent boundary so later turns cannot be attributed to this task.
            task["final_response_unmetered"] = True
            task["issues"].append("Closed with incomplete native usage; parent final response not metered")
            if task.get("transcript_path"):
              try:
                boundary = Path(task["transcript_path"]).stat().st_size
                task["end_offset"] = boundary
                meter = st.read("meter-" + st.key(session_id) + ".json", {})
                if state.get("active_task") == task["id"] and meter.get("path") == task["transcript_path"]:
                  meter.update(turn_start=boundary, offset=boundary)
                  st.write("meter-" + st.key(session_id) + ".json", meter)
              except OSError:
                task["issues"].append("Parent close boundary unavailable")
                task["end_offset"] = task.get("offset", 0)
          else:
            task["issues"].append("Native parent usage/final response not metered by this adapter")
          if state.get("active_task") == task["id"]:
            state.pop("active_task", None)
            st.save_session(session_id, state)
        else:
          task["status"] = "closing"  # Stop hook includes the parent's final response.
    save(task)
    calibrate_locked(task)
  result = report(task)
  if action in {"report", "finish"}:
    observed = {}
    for jid in task["jobs"]:
      counts = st.read("delivery-" + st.key(jid) + ".json", {}).get("parent_communication")
      if counts:
        observed[jid] = counts
    result["current_optimization_objective"] = st.config()["routing"]["objective"]
    result["parent_communication"] = {
      "observed_jobs": len(observed), "total_jobs": len(task["jobs"]),
      "calls": sum(row["calls"] for row in observed.values()),
      "utf8_bytes": sum(row["utf8_bytes"] for row in observed.values()), "by_job": observed,
      "scope": "Observed successful job-specific MCP/CLI payloads; bytes exclude transport framing. "
               "Missing observations are unknown. through_delivery ends at first observed complete delivery."}
  return result


def compare(case_key: str, reference_task_id: str = "") -> dict[str, Any]:
  """Compare only declared matching frozen cases with acceptance and complete measurements."""
  if not case_key:
    raise ValueError("A shared frozen case_key is required")
  arms: dict[str, list] = {"baseline": [], "optimized": []}
  if reference_task_id:
    reference = report(load(reference_task_id))
    if reference["case_key"] != case_key or not reference["measurement_complete"] or reference["verdict"] != "accepted":
      raise ValueError("Reference task must be a complete accepted run of the same frozen case")
  excluded = []
  for task_id in st.read("task-index.json", [])[-200:]:
    task = load(task_id)
    if task["case_key"] != case_key:
      continue
    result = report(task)
    if not result["measurement_complete"] or result["verdict"] != "accepted":
      excluded.append(task_id)
    else:
      arm = ("baseline" if task_id == reference_task_id else "optimized") if reference_task_id else task["arm"]
      arms[arm].append(result)
  summary = {name: {"n": len(rows), "task_ids": [r["id"] for r in rows],
    "median_processed_tokens": statistics.median(r["total"]["processed_tokens"] for r in rows) if rows else None,
    "median_uncached_plus_output_tokens": statistics.median(r["total"]["uncached_plus_output_tokens"] for r in rows) if rows else None,
    "median_parent_tokens": statistics.median(r["parent"]["processed_tokens"] for r in rows) if rows and all(r["parent"] is not None for r in rows) else None}
    for name, rows in arms.items()}
  base, opt = summary["baseline"]["median_processed_tokens"], summary["optimized"]["median_processed_tokens"]
  fresh_base, fresh_opt = (summary[arm]["median_uncached_plus_output_tokens"] for arm in ("baseline", "optimized"))
  consistent = len({(r["category"], r["complexity"]) for rows in arms.values() for r in rows}) <= 1
  parent_base, parent_opt = (summary[arm]["median_parent_tokens"] for arm in ("baseline", "optimized"))
  objective = st.config()["routing"]["objective"]
  return {"case_key": case_key, "reference_task_id": reference_task_id or None,
          "evaluation_objective": objective, "primary_metric": "median_parent_tokens" if objective == "parent-work" else "median_processed_tokens",
          "parent_token_reduction_percent": round(100 * (parent_base - parent_opt) / parent_base, 2)
            if consistent and parent_base and parent_opt is not None else None,
          "arms": summary, "excluded_incomplete_or_unaccepted": excluded,
          "consistent_classification": consistent,
          "total_token_reduction_percent": round(100 * (base - opt) / base, 2) if consistent and base and opt is not None else None,
          "uncached_proxy_reduction_percent": round(100 * (fresh_base - fresh_opt) / fresh_base, 2)
            if consistent and fresh_base and fresh_opt is not None else None,
          "billed_or_quota_savings": "unknown; cache mix and provider charging differ",
          "evidence": "matched-case observations, not a general savings guarantee; verify equivalent frozen inputs and quality"}
