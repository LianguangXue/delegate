"""Leased, process-verified waiters; a live waiter is not result collection or acceptance."""
from typing import Any
from pathlib import Path
import os
import time
import uuid

import storage as st
from lifecycle import ACTIVE, alive, identity, reconcile
import delivery
import handoff
import hosts
import result_delivery

LEASE_SECONDS = 30


def parent_mode() -> str:
  """Recognize a one-shot Claude ancestor without recording its arguments or environment."""
  pid = os.getppid()
  for _ in range(8):
    try:
      path = Path(f"/proc/{pid}")
      with (path / "cmdline").open("rb") as stream:
        argv = [p.decode(errors="replace") for p in stream.read(65536).split(b"\0") if p]
      fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
      claude = any(Path(p).name in {"claude", "claude.exe"} or
        p.endswith("/@anthropic-ai/claude-code/cli.js") for p in argv[:2])
      if claude:
        if not any(p in {"-p", "--print"} or p.startswith("--print=") for p in argv):
          return "interactive"
        if any(argv[i:i+2] == ["--input-format", "stream-json"] for i in range(len(argv))) or "--input-format=stream-json" in argv:
          return "streaming"
        return "one-shot"
      pid = int(fields[1])
      if pid <= 1:
        break
    except (OSError, ValueError, IndexError):
      break
  return "unknown"


def live(job: dict[str, Any], *, session_id: str | None = None) -> list[dict[str, Any]]:
  """Require both a fresh heartbeat and the original boot/start/PID, never just a flag."""
  now = time.time()
  origin_sid = job.get("origin_session_id") or job.get("session_id")
  result = []
  for token, row in (job.get("completion_waiters") or {}).items():
    if row.get("status") != "watching" or not 0 <= now - row.get("heartbeat_at", 0) <= LEASE_SECONDS:
      continue
    if session_id is not None and (row.get("session_id") or origin_sid) != session_id:
      continue
    try:
      verified = alive(row.get("identity"))
    except OSError:
      verified = False
    if verified:
      result.append({"token": token, **row})
  return result


def defers_stop(job: dict[str, Any], *, session_id: str | None = None) -> bool:
  """Keep required work open only for explicit notification mode with a viable origin waiter."""
  origin_sid = job.get("origin_session_id") or job.get("session_id")
  target_sid = session_id or job.get("session_id")
  if target_sid != origin_sid:
    return False
  return job.get("completion_mode") == "notify" and any(
    row.get("kind") in {"claude-asyncRewake", "host-background"} and row.get("parent_mode") in {"interactive", "streaming"}
    for row in live(job, session_id=origin_sid))


def register(job_id: str, kind: str, *, session_id: str = "") -> str:
  """Register only this process; callers already validated the owning session/job."""
  token = uuid.uuid4().hex
  record = identity(os.getpid())
  mode = parent_mode()
  if not record:
    raise ValueError("Cannot verify completion waiter process identity")
  with st.locked():
    job = st.job(job_id)
    owner_sid = session_id or job.get("session_id", "")
    rows = {row["token"]: {k: v for k, v in row.items() if k != "token"} for row in live(job)}
    same_session = [r for r in rows.values() if (r.get("session_id") or job.get("session_id")) == owner_sid]
    if len(same_session) >= 8:
      raise ValueError("This job already has eight live completion waiters; use the existing waiter")
    if len(rows) >= 32:
      raise ValueError("This job already has too many live completion waiters across sessions")
    rows[token] = {"identity": record, "kind": kind, "parent_mode": mode, "session_id": owner_sid,
                   "status": "watching", "heartbeat_at": time.time(), "started_at": time.time()}
    job["completion_waiters"] = rows
    st.write("job-" + job_id + ".json", job)
  return token


def heartbeat(job_id: str, token: str) -> None:
  """Refresh only this waiter's lease without changing unrelated job fields."""
  with st.locked():
    job = st.job(job_id)
    row = (job.get("completion_waiters") or {}).get(token)
    if row and row.get("status") == "watching":
      row["heartbeat_at"] = time.time()
      st.write("job-" + job_id + ".json", job)


def close(job_id: str, token: str) -> None:
  """Remove this waiter's lease on completion, cancellation or broken output."""
  with st.locked():
    job = st.job(job_id)
    if token in (job.get("completion_waiters") or {}):
      job["completion_waiters"].pop(token)
      st.write("job-" + job_id + ".json", job)


def describe(job: dict[str, Any]) -> dict[str, Any]:
  """Expose a usable waiter command and honest delivery/collection status."""
  caller_sid = job["session_id"]
  host = st.session(caller_sid).get("host_kind", "claude")
  suffix = " " + host if host in hosts.NATIVE_HOSTS else ""
  watchers = live(job, session_id=caller_sid)
  return {"mode": job.get("completion_mode", "wait"), "watcher_active": bool(watchers),
    "watchers": [{"kind": r["kind"], "parent_mode": r.get("parent_mode"),
                  "pid": r["identity"]["pid"], "heartbeat_at": r["heartbeat_at"]} for r in watchers],
    "stop_may_defer": defers_stop(job, session_id=caller_sid),
    "wait_command": "delegate-agent wait" + suffix,
    "wait_stdin": {"session_id": caller_sid, "job_id": job["id"], "background": True},
    "delivery_scope": "Claude asyncRewake or host background-task completion while the session remains running; closed sessions replay pending notices",
    "instruction": "Run wait_command with wait_stdin through the host background-command facility; it does not collect or accept results"}


def wait(payload: dict[str, Any]) -> dict[str, Any]:
  """Wait in code for arbitrarily long jobs, returning a notice rather than falsely collecting output."""
  import service
  background = payload.get("background", False)
  if type(background) is not bool:
    raise ValueError("wait background must be a boolean")
  sid, jid = payload["session_id"], payload["job_id"]
  if background:
    hosts.check(payload)
  # Reuse the public ownership checks before registering a real waiter.
  service.jobs(sid, "watch" if background else "status", jid)
  token = register(jid, "host-background" if background else "foreground", session_id=sid)
  last_heartbeat = 0.0
  try:
    while True:
      job = reconcile(jid)
      if job["status"] not in ACTIVE - {"orphaned"}:
        _, _, complete = result_delivery.proof(handoff.job_view_for_caller(job, sid))
        return {"id": jid, "session_id": sid, "status": job["status"],
          "notification": "Delegate finished; collect its result and validate the evidence before acceptance",
          "needs_result": not complete, "next_result_call": {
            "name": "delegate_job", "arguments": {"session_id": sid, "job_id": jid, "action": "result", "result_view": "auto"}}}
      if background and (warning := delivery.claim_parent_deadline(job, sid, hosts.caller_host())):
        return {"id": jid, "session_id": sid, "status": "running", "needs_result": False,
          "parent_deadline_warning": warning, "notification": delivery.parent_deadline_notice(jid, sid, warning),
          "next_wait_stdin": {"session_id": sid, "job_id": jid, "background": True}}
      if time.monotonic() - last_heartbeat >= 10:
        heartbeat(jid, token)
        last_heartbeat = time.monotonic()
      time.sleep(1)
  finally:
    close(jid, token)
