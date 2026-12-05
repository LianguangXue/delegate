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


def rejection(reason: str) -> None:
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
