"""Versioned, retryable handoffs to am; neither component owns the other's task state."""
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
import fcntl
import hashlib
import hmac
import json
import os
import subprocess
import time

import storage as st
from lifecycle import ACTIVE


@contextmanager
def am_store_lock(am_root: str | Path) -> Iterator[None]:
  """Acquire AM's advisory store lock before ``st.locked()`` to serialize epoch fencing."""
  lock_file = Path(am_root).expanduser().resolve() / ".lock"
  with lock_file.open("a+", encoding="utf-8") as handle:
    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
    try:
      yield
    finally:
      fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _orca_index_key(root: Path, am_task_id: str) -> str:
  """Return stable index key for an ``(am_root, am_task_id)`` Orca bot container."""
  return hashlib.sha256((str(root.resolve()) + ":" + am_task_id).encode("utf-8")).hexdigest()[:32]


def _resolve_am_root(am_root: str) -> Path:
  """Resolve canonical AM store directory from explicit arg or ``am where``."""
  if not am_root:
    am_root = subprocess.run(["am", "where"], capture_output=True, text=True, check=True, timeout=5).stdout.strip()
  root = Path(am_root).expanduser().resolve()
  if not (root / "config.json").is_file():
    raise ValueError("Requires an existing am store")
  return root


def _read_am_json(path: Path) -> dict[str, Any]:
  """Read a regular AM JSON file safely."""
  if not path.is_file() or path.is_symlink():
    raise ValueError(f"Missing AM record: {path.name}")
  value = json.loads(path.read_text(encoding="utf-8"))
  if not isinstance(value, dict):
    raise ValueError(f"Invalid AM record: {path.name}")
  return value


def _lease_is_live(lease: dict[str, Any], expected_epoch: int) -> bool:
  """Verify an AM lease matches ``expected_epoch`` and has not expired."""
  if type(lease.get("lease_epoch")) is not int or lease.get("lease_epoch") != expected_epoch:
    return False
  raw_exp = lease.get("expires")
  if not isinstance(raw_exp, str) or not raw_exp:
    return False
  try:
    expires = datetime.fromisoformat(raw_exp)
  except ValueError:
    return False
  now_dt = datetime.now(timezone.utc) if expires.tzinfo else datetime.now()
  return expires > now_dt


def verify_am_claim(root: Path, am_task_id: str, claim_token: str) -> int:
  """Verify ``claim_token`` against the AM task record and its live lease; return ``lease_epoch``."""
  st.key(am_task_id)
  if not isinstance(claim_token, str) or not claim_token.strip():
    raise ValueError("Adopt requires claim_token from `am orca resume --claim`")
  task_doc = _read_am_json(root / "tasks" / (am_task_id + ".json"))
  epoch = task_doc.get("lease_epoch")
  expected_hash = task_doc.get("claim_token_sha256") or ""
  if type(epoch) is not int or epoch < 1 or not isinstance(expected_hash, str) or not expected_hash:
    raise ValueError("AM task has no active claimable lease epoch")
  actual_hash = hashlib.sha256(claim_token.strip().encode("utf-8")).hexdigest()
  if not hmac.compare_digest(actual_hash, expected_hash):
    raise ValueError("Invalid claim_token for AM task")
  lease_doc = _read_am_json(root / "leases" / (am_task_id + ".json"))
  if not _lease_is_live(lease_doc, epoch):
    raise ValueError("AM lease is expired or epoch has advanced")
  return epoch


def is_adopted(session_id: str, job: dict[str, Any]) -> dict[str, Any] | None:
  """Return verified adoption metadata when ``session_id`` legitimately adopted ``job``."""
  if not session_id or not isinstance(job, dict) or not job.get("id"):
    return None
  rec = (st.session(session_id).get("adopted_jobs") or {}).get(job["id"])
  if not isinstance(rec, dict):
    return None
  if rec.get("origin_session_id") != job.get("session_id"):
    return None
  return rec


def verify_live_adopt_epoch(
  session_id: str,
  job: dict[str, Any],
  *,
  expected_am_root: str | Path | None = None,
) -> bool:
  """Confirm an adopter still holds the current live AM ``lease_epoch`` for ``job``."""
  rec = is_adopted(session_id, job)
  if not rec:
    return False
  try:
    root = Path(str(rec["am_root"])).resolve()
    if expected_am_root is not None and root != Path(expected_am_root).expanduser().resolve():
      return False
    am_task_id = st.key(str(rec["am_task_id"]))
    epoch = rec.get("lease_epoch")
    if type(epoch) is not int or epoch < 1:
      return False
    task_doc = _read_am_json(root / "tasks" / (am_task_id + ".json"))
    if task_doc.get("lease_epoch") != epoch:
      return False
    lease_doc = _read_am_json(root / "leases" / (am_task_id + ".json"))
    return _lease_is_live(lease_doc, epoch)
  except (OSError, ValueError, KeyError, TypeError):
    return False


def job_view_for_caller(job: dict[str, Any], session_id: str) -> dict[str, Any]:
  """Return a non-persistable caller-scoped view when rendering responses for an adopter."""
  if job.get("session_id") == session_id:
    return job
  import result_delivery
  view = {**job, "session_id": session_id, "origin_session_id": job.get("session_id"), "_view": True}
  for field in ("collected_at", "collection_source", "result_delivery", "wait_count", "parent_polls"):
    view.pop(field, None)
  digest, _, complete = result_delivery.proof(view)
  entry = (job.get("adopted_collections") or {}).get(session_id) or {}
  if entry.get("sha256") == digest:
    view["result_delivery"] = entry
    if complete:
      view.update(collected_at=entry.get("collected_at"), collection_source=entry.get("collection_source"))
  return view


def _register_orca_binding_locked(session_id: str, root: Path, am_task_id: str) -> dict[str, Any]:
  """Persist independent ``orca_binding`` and update ``orca-bot-index.json`` (caller holds ``st.locked()``)."""
  state = st.session(session_id)
  if state.get("am_bindings"):
    raise ValueError("Task-scoped am_bindings exist; refusing session-wide orca_binding")
  binding = {"root": str(root), "task_id": am_task_id}
  existing = state.get("orca_binding")
  if existing and (existing.get("root") != binding["root"] or existing.get("task_id") != binding["task_id"]):
    raise ValueError("Session already has an orca_binding to a different AM task")
  state["orca_binding"] = {**binding, "bound_at": existing.get("bound_at", time.time()) if existing else time.time()}
  orca_sid = os.environ.get("ORCA_AGENT_SESSION_ID", "").strip()
  if orca_sid:
    state["orca_session_id"] = orca_sid
  st.save_session(session_id, state)

  idx = st.read("orca-bot-index.json", {})
  if not isinstance(idx, dict):
    idx = {}
  ikey = _orca_index_key(root, am_task_id)
  entry = idx.get(ikey) if isinstance(idx.get(ikey), dict) else {"root": str(root), "task_id": am_task_id, "sessions": []}
  sessions = [s for s in entry.get("sessions", []) if isinstance(s, str)]
  if session_id not in sessions:
    sessions.append(session_id)
  entry["sessions"] = sessions[-32:]
  entry["updated_at"] = time.time()
  idx[ikey] = entry
  st.write("orca-bot-index.json", idx)
  return state["orca_binding"]


def _eligible_jobs_for_origin(origin_sid: str, root: Path, am_task_id: str) -> list[str]:
  """Return job IDs owned by ``origin_sid`` that strictly belong to ``(root, am_task_id)``."""
  origin = st.read("session-" + st.key(origin_sid) + ".json")
  if not isinstance(origin, dict):
    return []
  root_str = str(root)
  all_jobs = [j for j in origin.get("jobs", []) if isinstance(j, str)]
  # 1. If scoped am_bindings exist, always enforce scoped boundaries (never widen via session-wide fallback).
  if origin.get("am_bindings"):
    matched_scopes = [
      b for b in (origin.get("am_bindings") or {}).values()
      if isinstance(b, dict) and b.get("root") == root_str and b.get("task_id") == am_task_id
    ]
    if not matched_scopes:
      return []
    selected: list[str] = []
    for jid in all_jobs[-100:]:
      j = st.read("job-" + st.key(jid) + ".json")
      if not isinstance(j, dict) or j.get("session_id") != origin_sid:
        continue
      for sc in matched_scopes:
        if j.get("task_id") == sc.get("delegate_task_id") and (
          not sc.get("work_item") or j.get("work_item") == sc.get("work_item")
        ):
          selected.append(jid)
          break
    return selected
  # 2. Dedicated orca_binding or session-wide am_binding -> all jobs of origin_sid
  ob = origin.get("orca_binding")
  if isinstance(ob, dict) and ob.get("root") == root_str and ob.get("task_id") == am_task_id:
    return all_jobs[-100:]
  ab = origin.get("am_binding")
  if isinstance(ab, dict) and ab.get("root") == root_str and ab.get("task_id") == am_task_id:
    return all_jobs[-100:]
  return []


def adopt(session_id: str, am_task_id: str, claim_token: str, am_root: str = "") -> dict[str, Any]:
  """Adopt jobs from prior sessions bound to the same Orca bot AM task after lease verification.

  Does not automatically register a session-wide ``orca_binding`` on ``session_id`` so adopting
  never widens publish visibility of unrelated jobs belonging to ``session_id``.
  """
  if os.environ.get("DELEGATE_WORKER"):
    raise ValueError("Delegated workers cannot adopt jobs")
  safe_sid = st.key(session_id)
  st.key(am_task_id)
  root = _resolve_am_root(am_root)

  adopted_ids: list[str] = []
  active_ids: list[str] = []
  uncollected_ids: list[str] = []
  with am_store_lock(root):
    epoch = verify_am_claim(root, am_task_id, claim_token)
    candidate_origins: list[str] = []
    idx = st.read("orca-bot-index.json", {})
    if isinstance(idx, dict):
      entry = idx.get(_orca_index_key(root, am_task_id))
      if isinstance(entry, dict):
        for sid in entry.get("sessions", []):
          if isinstance(sid, str) and sid != safe_sid and sid not in candidate_origins:
            candidate_origins.append(sid)
    pkt_dir = root / "integrations" / "delegate" / am_task_id
    if pkt_dir.is_dir():
      for path in sorted(pkt_dir.glob("*.json")):
        if path.name == "index.json" or path.is_symlink():
          continue
        try:
          pkt = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
          continue
        if isinstance(pkt, dict) and isinstance(pkt.get("session_id"), str):
          sid = pkt["session_id"]
          if sid != safe_sid and sid not in candidate_origins:
            candidate_origins.append(sid)

    with st.locked():
      state = st.session(safe_sid)
      adopted_map = state.setdefault("adopted_jobs", {})
      for origin_sid in candidate_origins:
        try:
          st.key(origin_sid)
        except ValueError:
          continue
        for jid in _eligible_jobs_for_origin(origin_sid, root, am_task_id):
          safe_jid = st.key(jid)
          job = st.read("job-" + safe_jid + ".json")
          if not isinstance(job, dict) or job.get("session_id") != origin_sid:
            continue
          adopted_map[safe_jid] = {
            "origin_session_id": origin_sid,
            "am_root": str(root),
            "am_task_id": am_task_id,
            "lease_epoch": epoch,
            "adopted_at": time.time(),
          }
          trail = job.setdefault("adopted_by", [])
          if not any(isinstance(t, dict) and t.get("session_id") == safe_sid and t.get("lease_epoch") == epoch for t in trail):
            trail.append({"session_id": safe_sid, "lease_epoch": epoch, "adopted_at": time.time()})
            st.write("job-" + safe_jid + ".json", job)
          adopted_ids.append(safe_jid)
          if job.get("status") in ACTIVE - {"orphaned"}:
            active_ids.append(safe_jid)
          elif not job_view_for_caller(job, safe_sid).get("collected_at"):
            uncollected_ids.append(safe_jid)
      st.save_session(safe_sid, state)

  return {
    "linked": True,
    "am_root": str(root),
    "am_task_id": am_task_id,
    "lease_epoch": epoch,
    "sessions_scanned": len(candidate_origins),
    "adopted_jobs": adopted_ids,
    "active_jobs": active_ids,
    "uncollected_jobs": uncollected_ids,
  }


def _sync(session_id: str, scope: str = "") -> dict[str, Any]:
  """Persist the newest snapshot before attempting delivery; failures remain retryable."""
  safe_sid = st.key(session_id)
  with st.locked():
    state = st.session(safe_sid)
    binding = state.get("am_bindings", {}).get(scope) if scope else state.get("am_binding")
    if not binding:
      return {"linked": False}
    jobs = []
    selected = [jid for jid in state["jobs"] if not scope or (
      st.job(jid).get("task_id") == binding["delegate_task_id"] and
      (not binding.get("work_item") or st.job(jid).get("work_item") == binding["work_item"]))]
    for jid in selected[-100:]:
      safe_jid = st.key(jid)
      j = st.job(safe_jid)
      archive = j.get("agy_session") or j.get("cli_session") or j.get("codex_session") or {}
      archive = archive if isinstance(archive, dict) else {}
      jobs.append({k: j.get(k) for k in ("id", "task_id", "work_item", "status", "model", "effort", "permissions",
        "failure_kind", "review", "review_evidence", "collected_at", "source_cwd", "cwd", "base_commit", "resume_job",
        "git_commit")}
        | ({"subject_verdict": j["subject_verdict"], "subject_evidence": str(j.get("subject_evidence") or "")[:1000]}
           if "subject_verdict" in j else {})
        | {"record_path": str(st.root() / ("job-" + safe_jid + ".json")),
           "review_evidence": str(j.get("review_evidence") or "")[:1000],
           "acceptance": str(j.get("acceptance", ""))[:500],
           "error": str(j.get("error") or "")[:1000],
           "conversation": {k:v for k,v in archive.items()
                            if k in {"status", "archive_path", "recoverable"}},
           "execution_terminal": j["status"] not in ACTIVE})
    source = hashlib.sha256((str(st.root().resolve()) + ":" + safe_sid + (":" + scope if scope else "")).encode()).hexdigest()
    packet = {"schema_version": 1, "source_id": source, "session_id": safe_sid,
              "am_task_id": binding["task_id"], "next_step": state.get("handoff_steps", {}).get(scope, "") if scope else state.get("handoff_next", ""), "jobs": jobs,
              "jobs_total": len(selected), "jobs_omitted": max(0, len(selected) - len(jobs)),
              "session_record_path": str(st.root() / ("session-" + safe_sid + ".json"))}
    while len(json.dumps(packet)) > 900_000 and packet["jobs"]:
      packet["jobs"].pop(0)
      packet["jobs_omitted"] += 1
    name = "handoff-" + safe_sid + ("-" + st.key(scope) if scope else "") + ".json"
    outbox = st.read(name, {})
    prior = outbox.get("packet", {})
    if {k:v for k,v in prior.items() if k != "revision"} != packet:
      packet["revision"] = prior.get("revision", 0) + 1
      outbox = {"packet": packet, "acked_revision": outbox.get("acked_revision", 0)}
      st.write(name, outbox)
    else:
      packet = prior
    if outbox.get("acked_revision", 0) >= packet["revision"]:
      return {"linked": True, "delivered": True, "revision": packet["revision"]}
  try:
    proc = subprocess.run(["am", "--root", binding["root"], "delegate", "import"],
      input=json.dumps(packet), text=True, capture_output=True, timeout=5, check=True)
    ack = json.loads(proc.stdout)
    if (ack.get("source_id") != source or ack.get("am_task_id") != binding["task_id"]
        or ack.get("revision", 0) < packet["revision"]):
      raise ValueError("am did not acknowledge this snapshot")
    error = None
  except (OSError, subprocess.SubprocessError, ValueError) as exc:
    error = type(exc).__name__  # Never copy subprocess stdout/credentials into hooks.
  with st.locked():
    current = st.read(name)
    if not error:
      current["acked_revision"] = max(current.get("acked_revision", 0), packet["revision"])
    current["last_error"] = error
    current["last_attempt_at"] = time.time()
    st.write(name, current)
  return {"linked": True, "delivered": error is None, "revision": packet["revision"],
          "error": error, "record_path": str(st.root() / name)}


def sync(session_id: str) -> dict[str, Any]:
  """Sync legacy and individually scoped bindings without merging unrelated tasks."""
  result = _sync(session_id)
  scopes = st.session(session_id).get("am_bindings", {})
  if scopes:
    result["scopes"] = {key: _sync(session_id, key) for key in scopes}
    legacy_ok = not result.get("linked") or result.get("delivered", False)
    result["linked"] = True
    result["delivered"] = legacy_ok and all(v.get("delivered", False) for v in result["scopes"].values())
  return result


def link(session_id: str, action: str = "report", am_task_id: str = "", am_root: str = "",
         next_step: str = "", delegate_task_id: str = "", work_item: str = "",
         claim_token: str = "") -> dict[str, Any]:
  """Bind a session to an existing am task, adopt Orca bot jobs, or export/read its handoff."""
  st.key(session_id)
  if action in {"orca-bind", "adopt"} and (delegate_task_id or work_item):
    raise ValueError("Orca actions do not accept task scope arguments. Use bind for scoped handoff.")
  if action == "orca-bind":
    if os.environ.get("DELEGATE_WORKER"):
      raise ValueError("Delegated workers cannot register an Orca binding")
    st.key(am_task_id)
    root = _resolve_am_root(am_root)
    if not (root / "tasks" / (am_task_id + ".json")).is_file():
      raise ValueError("orca-bind requires an existing am task")
    with st.locked():
      binding = _register_orca_binding_locked(session_id, root, am_task_id)
    return {"linked": True, "orca_binding": binding}
  if action == "adopt":
    return adopt(session_id, am_task_id, claim_token, am_root=am_root)
  scope = ""
  if work_item and not delegate_task_id:
    raise ValueError("work_item requires delegate_task_id")
  if delegate_task_id:
    task = st.read("task-" + st.key(delegate_task_id) + ".json")
    if not task or task["session_id"] != session_id:
      raise ValueError("Task does not belong to this session")
    if work_item:
      st.key(work_item)
    scope = hashlib.sha256((delegate_task_id + ":" + work_item).encode()).hexdigest()[:24]
  if action == "bind":
    st.key(am_task_id)
    if not am_root:
      am_root = subprocess.run(["am", "where"], capture_output=True, text=True, check=True, timeout=5).stdout.strip()
    root = Path(am_root).expanduser().resolve()
    if not (root / "config.json").is_file() or not (root / "tasks" / (am_task_id + ".json")).is_file():
      raise ValueError("Bind requires an existing am store and task")
    with st.locked():
      state = st.session(session_id)
      binding = {"root": str(root), "task_id": am_task_id}
      if scope:
        if state.get("am_binding") or state.get("orca_binding"):
          raise ValueError("Legacy session binding exists; use a new session for task-scoped links")
        for prior in state.get("am_bindings", {}).values():
          if prior["delegate_task_id"] == delegate_task_id and (not prior.get("work_item") or not work_item or prior["work_item"] == work_item):
            if prior.get("work_item", "") != work_item or prior["task_id"] != am_task_id or prior["root"] != str(root):
              raise ValueError("Overlapping task scopes cannot target different am tasks")
        binding.update(delegate_task_id=delegate_task_id, work_item=work_item)
        existing = state.setdefault("am_bindings", {}).get(scope)
        if existing and existing != binding:
          raise ValueError("This task scope is already bound")
        state["am_bindings"][scope] = binding
      elif state.get("am_bindings"):
        raise ValueError("Task-scoped links exist; do not add a session-wide binding")
      elif state.get("am_binding") and state["am_binding"] != binding:
        raise ValueError("Session already linked; use a new session for a different am task")
      if not scope:
        state["am_binding"] = binding
      st.save_session(session_id, state)
  elif action == "next":
    if not next_step.strip() or len(next_step) > 4000:
      raise ValueError("Provide a bounded next step; it is recorded, never executed")
    with st.locked():
      state = st.session(session_id)
      if scope:
        state.setdefault("handoff_steps", {})[scope] = next_step
      else:
        state["handoff_next"] = next_step
      st.save_session(session_id, state)
  elif action not in {"report", "sync"}:
    raise ValueError("action must be bind/next/report/sync")
  result = _sync(session_id, scope) if scope else sync(session_id)
  if action == "report":
    result["snapshot"] = st.read("handoff-" + st.key(session_id) + ("-" + st.key(scope) if scope else "") + ".json", {}).get("packet")
  return result
