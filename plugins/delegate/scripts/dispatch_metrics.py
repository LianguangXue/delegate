"""Bounded, payload-free parent telemetry for the public Delegate tool boundary."""
from contextvars import ContextVar
import time

import storage as st

# A fresh context per delegate_run prevents failures after registration being counted.
pre_registration = ContextVar("pre_registration", default=False)
poll_snapshot = ContextVar("poll_snapshot", default=None)


def capture_poll(job: dict) -> None:
  """Capture the wait state before a result/status response is compacted."""
  snapshot = poll_snapshot.get()
  if snapshot is not None:
    snapshot.update(id=job["id"], status=job.get("status"), waiting=(job.get("worker_wait") or {}).get("state") == "waiting")


def validation_kind(error: Exception) -> str:
  """Map exceptions to fixed labels only. Never persist exception text or caller arguments."""
  message = str(error).lower()
  for label, tokens in (
    ("inputs", ("source_inputs", "required_files", "output_files", "input file", "worktree")),
    ("deadline", ("timeout_seconds", "wait_seconds", "auto_extend")),
    ("resume", ("resume", "wake_mode")),
    ("identity", ("request_id", "work_item", "session_id")),
    ("quota", ("quota", "capacity", "balance", "cooldown")),
    ("permissions", ("permissions", "sandbox", "execution_profile", "writable_roots", "network_access")),
    ("routing", ("agent", "provider", "model", "effort", "escalat")),
    ("task", ("task_profile", "operation", "complexity", "category", "acceptance")),
  ):
    if any(token in message for token in tokens):
      return label
  return "arguments" if isinstance(error, TypeError) else "other"


def recent_validation() -> dict:
  """Show coverage separately because older records lack categories."""
  try:
    now = time.time()
    ledger = st.read("dispatch-rejections.json", {})
    counts = {}
    for stamp, category in ledger.get("validation_categories", []):
      if now - 7 * 86400 <= stamp <= now:
        counts[category] = counts.get(category, 0) + 1
    total = sum(reason == "validation" and now - 7 * 86400 <= stamp <= now
                for stamp, reason in ledger.get("events", []))
    return {"total": total, "categorized": sum(counts.values()), "by_reason": counts,
            "partial": ledger.get("omitted_through", 0) >= now - 7 * 86400}
  except (OSError, ValueError, TypeError, AttributeError):
    return {"status": "unavailable"}


def rejection(reason: str, error: Exception | None = None) -> None:
  """Count one rejected invocation, including intentional retries, without storing inputs."""
  try:
    with st.locked():
      name = "dispatch-rejections.json"
      stamp = time.time()
      window = st.read(name, {})
      rows = [row for row in window.get("events", []) if row[0] >= stamp - 7 * 86400]
      rows.append([stamp, reason])
      if len(rows) > 2048:
        window["omitted_through"] = max(window.get("omitted_through", 0), rows[-2049][0])
      window["events"] = rows[-2048:]
      categories = [row for row in window.get("validation_categories", []) if row[0] >= window["events"][0][0]]
      if error is not None:
        categories.append([stamp, validation_kind(error)])
      window["validation_categories"] = categories[-2048:]
      st.write(name, window)
  except (OSError, ValueError, TypeError, IndexError, AttributeError):
    pass  # The caller must receive the original admission response.


def poll(job_id: str, session_id: str, action: str, waiting: bool) -> None:
  """Record an external status/result call returning active; exclude service-internal waits."""
  try:
    with st.locked():
      current = st.job(job_id)
      if current.get("session_id") != session_id:
        return
      counters = current.get("parent_polls")
      if not isinstance(counters, dict):
        return  # Older jobs have incomplete coverage.
      counters[action] += 1
      if waiting:
        counters["during_native_wait"] += 1
      st.write("job-" + st.key(job_id) + ".json", current)
  except (OSError, ValueError, KeyError, TypeError):
    pass
