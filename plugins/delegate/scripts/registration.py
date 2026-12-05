"""Recoverable multi-file dispatch registration; caller holds the store lock."""
from contextlib import contextmanager
from typing import Any, Iterator
import fcntl
import hashlib
import json
from pathlib import Path
import time
import attempts as at
import storage as st
import dispatch_metrics


@contextmanager
def submission(session_id: str) -> Iterator[None]:
  """Serialize keyed admission per parent, releasing before waiting for the worker."""
  digest = hashlib.sha256(st.key(session_id).encode()).hexdigest()
  with st.lock_path("submit-" + digest).open("a") as stream:
    fcntl.flock(stream, fcntl.LOCK_EX)
    yield


def fingerprint(arguments: dict[str, Any]) -> str:
  """Identify the submitted work and authorizations before auto-routing chooses a backend."""
  contract = {k: v for k, v in arguments.items() if k not in {
    "request_id", "session_id", "capacity_wait_seconds", "notify", "await_completion", "rationale",
  }}
  for key in ("durable","wake_mode"):
    if contract.get(key) is None:
      contract.pop(key,None)
  if contract.get("auto_extend") is None:
    contract.pop("auto_extend", None)  # Preserve signatures from before optional grants existed.
  contract["cwd"] = str(Path(contract["cwd"]).resolve())
  return hashlib.sha256(json.dumps(contract, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def previous_submission(session_id: str, request_id: str, signature: str) -> dict[str, Any] | None:
  """Recover committed work, including a partially published registration, without relaunching."""
  with st.locked():
    recover_locked()
    jid = st.session(session_id).get("dispatch_requests", {}).get(request_id)
    if jid is None:
      return None
    dispatch_metrics.pre_registration.set(False)
    job = st.read("job-" + st.key(jid) + ".json")
    if job is None:
      raise ValueError(f"request_id={request_id} was registered as {jid}; its record is no longer available")
    if job["session_id"] != session_id or job.get("request_id") != request_id:
      raise ValueError("Dispatch request index does not match the recorded job")
    if job.get("request_signature") != signature:
      raise at.JobActionError(
        f"request_id={request_id} already identifies job {jid} with different dispatch arguments. "
        "Inspect the original job; use a new request_id for new work.", "request_id", session_id, jid,
        next_call={"name": "delegate_job", "arguments": {"action": "status", "session_id": session_id, "job_id": jid}},
      )
    return job


def finish_locked(journal: dict[str, Any]) -> None:
  """Publish the job before references and idempotently finish an interrupted registration."""
  job = journal["job"]
  jid = st.key(job["id"])
  if st.read("job-" + jid + ".json") is None:
    st.write("job-" + jid + ".json", job)
  state = st.session(job["session_id"])
  changed = False
  if request_id := job.get("request_id"):
    requests = state.setdefault("dispatch_requests", {})
    if request_id in requests and requests[request_id] != jid:
      raise ValueError("Conflicting request_id registration; preserve journal for inspection")
    requests[request_id] = jid
    changed = True
  if schedule := job.get("schedule"):
    heads = state.setdefault("lifecycle_heads", {})
    logical = schedule["logical_id"]
    if heads.get(logical) not in {jid, schedule["parent_attempt"]}:
      raise ValueError("Conflicting logical task head; preserve journal")
    heads[logical] = jid
    history = state.setdefault("lifecycle_attempts",{}).setdefault(logical,[])
    if jid not in history:history.append(jid)
    changed = True
  if jid not in state["jobs"]:
    state["jobs"].append(jid)
    changed = True
  if "pending_jobs" not in state:
    state["pending_jobs"] = [
      existing for existing in state["jobs"]
      if existing != jid and not (st.read("job-" + st.key(existing) + ".json") or {}).get("collected_at")
    ]
    changed = True
  if jid not in state["pending_jobs"]:
    state["pending_jobs"].append(jid)
    changed = True
  if changed:
    st.save_session(job["session_id"], state)
  task_id = st.key(job["task_id"])
  task = st.read("task-" + task_id + ".json")
  if jid not in task["jobs"]:
    task["jobs"].append(jid)
    st.write("task-" + st.key(task["id"]) + ".json", task)
  index = "scheduler-inbox.json" if job.get("schedule") else "active.json"
  active = st.read(index, [])
  if jid not in active:
    st.write(index, active + [jid])
  plan_id = job.get("plan_id")
  if plan_id:
    safe_plan = st.key(plan_id)
    plan = st.read("plan-" + safe_plan + ".json")
    if plan.get("used_by") not in {None, jid}:
      raise ValueError("Conflicting plan registration; preserve journal for inspection")
    plan["used_by"] = jid
    st.write("plan-" + safe_plan + ".json", plan)


def recover_locked() -> None:
  """Recover only explicitly indexed pending registrations, never scan directories."""
  pending = st.read("dispatch-pending.json", [])
  for raw_jid in list(pending):
    jid = st.key(raw_jid)
    journal = st.read("dispatch-" + jid + ".json")
    if journal is None:
      raise ValueError("Pending dispatch journal is missing")
    finish_locked(journal)
    # Pending is cleared before Popen in the normal path, so this interrupted
    # registration never launched inference. Do not leave a phantom active slot.
    job = st.job(jid)
    if job["status"] == "queued" and not job.get("worker_identity") and not job.get("schedule"):
      job.update(status="failed", error="Registration interrupted before worker launch", finished_at=time.time(),
                 inference_state="not_started", failure_kind="infrastructure")
      if job["provider"]["kind"] == "codex":
        job["usage_delta"] = {"inputTokens": 0, "outputTokens": 0, "cachedInputTokens": 0}
      else:
        job["usage"] = {"input_tokens": 0, "output_tokens": 0}
      st.write("job-" + jid + ".json", job)
    pending.remove(raw_jid)
    st.write("dispatch-pending.json", pending)
    (st.root() / ("dispatch-" + jid + ".json")).unlink(missing_ok=True)


def commit_locked(job: dict[str, Any]) -> None:
  """Create a write-ahead record before any cross-file references become visible."""
  jid = st.key(job["id"])
  wal = st.root() / ("dispatch-" + jid + ".json")
  st.write(wal.name, {"job": job})
  dispatch_metrics.pre_registration.set(False)
  pending = st.read("dispatch-pending.json", [])
  st.write("dispatch-pending.json", pending + [jid])
  if job.get("schedule"):st.sync_root()
  finish_locked({"job": job})
  if job.get("schedule"):st.sync_root()
  st.write("dispatch-pending.json", pending)
  wal.unlink(missing_ok=True)
  if job.get("schedule"):st.sync_root()
