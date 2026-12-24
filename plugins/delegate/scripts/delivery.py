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
  import handoff
  is_owner = job["session_id"] == session_id
  is_adopter = not is_owner and bool(handoff.is_adopted(session_id, job))
  if not is_owner and not is_adopter:
    return None
  limit = runtime.parent_warning_deadline(job, time.time())
  warned = (
    job.get("parent_deadline_warned_deadlines", [])
    if is_owner
    else (job.get("adopted_deadline_warned") or {}).get(session_id, [])
  )
  if limit is None or limit in warned:
    return None
  with st.locked():
    current = st.job(job["id"])
    if st.session(session_id).get("host_kind", "claude") != host:
      return None
    if is_owner and current["session_id"] != session_id:
      return None
    if is_adopter and not handoff.is_adopted(session_id, current):
      return None
    now = time.time()
    warning = runtime.parent_warning(current, now)
    cur_warned = (
      current.get("parent_deadline_warned_deadlines", [])
      if is_owner
      else (current.get("adopted_deadline_warned") or {}).get(session_id, [])
    )
    if warning is None or warning["deadline_at"] in cur_warned:
      return None
    warning["claimed_at"] = now
    if is_owner:
      current["parent_deadline_warning"] = warning
      current.setdefault("parent_deadline_warned_deadlines", []).append(warning["deadline_at"])
    else:
      current.setdefault("adopted_deadline_warned", {}).setdefault(session_id, []).append(warning["deadline_at"])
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


def record_reply(job_id: str, payload_bytes: int, complete: bool, calls: int = 1,
                 caller_session_id: str = "") -> None:
  """Count emitted parent payloads per caller so adopters never pollute origin metrics."""
  try:
    jid = st.key(job_id)
    with st.locked():
      job = st.read("job-" + jid + ".json")
      if not isinstance(job, dict):
        return
      name = "delivery-" + jid + ".json"
      record = st.read(name, {"event_id": "completion-" + jid, "job_id": jid, "attempts": 0})
      if caller_session_id and caller_session_id != job.get("session_id"):
        counters = record.setdefault("adopted_communication", {}).setdefault(
          caller_session_id, {"calls": 0, "utf8_bytes": 0}
        )
      else:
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
    caller_sid = value.get("session_id") if isinstance(value.get("session_id"), str) else ""
    record_reply(jid, len(text.encode()), bool(value.get("result_delivery_complete")), caller_session_id=caller_sid)


# Waits before retry attempts 2..7 of an uncollected required result; afterwards only session replay remains.
RETRY_DELAYS = (60, 120, 240, 480, 960, 1800)
# Uncollected results older than this leave hook replay and the session summary; delegate_job list and the Stop
# guard for required work still report them.
SUMMARY_WINDOW_SECONDS = 7 * 86400
SUMMARY_IDS = 5


def tier(job: dict[str, Any], active_task: str | None) -> str:
  """Classify how persistently an uncollected result is announced to its parent.

  Args:
    job: Job record.
    active_task: The parent session's open task ID, if any.

  Returns:
    ``required`` for awaited work of the open task (bounded retries), ``detached`` for explicit background work
    (announced once), otherwise ``background`` (announced once, then summarized on session start).
  """
  if job.get("await_completion", True) is False:
    return "detached"
  if active_task and job.get("task_id") == active_task:
    return "required"
  return "background"


def finished_at(job: dict[str, Any]) -> float | None:
  """Return when a job stopped, falling back to its creation time for legacy records.

  Args:
    job: Job record.

  Returns:
    A positive timestamp, or None when the record carries none.
  """
  for key in ("finished_at", "execution_finished_at", "created_at"):
    value = job.get(key)
    if type(value) in (int, float) and value > 0:
      return float(value)
  return None


def expired(job: dict[str, Any], now: float) -> bool:
  """Whether a result is past the hook replay window.

  Args:
    job: Job record; callers apply this only to statuses outside ``ACTIVE``.
    now: Current time.

  Returns:
    True when the job stopped more than ``SUMMARY_WINDOW_SECONDS`` ago.
  """
  stopped = finished_at(job)
  return stopped is not None and now - stopped > SUMMARY_WINDOW_SECONDS


def _due(job: dict[str, Any], record: dict[str, Any], now: float, force: bool, retry: bool) -> bool:
  if job["status"] in ACTIVE - {"orphaned"} or job.get("collected_at"):
    return False
  attempts = record.get("attempts", 0)
  # A new terminal status (for example orphaned -> cancelled) is a new event; legacy records lack the field.
  if force or attempts == 0 or record.get("notified_status", job["status"]) != job["status"]:
    return True
  if not retry or attempts > len(RETRY_DELAYS):
    return False
  return now - record.get("last_attempt_at", 0) >= RETRY_DELAYS[attempts - 1]


def due(job_id: str, force: bool = False, retry: bool = True) -> bool:
  """Report whether ``notice`` would emit now, without recording an attempt.

  Args:
    job_id: Job to check.
    force: Same meaning as in ``notice``.
    retry: Same meaning as in ``notice``.

  Returns:
    True when ``notice`` with the same arguments would return text.
  """
  with st.locked():
    job = st.job(job_id)
    record = st.read("delivery-" + st.key(job_id) + ".json", {"attempts": 0})
    return _due(job, record, time.time(), force, retry)


def notice(job_id: str, force: bool = False, retry: bool = True) -> str:
  """Return a stable completion event until collection, with bounded announcement attempts.

  Args:
    job_id: Job to announce.
    force: Replay regardless of attempts (session start for required work).
    retry: Allow backoff retries after the first announcement; ``False`` announces once.

  Returns:
    The notice text, or an empty string when the job is running, collected, or not due.
  """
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
    if not _due(job, record, now, force, retry):
      return ""
    record.update(status="pending", last_attempt_at=now, attempts=record["attempts"] + 1,
                  notified_status=job["status"])
    st.write(name, record)
    return (record["event_id"] + ": delegate job " + job_id + " has status " + job["status"] +
            "; retrieve delegate_job result and follow next_result_call until result_delivery_complete, "
            "then inspect evidence and verify. A notice is not acceptance.")


def summary_notice(jobs: list[dict[str, Any]], now: float, after_notices: bool = False) -> str:
  """Summarize uncollected results in one bounded line.

  Args:
    jobs: Terminal, uncollected job records inside the summary window.
    now: Current time for age reporting.
    after_notices: Whether individual notices precede this line in the same hook output.

  Returns:
    One line naming at most ``SUMMARY_IDS`` jobs, or an empty string when ``jobs`` is empty.
  """
  if not jobs:
    return ""
  ordered = sorted(jobs, key=lambda j: finished_at(j) or now, reverse=True)
  ids = ", ".join(j["id"] + " (" + j["status"] + ")" for j in ordered[:SUMMARY_IDS])
  more = " and " + str(len(ordered) - SUMMARY_IDS) + " more" if len(ordered) > SUMMARY_IDS else ""
  oldest = max((now - (finished_at(j) or now)) / 86400 for j in ordered)
  more_word = "more " if after_notices else ""
  return (f"Uncollected delegate results: {len(ordered)} {more_word}finished job(s) from the last 7 days "
          f"(oldest {oldest:.1f}d): {ids}{more}. Before relying on one, call delegate_job(action='result', job_id=...) "
          "and follow next_result_call until result_delivery_complete; delegate_job(action='list') shows all jobs. "
          "A notice is not acceptance.")
