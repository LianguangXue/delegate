"""Linux process identities for safe reconciliation of interrupted workers."""
from pathlib import Path
from typing import Any
import os
import socket
import errno
from functools import lru_cache
import signal
import subprocess
import time
import threading

import storage as st

ACTIVE = {"scheduled","queued", "running", "cancelling", "orphaned", "archiving"}


def identity(pid: int, include_zombies: bool = False) -> dict[str, Any] | None:
  """Return boot/start identity, treating zombies as exited without trusting PID reuse."""
  try:
    stat = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    if stat[0] == "Z" and not include_zombies:
      return None
    return {"pid": pid, "start": stat[19], "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip()}
  except (FileNotFoundError, ProcessLookupError):
    return None


def alive(record: dict[str, Any] | None) -> bool:
  """Match both process start time and boot, not only a recycled PID."""
  return bool(record and identity(record["pid"]) == record)


def group_exists(record: dict[str, Any] | None) -> bool:
  """Conservatively retain an uncertain group until cancellation/inspection resolves it."""
  if not record or record["boot"] != Path("/proc/sys/kernel/random/boot_id").read_text().strip():
    return False
  try:
    os.killpg(record["pid"], 0)
    return True
  except ProcessLookupError:
    return False


def group_running(record: dict[str, Any] | None) -> bool:
  """Check live members on local /proc; zombies cannot keep executing or writing."""
  if not group_exists(record):
    return False
  with os.scandir("/proc") as entries:
    for entry in entries:
      if not entry.name.isdigit():
        continue
      try:
        fields = Path(entry.path, "stat").read_text().rsplit(")", 1)[1].split()
        if int(fields[2]) == record["pid"] and fields[0] != "Z":
          return True
      except (FileNotFoundError, ProcessLookupError):
        continue
  return False


def stop_owned(proc: subprocess.Popen, record: dict[str, Any]) -> None:
  """Stop the entire newly-created backend group before publishing completion."""
  current = identity(record["pid"])
  if current is not None and current != record:
    raise RuntimeError("Backend leader identity changed; refusing to signal an unrelated process")
  if group_running(record):
    os.killpg(record["pid"], signal.SIGTERM)
    deadline = time.monotonic() + 5
    while group_running(record) and time.monotonic() < deadline:
      time.sleep(0.1)
    if group_running(record):
      os.killpg(record["pid"], signal.SIGKILL)
      deadline = time.monotonic() + 3
      while group_running(record) and time.monotonic() < deadline:
        time.sleep(0.1)
    if group_running(record):
      raise RuntimeError("Owned backend group is still running")
  try:
    proc.wait(timeout=3)
  except subprocess.TimeoutExpired:
    # A busy host can delay reaping after the last group member exits. Never resend the turn.
    if group_running(record):
      raise
    proc.wait(timeout=15)


def active_groups(value: dict[str, Any]) -> list[dict[str, Any]]:
  """Return distinct process-group identity records recorded on ``value``."""
  groups: list[dict[str, Any]] = []
  seen: set[tuple[int, str, str]] = set()
  for field in ("inference_identity", "backend_identity", "helper_identity"):
    rec = value.get(field)
    if isinstance(rec, dict) and isinstance(rec.get("pid"), int):
      sig = (rec["pid"], str(rec.get("start", "")), str(rec.get("boot", "")))
      if sig not in seen:
        seen.add(sig)
        groups.append(rec)
  return groups


def has_active_group(value: dict[str, Any]) -> bool:
  """Return True if any inference or helper process group is starting or running."""
  targets: list[dict[str, Any] | None] = list(active_groups(value)) or [None]
  return bool(value.get("backend_starting") or value.get("helper_starting")
              or any(group_running(record) for record in targets))


def mark_helper(job_id: str, starting: bool, record: dict[str, Any] | None = None, **extra: Any) -> None:
  """Record helper process state without overwriting a live inference backend identity."""
  with st.locked():
    value = st.job(job_id)
    updates: dict[str, Any] = {"helper_starting": starting, **extra}
    if record is not None:
      updates["helper_identity"] = record
    if not group_running(value.get("inference_identity")):
      updates["backend_starting"] = starting
      if record is not None:
        updates["backend_identity"] = record
    value.update(updates)
    st.write("job-" + st.key(job_id) + ".json", value)


@lru_cache(maxsize=1)
def execution_host() -> dict[str, str]:
  """Identify the worker's kernel and PID namespace on a shared state filesystem."""
  machine = Path("/etc/machine-id")
  return {"node": socket.gethostname(), "machine": machine.read_text().strip() if machine.is_file() else "",
          "boot": Path("/proc/sys/kernel/random/boot_id").read_text().strip(), "pidns": os.readlink("/proc/self/ns/pid")}


def process_scope(value: dict[str, Any]) -> str:
  here = execution_host()
  owner = value.get("execution_host")
  if owner and owner != here:
    if (owner.get("node") == here["node"] and here["machine"] and owner.get("machine") == here["machine"]
        and owner.get("boot") and owner["boot"] != here["boot"]):
      return "rebooted"
    return "unknown"
  records = [value.get("worker_identity"), value.get("launcher_identity"), *active_groups(value)]
  if not owner and not any(records):
    return "unknown"
  return "local" if all(r.get("boot") == here["boot"] for r in records if r) else "unknown"


def reap_members(value: dict[str, Any]) -> None:
  """Signal pinned members of a verified, job-owned session after the worker exits."""
  receipt = value.get("orphan_cleanup") or {}
  owned = list(receipt.get("members", []))
  for leader in active_groups(value):
    pgid = leader["pid"]
    try:
      if not alive(leader) or os.getsid(pgid) != pgid or os.getpgid(pgid) != pgid:
        continue
      members = []
      with os.scandir("/proc") as processes:
        for entry in processes:
          if not entry.name.isdigit():
            continue
          pid = int(entry.name)
          try:
            if os.getpgid(pid) == pgid and os.getsid(pid) == pgid and (rec := identity(pid)):
              members.append({"group": pgid, "identity": rec})
          except (ProcessLookupError, PermissionError):
            continue
      if alive(leader):
        owned.extend(m for m in members if m not in owned)
    except (ProcessLookupError, PermissionError):
      continue
  if not owned:
    return
  started = receipt.get("started_at", time.time())
  sig = signal.SIGKILL if time.time() - started >= 5 else signal.SIGTERM
  value["orphan_cleanup"] = {"started_at": started, "members": owned, "signal": sig.name}
  # Persist ownership before a TERM can make the group leader disappear.
  st.write("job-" + st.key(value["id"]) + ".json", value)
  signalled_groups = set()
  for member in owned:
    rec, group = member["identity"], member["group"]
    pid = rec["pid"]
    try:
      if hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal"):
        try:
          fd = os.pidfd_open(pid)
          try:
            if alive(rec) and os.getpgid(pid) == group and os.getsid(pid) == group:
              signal.pidfd_send_signal(fd, sig)
          finally:
            os.close(fd)
          continue
        except OSError as exc:
          if exc.errno != errno.ENOSYS:
            raise
      # EL8 has no pidfds. Address the dedicated session group, anchored by a
      # still-matching original member. Never signal a bare, potentially recycled PID.
      if group not in signalled_groups and os.getpgid(pid) == group and os.getsid(pid) == group and alive(rec):
        os.killpg(group, sig)
        signalled_groups.add(group)
    except (ProcessLookupError, PermissionError):
      continue


def reconcile(job_id: str, *, reap: bool = False) -> dict[str, Any]:
  """Release crashed workers only once their backend group has also disappeared."""
  with st.locked():
    value = st.job(job_id)
    if value.get("schedule") and value.get("phase") == "waiting_capacity":
      return value
    if value["status"] not in ACTIVE or time.time() - (value.get("admitted_at") or value["created_at"]) < 15:
      return value
    scope = process_scope(value)
    if scope == "unknown":
      return value
    if scope == "rebooted":
      value.update(status="failed", finished_at=time.time(), backend_starting=False, helper_starting=False,
                   error="Execution host rebooted before worker completion")
      st.write("job-" + st.key(job_id) + ".json", value)
      return value
    if (value["status"] == "queued" and not value.get("worker_identity")
        and alive(value.get("launcher_identity"))):
      return value
    if alive(value.get("worker_identity")):
      return value
    if has_active_group(value):
      value.update(status="orphaned", error="Worker exited; backend cleanup pending")
      if (reap and value.get("execution_host") == execution_host() and value.get("worker_identity")
          and not (value.get("backend_starting") or value.get("helper_starting"))):
        reap_members(value)
    else:
      value.update(status="failed", error="Worker exited unexpectedly; backend is no longer running",
                   finished_at=time.time())
    st.write("job-" + st.key(job_id) + ".json", value)
    return value


def watch_child(proc: subprocess.Popen, job_id: str | None = None) -> None:
  """Reap a detached direct child while its MCP parent remains open."""
  def wait() -> None:
    code = proc.wait()
    if not job_id or type(code) is not int or code == 0:
      return
    try:
      current = st.job(job_id)
      if current["status"] not in ACTIVE:
        return
      # Let a newly registered worker pass the ordinary startup grace.
      time.sleep(max(0, 15 - (time.time() - current["created_at"])))
      for delay in (0, 5, 1):
        time.sleep(delay)
        row = reconcile(job_id, reap=True)
        if row["status"] not in ACTIVE:
          with st.locked():
            active = st.read("active.json", [])
            if job_id in active and st.job(job_id)["status"] not in ACTIVE:
              st.write("active.json", [jid for jid in active if jid != job_id])
          break
        if row["status"] != "orphaned" or not row.get("orphan_cleanup"):
          break
    except (OSError, ValueError):
      pass  # Shared storage may be offline. The next admission sweeps again.
  threading.Thread(target=wait, name="delegate-child-reaper", daemon=True).start()


def cancel_orphan(job_id: str) -> dict[str, Any]:
  """Stop an orphan backend cleanly, or settle dead orphaned jobs when no group remains."""
  value = st.job(job_id)
  if process_scope(value) != "local":
    raise ValueError("Orphan belongs to another kernel; inspect on the owning host")
  groups = active_groups(value)
  live_or_running = [rec for rec in groups if alive(rec) or group_running(rec)]
  if not live_or_running:
    if value.get("backend_starting") or value.get("helper_starting"):
      raise ValueError("Backend startup state is active; inspect before recovery")
    return st.update_job(job_id, status="cancelled", finished_at=time.time(), cancel_requested=True)
  for record in live_or_running:
    if not alive(record):
      raise ValueError("Backend identity cannot be verified; inspect the recorded process group before recovery")
    os.killpg(record["pid"], signal.SIGTERM)
    deadline = time.monotonic() + 5
    while group_running(record) and time.monotonic() < deadline:
      time.sleep(0.1)
    if group_running(record):
      # Only escalate while the original leader still has the same identity.
      if alive(record):
        os.killpg(record["pid"], signal.SIGKILL)
      else:
        raise ValueError("Backend leader exited; group still present, inspect before recovery")
      deadline = time.monotonic() + 3
      while group_running(record) and time.monotonic() < deadline:
        time.sleep(0.1)
    if group_running(record):
      raise ValueError("Backend group is still exiting; retry result after it stops")
  return st.update_job(job_id, status="cancelled", finished_at=time.time(), cancel_requested=True)
