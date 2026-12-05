"""Archive only plugin-owned Codex threads, with resumable, auditable receipts."""
from contextlib import contextmanager
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Iterator
import inspect
import os
import re
import time

import storage as st
from codex_rpc import CodexRPC
from lifecycle import ACTIVE, alive, has_active_group, identity, mark_helper


@contextmanager
def guard(thread_id: str, wait_seconds: float = 0) -> Iterator[None]:
  """Serialize resume registration and archival without holding the global JSON lock."""
  with st.coordination_files("thread-" + st.key(thread_id)) as streams:
    deadline = time.monotonic() + wait_seconds
    while True:
      try:
        st.try_coordination_lock(streams)
        break
      except BlockingIOError:
        if time.monotonic() >= deadline:
          raise ValueError("Thread cleanup/resume is in progress; retry after it finishes")
        time.sleep(0.05)
    yield


def guard_resume(function: Callable) -> Callable:
  """Keep cleanup from interleaving with a resumed job's queue registration."""
  @wraps(function)
  def wrapped(*args: Any, **kwargs: Any) -> Any:
    bound = inspect.signature(function).bind(*args, **kwargs)
    previous = bound.arguments.get("resume_job")
    if isinstance(previous,str) and previous.startswith("l"):
      previous = st.session(bound.arguments["session_id"]).get("lifecycle_heads",{}).get(previous)
      if not previous:raise ValueError("Unknown logical task in this session")
      bound.arguments["resume_job"] = previous
      args,kwargs = bound.args,bound.kwargs
    record = st.job(previous) if previous else None
    if record and record.get("thread_id"):
      with guard(record["thread_id"]):
        return function(*args, **kwargs)
    return function(*args, **kwargs)
  return wrapped


def is_archived(thread: dict[str, Any]) -> bool:
  """Recognize the archive path returned by the installed local app-server."""
  # CODEX_HOME can itself live under a directory named archived_sessions.
  for part in reversed(Path(thread.get("path") or "").parts[:-1]):
    if part in {"sessions", "archived_sessions"}:
      return part == "archived_sessions"
  return False


def codex_home() -> Path:
  """Return the canonical native profile used by the app-server we would launch."""
  return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


def profile(value: dict[str, Any]) -> Path:
  """Verify stored account scopes before opening a maintenance backend."""
  thread_id = st.key(value["thread_id"])
  owner = st.read("thread-owner-" + thread_id + ".json") or {}
  scopes = [value.get("codex_home"), (value.get("schedule") or {}).get("account_scope"),
            owner.get("codex_home"), (value.get("codex_session") or {}).get("codex_home")]
  path = (value.get("codex_session") or {}).get("archive_path")
  if path and Path(path).is_absolute():
    archive_root = next((p.parent for p in Path(path).parents if p.name == "archived_sessions"), None)
    scopes.append(archive_root)
  home = codex_home()
  if any(Path(p).expanduser().resolve() != home for p in scopes if p):
    raise ValueError("Codex profile differs from the job's recorded account scope; defer cleanup")
  return home


def needs_archive(job: dict[str, Any]) -> bool:
  """Check for a pending archive or the exact rollout reappearing under active sessions."""
  receipt = job.get("codex_session") or {}
  if receipt.get("status") != "archived":
    return True
  path = Path(receipt.get("archive_path") or "")
  if receipt.get("thread_id") != job["thread_id"] or not path.is_absolute():
    return True
  # A missing archived file alone can mean native retention removed it. Only
  # retry if the exact corresponding active rollout reappeared in this profile.
  match = re.fullmatch(r"rollout-(\d{4})-(\d{2})-(\d{2})T[\d-]+-" + re.escape(job["thread_id"]) + r"\.jsonl", path.name)
  if match and path.parent.name == "archived_sessions":
    candidate = path.parent.parent.joinpath("sessions", *match.groups(), path.name)
    return candidate.is_file()
  return False


def ownership(thread: dict[str, Any], session_id: str, thread_id: str) -> bool:
  """Retain server-verified ownership across Codex's originator relabel on resume."""
  if thread.get("id") != thread_id:
    return False
  filename = "thread-owner-" + st.key(thread_id) + ".json"
  with st.locked():
    previous = st.read(filename)
    if previous is not None:
      return (previous.get("thread_id") == thread_id and previous.get("session_id") == session_id
              and (not previous.get("codex_home") or Path(previous["codex_home"]) == codex_home()))
    if thread.get("originator") != "claude_delegate" and thread.get("threadSource") != "claude_delegate":
      return False
    st.write(filename, {"thread_id": thread_id, "session_id": session_id,
                        "source": "Codex thread/read", "codex_home": str(codex_home()), "observed_at": time.time()})
    return True


def record_start(job_id: str, thread_id: str, session_id: str) -> None:
  """Bind a successful new thread/start receipt before a turn can relabel its originator."""
  filename = "thread-owner-" + st.key(thread_id) + ".json"
  with st.locked():
    job = st.job(job_id)
    previous = st.read(filename)
    if (job.get("session_id") != session_id or job.get("thread_id") not in (None, thread_id)
        or (previous is not None and (
            previous.get("thread_id") != thread_id or previous.get("session_id") != session_id
            or (previous.get("codex_home") and Path(previous["codex_home"]) != codex_home())))):
      raise ValueError("Conflicting Codex thread ownership; refusing to start a turn")
    job["thread_id"] = thread_id
    job["codex_home"] = str(codex_home())
    st.write("job-" + st.key(job_id) + ".json", job)
    if previous is None:
      st.write(filename, {"thread_id": thread_id, "session_id": session_id,
                          "source": "Codex thread/start", "codex_home": job["codex_home"], "observed_at": time.time()})


def restore(rpc: CodexRPC, thread_id: str, session_id: str) -> None:
  """Restore only the exact thread requested for explicit job continuation."""
  thread = rpc.call("thread/read", {"threadId": thread_id})["thread"]
  if not ownership(thread, session_id, thread_id):
    raise ValueError("Thread ownership is unconfirmed; leave it untouched")
  if is_archived(thread):
    rpc.call("thread/unarchive", {"threadId": thread_id})


def archive(job_id: str, finishing: bool = False) -> dict[str, Any]:
  """Remove a finished owned thread from normal listings, retaining its recoverable history."""
  value = st.job(job_id)
  if value["provider"]["kind"] == "antigravity":
    import agy_worker
    return agy_worker.archive(job_id, finishing)
  thread_id = value.get("thread_id")
  if not thread_id:
    return {"status": "not-applicable"}
  if value["provider"]["kind"] != "codex":
    import cli_history
    return cli_history.archive(job_id, finishing)
  with guard(thread_id):
    value = st.job(job_id)
    home = profile(value)
    if (not finishing and (value["status"] in ACTIVE or alive(value.get("worker_identity")))) or has_active_group(value):
      raise ValueError("Cannot archive before the owned backend has stopped")
    siblings = [job_id]
    finishes = []
    active = set(st.read("active.json", []))
    indexed = st.session(value["session_id"])["jobs"]
    for other_id in dict.fromkeys([job_id, *indexed, *active]):
      # Old settled attempts can be collected while their session index still references them.
      other = st.read("job-" + st.key(other_id) + ".json")
      if other is None and other_id in active:
        raise ValueError("Active job record is unavailable; defer thread cleanup")
      if other is None or other.get("thread_id") != thread_id:
        continue
      if other_id != job_id and (other.get("session_id") != value["session_id"] or other.get("status") in ACTIVE
          or alive(other.get("worker_identity")) or has_active_group(other)):
        raise ValueError("Another job is still using this thread or its ownership conflicts")
      if other_id != job_id:
        siblings.append(other_id)
      # Stale failed/cancelled resumes can carry the previous thread ID without
      # starting a turn. Their later finish must never mask direct user activity.
      end = other.get("execution_finished_at") or other.get("finished_at")
      if type(end) in (float, int) and end > 0 and (not other.get("resume_job") or other.get("turn_id")):
        finishes.append(end)
    receipt = {"status": "archiving", "thread_id": thread_id, "started_at": time.time()}
    receipt["codex_home"] = str(home)
    st.update_job(job_id, codex_session=receipt)
    try:
      mark_helper(job_id, True)
      def registered(pid: int) -> None:
        mark_helper(job_id, False, identity(pid, include_zombies=True))
      try:
        connection = CodexRPC(value["provider"]["command"], on_spawn=registered)
      except (PermissionError, FileNotFoundError):
        mark_helper(job_id, False)
        raise
      with connection as rpc:
        before = rpc.call("thread/read", {"threadId": thread_id})["thread"]
        # Codex 0.164 can relabel originator to codex_vscode on resume; the explicit
        # threadSource tag survives. Legacy jobs predate the tag and use originator.
        if before.get("id") != thread_id:
          raise ValueError("Codex thread/read returned a different thread id; leave it untouched")
        before_path = Path(before.get("path") or "").resolve()
        if not any(before_path.is_relative_to(home / part) for part in ("sessions", "archived_sessions")):
          raise ValueError("Codex returned a rollout outside the recorded profile")
        if not ownership(before, value["session_id"], thread_id):
          raise ValueError("Thread originator is not this plugin; leave it untouched")
        if before.get("status", {}).get("type") == "active":
          raise ValueError("Codex reports an active thread; leave it untouched")
        if not is_archived(before):
          if not finishing:
            updated = before.get("updatedAt")  # Codex v2 epoch seconds.
            if not finishes or type(updated) not in (float, int) or updated <= 0:
              raise ValueError("Codex last activity or Delegate finish is unconfirmed; defer historical archive")
            if updated > max(finishes) + 2:
              raise ValueError("Codex thread changed after the last owned execution; leave it visible")
          rpc.call("thread/archive", {"threadId": thread_id})
        after = rpc.call("thread/read", {"threadId": thread_id})["thread"]
        if (after.get("id") != thread_id or not is_archived(after)
            or not Path(after["path"]).resolve().is_relative_to(home / "archived_sessions")):
          raise RuntimeError("Archive readback did not confirm archived_sessions path")
      receipt.update(status="archived", completed_at=time.time(), archive_path=after["path"],
                     results_preserved=True, recoverable=True)
    except Exception as exc:
      receipt.update(status="pending", error=str(exc))
      current = st.job(job_id)
      if current["status"] in ACTIVE and has_active_group(current):
        st.update_job(job_id, codex_session=receipt, status="orphaned",
                      error="Archive backend cleanup unconfirmed; resume is blocked")
      else:
        st.update_job(job_id, codex_session=receipt)
      raise
    # Ignore terminal siblings collected by retention during the RPC.
    with st.locked():
      for other_id in siblings:
        name = "job-" + st.key(other_id) + ".json"
        other = st.read(name)
        if other and other.get("thread_id") == thread_id and other.get("session_id") == value["session_id"]:
          st.write(name, {**other, "codex_session": receipt})
    return receipt
