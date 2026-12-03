"""Durable completion notices: notification attempts are distinct from result collection."""
from datetime import datetime, timezone
import json
from typing import Any
import time
import runtime
import storage as st
from lifecycle import ACTIVE


def parent_deadline_status(job: dict[str, Any]) -> dict[str, Any] | None:
  """Show the current deadline's advisory without claiming its notification."""
  warning = runtime.parent_warning(job, time.time())
  previous = job.get("parent_deadline_warning") or {}
  if warning and previous.get("deadline_at") == warning["deadline_at"] and previous.get("claimed_at") is not None:
    warning["claimed_at"] = previous["claimed_at"]
  return warning


def claim_parent_deadline(job: dict[str, Any], session_id: str, host: str) -> dict[str, Any] | None:
  """Claim one advisory across parent delivery paths, rechecking the job under the state lock."""
  limit = runtime.parent_warning_deadline(job, time.time())
  if job["session_id"] != session_id or limit is None or limit in job.get("parent_deadline_warned_deadlines", []):
    return None
  with st.locked():
    current = st.job(job["id"])
    if current["session_id"] != session_id or st.session(session_id).get("host_kind", "claude") != host:
      return None
    now = time.time()
    warning = runtime.parent_warning(current, now)
    if warning is None or warning["deadline_at"] in current.get("parent_deadline_warned_deadlines", []):
      return None
    warning["claimed_at"] = now
    current["parent_deadline_warning"] = warning
    current.setdefault("parent_deadline_warned_deadlines", []).append(warning["deadline_at"])
    st.write("job-" + current["id"] + ".json", current)
    return warning


def parent_deadline_notice(job_id: str, session_id: str, warning: dict[str, Any]) -> str:
  """Render the advisory with job controls and no free-form checkpoint text."""
  deadline = datetime.fromtimestamp(warning["deadline_at"], tz=timezone.utc).isoformat()
  progress = json.dumps(warning["last_progress"], ensure_ascii=True) if warning["last_progress"] else "unreported"
  checkpoints = json.dumps(warning["checkpoints"], ensure_ascii=True) if warning["checkpoints"] else "none reported"
  return (f"Delegate job {job_id} (session_id={session_id}) is still running. Its deadline is {deadline}. "
          f"Last reported progress: {progress}. Checkpoints: {checkpoints}. "
          "Deliver completed acceptance items or save a checkpoint for unfinished work. "
          "Call delegate_job status for current progress and checkpoint details. If authorized, use delegate_job "
          "extend with extend_seconds. Re-arm delegate_job watch and, if using a host background waiter, "
          "run its returned wait command again for completion.")


def record_reply(job_id: str, payload_bytes: int, complete: bool, calls: int = 1) -> None:
  """Count emitted parent payloads without logging report text or changing collection/verification."""
  try:
    jid = st.key(job_id)
    with st.locked():
      if not (st.root() / ("job-" + jid + ".json")).is_file():
        return
      name = "delivery-" + jid + ".json"
      record = st.read(name, {"event_id": "completion-" + jid, "job_id": jid, "attempts": 0})
      counters = record.setdefault("parent_communication", {"calls": 0, "utf8_bytes": 0})
      counters["calls"] += calls
      counters["utf8_bytes"] += payload_bytes
      if complete and "through_delivery" not in counters:
        counters["through_delivery"] = {k: counters[k] for k in ("calls", "utf8_bytes")}
      st.write(name, record)
  except (OSError, ValueError, TypeError, KeyError, AttributeError):
    pass  # Optional observations must not turn a registered job into a failed transport call.


def record_tool_reply(name: str, value: Any, text: str) -> None:
  if name in {"delegate_job", "delegate_run"} and isinstance(value, dict) and (jid := value.get("job_id") or value.get("id")):
    record_reply(jid, len(text.encode()), bool(value.get("result_delivery_complete")))


def notice(job_id: str, force: bool = False) -> str:
  """Return a stable completion event for retry, or silence after collection/cooldown."""
  with st.locked():
    job = st.job(job_id)
    if job["status"] in ACTIVE - {"orphaned"}:
      return ""
    name = "delivery-" + st.key(job_id) + ".json"
    record = st.read(name, {"event_id": "completion-" + job_id, "job_id": job_id, "attempts": 0})
    if job.get("collected_at"):
      record.update(status="acknowledged", acknowledged_at=job["collected_at"])
      st.write(name, record)
      return ""
    now = time.time()
    if not force and now - record.get("last_attempt_at", 0) < 60:
      return ""
    record.update(status="pending", last_attempt_at=now, attempts=record["attempts"] + 1)
    st.write(name, record)
    return (record["event_id"] + ": delegate job " + job_id + " has status " + job["status"] +
            "; retrieve delegate_job result and follow next_result_call until result_delivery_complete, "
            "then inspect evidence and verify. A notice is not acceptance.")
