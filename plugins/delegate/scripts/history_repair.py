"""Repair terminal Delegate conversations from its task index without listing native chats."""
import sqlite3
import subprocess
import threading
import time

import lifecycle
import storage as st
import thread_cleanup

TERMINAL = {"completed", "cancelled", "failed", "timed_out"}


def pending_receipt(job: dict) -> bool:
  """Retain the job's ownership proof while archival is explicitly outstanding."""
  kind = (job.get("provider") or {}).get("kind") if isinstance(job.get("provider"), dict) else None
  field = {"codex":"codex_session","claude":"cli_session","anthropic":"cli_session","antigravity":"agy_session"}.get(kind)
  if not field or job.get("retention_state") == "tombstone":
    return False
  receipt = job.get(field)
  if isinstance(receipt, dict):
    return receipt.get("status") in {"pending", "archiving", "restoring", "restored"}
  if kind == "codex" and job.get("thread_id") and job.get("codex_home") and not job.get("resume_job"):
    return True  # A new native thread can outlive failure before the first inference.
  return bool(job.get("thread_id") or job.get("agy_history_origin")) and job.get("inference_state") != "not_started"


def needs_archive(job: dict) -> bool:
  """Check the provider receipt without opening a backend or spending quota."""
  if job.get("status") not in TERMINAL or job.get("retention_state") == "tombstone":
    return False
  if (job.get("phase") == "runtime-preflight" or (job.get("recovery") or {}).get("action") ==
      "use_current_cli_or_new_session" or
      ((job.get("execution_environment") or {}).get("preflight") or {}).get("status") == "blocked"):
    return False
  provider = job.get("provider") or {}
  kind = provider.get("kind") if isinstance(provider, dict) else None
  if kind == "antigravity":
    import agy_worker
    return agy_worker.needs_archive(job)
  if not job.get("thread_id"):
    return False
  if kind == "codex":
    return thread_cleanup.needs_archive(job)
  if kind in {"claude", "anthropic"}:
    import cli_history
    return cli_history.needs_archive(job)
  return False


def repair(jobs: list[str] | None = None, *, apply: bool = False, tasks: int = 30,
           cursor: dict | None = None, limit: int | None = None) -> dict:
  """Inspect explicit job IDs or walk retained task references newest first, with a resumable bounded cursor."""
  if not 1 <= tasks <= 1000:
    raise ValueError("--tasks must be 1..1000")
  report = {"apply": apply, "inspected": 0, "candidates": [], "archived": [], "deferred": [], "next": None}

  busy_threads = set()
  for active_id in st.read("active.json", []):
    row = st.read("job-" + st.key(active_id) + ".json") or {}
    if row.get("thread_id") and row.get("status") in lifecycle.ACTIVE:
      busy_threads.add(row["thread_id"])

  def inspect(jid, task=None):
    report["inspected"] += 1
    try:
      job = st.read("job-" + st.key(jid) + ".json")
      if not job or job.get("id") != jid or (task and
          (job.get("session_id"),job.get("task_id")) != (task.get("session_id"),task.get("id"))):
        return
      if not needs_archive(job):
        return
      if job.get("thread_id") in busy_threads:
        report["deferred"].append({"id": jid, "reason": "another attempt is using this conversation"})
        return
      if lifecycle.process_scope(job) not in {"local", "rebooted"}:
        report["deferred"].append({"id": jid, "reason": "owning host or PID namespace unconfirmed"})
        return
      if lifecycle.alive(job.get("worker_identity")) or lifecycle.has_active_group(job):
        report["deferred"].append({"id": jid, "reason": "worker or helper still active"})
        return
      report["candidates"].append(jid)
      if apply:
        result = thread_cleanup.archive(jid)
        if result.get("status") == "archived":
          report["archived"].append(jid)
        else:
          report["deferred"].append({"id":jid, "reason":str(result.get("status"))})
    except (KeyError, OSError, RuntimeError, ValueError, TypeError, AttributeError, sqlite3.Error, subprocess.SubprocessError) as exc:
      report["deferred"].append({"id": jid, "reason": str(exc)[:220]})

  if jobs:
    for jid in dict.fromkeys(jobs):
      inspect(jid)
    return report
  ids = list(reversed(st.read("task-index.json", [])[-tasks:]))
  if cursor and cursor.get("task") in ids:
    ids = ids[ids.index(cursor["task"]):]
  reads = 0
  for tid in ids:
    if limit and reads >= limit:
      report["next"] = {"task":tid}
      break
    task = st.read("task-" + st.key(tid) + ".json") or {}
    reads += 1
    if task.get("id") != tid:
      continue
    refs = list(reversed(task.get("jobs", [])))
    if cursor and cursor.get("task") == tid and cursor.get("job") in refs:
      refs = refs[refs.index(cursor["job"]):]
    for jid in refs:
      if limit and reads >= limit:
        report["next"] = {"task":tid, "job":jid}
        return report
      inspect(jid, task)
      reads += 1
  return report


def maintenance(node: str) -> None:
  """Repair in the background so an archive RPC never blocks queue admission or scheduler heartbeat."""
  name = "history-repair-" + st.key(node) + ".json"
  before = {}
  try:
    before = st.read(name) or {}
    result = repair(apply=True, tasks=1000, cursor=before.get("next"), limit=32)
    st.write(name, {"at":time.time(), **result})
  except Exception as exc:
    st.write(name, {"at":time.time(), "next":before.get("next"),
                    "error":str(exc)[:220]})


def start(node: str) -> threading.Thread:
  worker = threading.Thread(target=maintenance, args=(node,), daemon=True, name="conversation-repair")
  worker.start()
  return worker
