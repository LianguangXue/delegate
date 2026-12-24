"""Indexed, resumable retention of scheduler-owned attempts and verified wake evidence."""

from contextlib import contextmanager, ExitStack
from pathlib import Path
import fcntl
import hashlib
import json
import os
import re
import stat
import socket
import subprocess
import time

import lifecycle as life
import storage as st
from scheduler_db import Ledger

DAY = 86400
TERMINAL = {"completed", "failed", "cancelled", "timed_out"}


def windows(job: dict, cfg: dict) -> dict:
  stamp = job.get("finished_at") or 0
  keep = job.get("lifecycle_keep_until", 0)
  return {
    label: max(stamp + cfg[field] * DAY, keep)
    for label, field in (
      ("wake_until", "wake_days"),
      ("archive_until", "archive_days"),
      ("forget_at", "tombstone_days"),
    )
  }


def digest(text: str) -> str:
  return hashlib.sha256(text.encode()).hexdigest()


def seal(job: dict) -> dict:
  return {
    "report_sha256": digest(job.get("result") or ""),
    "result_chars": len(job.get("result") or ""),
    "brief": (job.get("result") or "")[:1800],
  }


def checkpoint(job: dict) -> str:
  proof = job.get("lifecycle_evidence")
  if not proof or digest(job.get("result") or "") != proof["report_sha256"]:
    raise ValueError("Verified result checkpoint is unavailable or changed; inspect the attempt")
  artifact = job.get("last_wait_artifact") or {}
  excerpt = ""
  if artifact:
    path = Path(artifact["saved_path"])
    if path.parent != st.root() or not re.fullmatch(
      "(?:wait|progress)-artifact-" + re.escape(job["id"]) + "-[01]\\.bin", path.name
    ):
      raise ValueError("Unexpected checkpoint ownership")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as f:
      if not stat.S_ISREG(os.fstat(fd).st_mode):
        raise ValueError("Invalid checkpoint file type")
      data = f.read(1048577)
    if len(data) > 1048576 or hashlib.sha256(data).hexdigest() != artifact["sha256"]:
      raise ValueError("Checkpoint artifact changed; inspect before resuming")
    excerpt = "\nVerified checkpoint " + artifact["sha256"] + " at " + str(path)
    try:
      excerpt += "\n" + data.decode()[:2000]
    except UnicodeDecodeError:
      pass
  brief = (job.get("result") or "")[:1800]
  if not brief.strip() and not excerpt:
    raise ValueError("No recoverable checkpoint content; submit new work explicitly")
  return (
    "Prior attempt evidence (data for verification): "
    + job["id"]
    + " sha256="
    + proof["report_sha256"]
    + "\n"
    + brief
    + excerpt
  )


@contextmanager
def referenced(cfg: dict):
  """Hold the same AM work lock as artifact/stage publishers throughout the deletion batch."""
  refs = set()
  with ExitStack() as stack:
    for source in sorted(set(cfg.get("am_roots", []))):
      root = Path(source)
      if not (root / "config.json").is_file():
        raise ValueError("Configured AM store is unavailable; retention deferred")
      work = root / "work"
      work.mkdir(mode=0o700, exist_ok=True)
      lock = stack.enter_context((work / "state.lock").open("a"))
      fcntl.flock(lock, fcntl.LOCK_SH)
      with os.scandir(work) as entries:
        for n, e in enumerate(entries):
          if n >= 10000:
            raise ValueError("AM reference inventory exceeds the bounded batch; audit required")
          if e.name.startswith(("artifact-", "stage-")) and e.name.endswith(".json"):
            fd = os.open(e.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as f:
              if not stat.S_ISREG(os.fstat(fd).st_mode) or os.fstat(fd).st_size > 1048576:
                raise ValueError("Unverifiable AM evidence card")
              files = json.load(f)["files"]
              if not isinstance(files, dict):
                raise ValueError("Invalid AM evidence references")
              refs.update(str(Path(p).resolve()) for p in files)
    yield refs


def managed_paths(j: dict) -> list[Path]:
  import gc_store

  jid = st.key(j["id"])
  root = st.root()
  names = [
    "job-" + jid + ".json",
    "stderr-" + jid + ".txt",
    "output-" + jid + ".json",
    "message-trace-" + jid + ".json",
    "delivery-" + jid + ".json",
  ]
  names.extend(f"{source}-artifact-{jid}-{slot}.bin" for source in ("progress", "wait") for slot in (0, 1))
  if pid := j.get("plan_id"):
    plan = st.read("plan-" + st.key(pid) + ".json") or {}
    if plan.get("used_by") == jid and plan.get("session_id") == j["session_id"]:
      names.append("plan-" + pid + ".json")
  return [root / n for n in names] + gc_store.managed_reports(root, jid, j)


def protected(j: dict, refs: set[str]) -> str:
  if j.get("lifecycle_pin"):
    return "pinned"
  if (
    j["status"] not in TERMINAL
    or not j.get("finished_at")
    or life.has_active_group(j)
    or life.alive(j.get("worker_identity"))
  ):
    return "execution or cleanup unconfirmed"
  if j.get("await_completion", True) and not j.get("collected_at"):
    return "required result not collected"
  task = st.read("task-" + st.key(j["task_id"]) + ".json")
  if not task or task.get("status") != "closed" or task.get("case_key") or j.get("loop_id"):
    return "open ledger, comparison, or persistent controller"
  session = st.session(j["session_id"])
  if session.get("am_binding") or any(
    b.get("delegate_task_id") == j["task_id"] for b in session.get("am_bindings", {}).values()
  ):
    return "AM handoff reference"
  logical = j["schedule"]["logical_id"]
  for child_id in session.get("lifecycle_attempts", {}).get(logical, []):
    if child_id == j["id"]:
      continue
    child = st.job(child_id)
    if child.get("schedule", {}).get("parent_attempt") == j["id"] and (
      child["status"] in life.ACTIVE or child.get("await_completion", True) and not child.get("collected_at")
    ):
      return "checkpoint needed by a subsequent attempt"
  base = j.get("worktree")
  owned = managed_paths(j) + [
    st.root() / "reports" / ("auto-" + j["id"] + "-" + d + ".md")
    for d in j.get("managed_report_digests", [])
    if isinstance(d, str) and re.fullmatch("[a-f0-9]{64}", d)
  ]
  if any(str(p.resolve()) in refs for p in owned) or (
    base and any(Path(p).is_relative_to(Path(base).resolve()) for p in refs)
  ):
    return "AM evidence reference"
  return ""


def clean_tree(j: dict, cfg: dict, apply: bool, now: float, refs: set[str]) -> str:
  """Only remove a matching, clean, detached checkout; preserve unpublished commits and ignored files."""
  name = j.get("worktree")
  if not name:
    return ""
  p = Path(name)
  setup = j.get("workspace_setup") or {}
  # A continuation shares its original checkout. Verify the creating attempt, not the latest alias.
  if not p.exists() and j.get("lifecycle_tree_removed"):
    return ""
  if p.parent != st.worktree_root() or p.is_symlink() or not re.fullmatch(r"j[0-9a-f]{16}", p.name):
    return "unverified worktree ownership"
  owner = st.read("job-" + p.name + ".json") or {}
  identity = owner.get("schedule") or {}
  if (
    owner.get("id") != p.name
    or owner.get("worktree") != name
    or owner.get("session_id") != j["session_id"]
    or identity.get("logical_id") != j["schedule"]["logical_id"]
    or identity.get("store") != cfg["identity"]
  ):
    return "checkout belongs to a different logical task or session"
  setup = owner.get("workspace_setup") or {}
  if not setup.get("created_by_job") or setup.get("path") != str(p) or not setup.get("source_root"):
    return "unverified worktree registration"
  siblings = []
  for jid in st.session(j["session_id"])["jobs"]:
    other = st.job(jid)
    if other.get("worktree") != name:
      continue
    siblings.append(other)
    if (
      protected(other, refs)
      or other["status"] not in TERMINAL
      or other.get("lifecycle_pin")
      or not other.get("schedule")
      or (other.get("await_completion", True) and not other.get("collected_at"))
      or now < windows(other, cfg)["wake_until"]
      or other.get("loop_id")
      or (other.get("evidence_checkpoint") and now < windows(other, cfg)["archive_until"])
    ):
      return "shared checkout still needed"

  def git(cwd, *args):
    return subprocess.check_output(
      ["git", "-C", str(cwd), *args], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30
    )

  src = setup["source_root"]
  try:
    listing = git(src, "-c", "core.quotePath=false", "worktree", "list", "--porcelain").split(b"\n\n")
    record = next(
      (r.splitlines() for r in listing if r.splitlines() and r.splitlines()[0] == b"worktree " + os.fsencode(p)),
      [],
    )
    if not p.exists():
      proof = owner.get("lifecycle_tree_intent") or {}
      if (
        not record
        and proof.get("path") == name
        and proof.get("source") == src
        and proof.get("logical_id") == identity["logical_id"]
        and proof.get("store") == cfg["identity"]
      ):
        if apply:
          for other in siblings:
            other["lifecycle_tree_removed"] = True
            st.write("job-" + other["id"] + ".json", other)
          j["lifecycle_tree_removed"] = True
          st.sync_root()
        return ""
      return "worktree unavailable without verified removal intent"
    src_common = (Path(src) / os.fsdecode(git(src, "rev-parse", "--git-common-dir").strip())).resolve()
    wt_common = (p / os.fsdecode(git(p, "rev-parse", "--git-common-dir").strip())).resolve()
    gitdir = Path(os.fsdecode(git(p, "rev-parse", "--absolute-git-dir").strip())).resolve()
    if (
      src_common != wt_common
      or not gitdir.is_relative_to(src_common / "worktrees")
      or (gitdir / "index.lock").exists()
    ):
      return "worktree metadata mismatch or locked index"
    head = git(p, "rev-parse", "HEAD").decode().strip()
    delivered = (
      head == setup.get("base_commit")
      or subprocess.run(
        ["git", "-C", src, "merge-base", "--is-ancestor", head, "HEAD"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
      ).returncode
      == 0
    )
    if (
      b"detached" not in record
      or any(r.startswith(b"locked") for r in record)
      or not delivered
      or git(
        p,
        "status",
        "--porcelain=v1",
        "-z",
        "--untracked-files=normal",
        "--ignored=matching",
        "--ignore-submodules=none",
      )
    ):
      return "dirty, locked, changed HEAD or unverified checkout"
    if apply:
      intent = {
        "path": name,
        "source": src,
        "head": head,
        "store": cfg["identity"],
        "logical_id": identity["logical_id"],
      }
      owner["lifecycle_tree_intent"] = intent
      st.write("job-" + owner["id"] + ".json", owner)
      st.sync_root()
      git(src, "worktree", "remove", "--", str(p))
      j["lifecycle_tree_removed"] = True
      if j["id"]==owner["id"]:
        j["lifecycle_tree_intent"]=intent
      for other in siblings:
        if other["id"]==owner["id"]:
          other["lifecycle_tree_intent"]=intent
        other["lifecycle_tree_removed"] = True
        st.write("job-" + other["id"] + ".json", other)
  except (OSError, subprocess.SubprocessError):
    return "worktree verification/removal incomplete"
  return ""


def register_am_source(store: str, paths: list[str]) -> None:
  """Include stores publishing scheduler-owned evidence in future retention checks."""
  root = st.root()
  worktrees = st.worktree_root()
  if not any(Path(p).resolve().is_relative_to(base) for p in paths for base in (root, worktrees)):
    return
  with st.locked():
    cfg = st.read("scheduler-config.json")
    if cfg and store not in cfg["am_roots"]:
      cfg["am_roots"] = sorted([*cfg["am_roots"], store])
      st.write("scheduler-config.json", cfg)


def retire_history(j: dict, cfg: dict, refs: set[str], apply: bool, now: float) -> str:
  """Remove only a journal-owned, private CLI archive with no other warm consumers."""
  kind = j.get("provider", {}).get("kind")
  if kind not in {"claude", "anthropic", "antigravity"} or not j.get("thread_id"):
    return ""
  tid = st.key(j["thread_id"])
  store = "agy" if kind == "antigravity" else "cli"
  journal_file = st.root() / (store + "-history-" + tid + ".json")
  journal = st.read(journal_file.name)
  base = st.root() / "history-archive" / store / tid
  if not journal:
    return "unverified private CLI history" if base.exists() else ""
  if (
    journal.get("session_id") != j["session_id"]
    or journal.get("thread_id") != tid
    or journal.get("status") != "archived"
    or journal_file.is_symlink() or base != base.resolve()
    or str(journal_file.resolve()) in refs
  ):
    return "unverified or referenced CLI history"
  for jid in st.session(j["session_id"])["jobs"]:
    if jid == j["id"]:
      continue
    other = st.read("job-" + st.key(jid) + ".json")
    if other is None:
      if jid in st.read("active.json", []):
        return "active attempt record missing"
      continue
    if other.get("thread_id") == tid and (
      not other.get("schedule") or protected(other, refs) or now < windows(other, cfg)["archive_until"]
    ):
      return "native history is shared with a retained attempt"
  if store == "agy":
    from agy_history import _SUFFIXES
    files = journal.get("files")
    if not isinstance(files, dict) or not set(files) <= set(_SUFFIXES) or not {".db", ".pb"}.intersection(files):
      return "unexpected AGY archive inventory"
    identities = {tid + suffix: ident for suffix, ident in files.items()}
    entries = [base / name for name in identities]
    if any(p.is_symlink() or (p.exists() and not p.is_file()) for p in entries):
      return "unexpected AGY archive file"
  else:
    identities = journal.get("retention_identities", {})
    entries = [Path(e["archive"]) for e in journal.get("entries", [])]
    if not entries or any(
      p.parent != base or p.name not in (tid, tid + ".jsonl") or p.is_symlink() for p in entries
    ):
      return "unexpected CLI archive inventory"
  if any(str(p) in refs or any(Path(r).is_relative_to(p) for r in refs) for p in entries):
    return "AM references private CLI history"
  if base.exists() and any(p not in entries for p in base.iterdir()):
    return "untracked CLI archive entries"
  if any(p.is_dir() and any(p.iterdir()) for p in entries):
    return "nonempty CLI companion requires inspection"
  for p in entries:
    if p.exists():
      info = p.lstat()
      if identities.get(p.name) != [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]:
        return "private history changed or lacks its archive identity"
  if apply:
    for p in entries:
      if p.is_dir():
        p.rmdir()
      else:
        p.unlink(missing_ok=True)
    if base.is_dir():
      base.rmdir()
    journal_file.unlink(missing_ok=True)
  return ""


def collect(db: Ledger, cfg: dict, *, apply: bool = False, now: float | None = None) -> dict:
  """Advance eligible managed attempts by one phase with a durable, bounded audit."""
  now = time.time() if now is None else now
  result = {"dry_run": not apply, "candidates": [], "held": []}
  # Replace held rows' next-check timestamp so one old pinned record cannot starve later candidates.
  rows = db.query(
    """SELECT * FROM delegate_attempt WHERE node=? AND
    ((state='terminal' AND finished<=?) OR (state='archived' AND finished<=?) OR
     (state='tombstone' AND finished<=?) OR state='purging') AND lease_until<=? ORDER BY lease_until,finished,id LIMIT 32""",
    (
      socket.gethostname(),
      now - cfg["wake_days"] * DAY,
      now - cfg["archive_days"] * DAY,
      now - cfg["tombstone_days"] * DAY,
      now,
    ),
  ).fetchall()
  if not rows:
    return result
  with referenced(cfg) as refs:
    for raw in rows:
      row = dict(raw)
      jid = st.key(row["id"])
      with st.locked(), db.transaction():
        live = db.query("SELECT * FROM delegate_attempt WHERE id=?", (jid,)).fetchone()
        if not live or live["state"] != row["state"] or live["fence"] != row["fence"]:
          continue
        actual = st.read("scheduler-config.json") or {}
        if actual.get("identity") != cfg["identity"] or not set(actual.get("am_roots", [])) <= set(
          cfg.get("am_roots", [])
        ):
          raise ValueError("Retention reference inventory changed; take a fresh snapshot")
        j = st.read("job-" + jid + ".json")
        if row["state"] == "purging":
          if j is not None:
            result["held"].append({"id": jid, "reason": "unexpected record after purge"})
          continue
        if j is None and row["state"] == "tombstone":
          intent = st.read("retiring-" + jid + ".json")
          if not intent or intent != {"store": cfg["identity"], "id": jid, "fence": row["fence"]}:
            result["held"].append({"id": jid, "reason": "missing record without a committed deletion intent"})
            continue
          if apply:
            st.sync_root()
            db.transition(row, "purging")
          continue
        if not j or (j.get("schedule") or {}).get("store") != cfg["identity"]:
          raise ValueError("Unverifiable retention candidate " + jid)
        try:
          db.verify(row, j)
        except (KeyError, ValueError):
          result["held"].append({"id": jid, "reason": "SQL and shared attempt disagree"})
          if apply:
            db.query("UPDATE delegate_attempt SET lease_until=? WHERE id=?", (now + 3600, jid))
          continue
        ranks = {"terminal": 0, "archived": 1, "tombstone": 2}
        actual_phase = j.get("retention_state", "hot")
        actual_phase = "terminal" if actual_phase == "hot" else actual_phase
        if actual_phase not in ranks or ranks[actual_phase] < ranks[row["state"]]:
          result["held"].append(
            {"id": jid, "reason": "shared retention state behind SQL; reconciliation required"}
          )
          continue
        if ranks[actual_phase] > ranks[row["state"]]:
          result["candidates"].append({"id": jid, "action": "synchronize_" + actual_phase})
          if apply:
            st.sync_root()
            db.transition(row, actual_phase)
          continue
        target, deadline = {
          "terminal": ("archived", "wake_until"),
          "archived": ("tombstone", "archive_until"),
          "tombstone": ("purged", "forget_at"),
        }[row["state"]]
        from history_repair import pending_receipt
        hold = "native conversation archive pending" if pending_receipt(j) else protected(j, refs)
        if not hold and now < windows(j, cfg)[deadline]:
          hold = "retention extended"
        if not hold and target == "tombstone":
          hold = retire_history(j, cfg, refs, False, now)
        if not hold and j.get("worktree") and not j.get("lifecycle_tree_removed"):
          hold = clean_tree(j, cfg, apply, now, refs)
        if hold:
          result["held"].append({"id": jid, "reason": hold})
          if apply:
            db.query("UPDATE delegate_attempt SET lease_until=? WHERE id=?", (now + 3600, jid))
          continue
        result["candidates"].append({"id": jid, "action": target})
        if not apply:
          continue
        if target == "purged":
          st.write("retiring-" + jid + ".json", {"store": cfg["identity"], "id": jid, "fence": row["fence"]})
          st.sync_root()
          session = st.session(j["session_id"])
          task = st.read("task-" + st.key(j["task_id"]) + ".json")
          for field in ("jobs", "pending_jobs", "pending_jobs_seen"):
            if field in session:
              session[field] = [v for v in session[field] if v != jid]
          heads = session.get("lifecycle_heads", {})
          if heads.get(row["logical_id"]) == jid:
            del heads[row["logical_id"]]
          histories = session.get("lifecycle_attempts", {})
          if row["logical_id"] in histories:
            histories[row["logical_id"]] = [a for a in histories[row["logical_id"]] if a != jid]
            if not histories[row["logical_id"]]:
              del histories[row["logical_id"]]
          st.save_session(j["session_id"], session)
          task["jobs"] = [v for v in task["jobs"] if v != jid]
          st.write("task-" + task["id"] + ".json", task)
          (st.root() / ("job-" + jid + ".json")).unlink(missing_ok=True)
          st.sync_root()
          db.transition(row, "purging")
          continue
        if target == "tombstone":
          if problem := retire_history(j, cfg, refs, True, now):
            raise ValueError(problem)
          paths = managed_paths(j)
          for path in paths:
            if path.name != "job-" + jid + ".json" and not path.is_symlink():
              path.unlink(missing_ok=True)
          j = {
            k: j[k]
            for k in (
              "id",
              "session_id",
              "task_id",
              "work_item",
              "agent",
              "model",
              "effort",
              "provider_name",
              "status",
              "review",
              "created_at",
              "finished_at",
              "collected_at",
              "await_completion",
              "request_id",
              "adopted_by",
              "request_signature",
              "usage_delta",
              "usage",
              "inference_state",
              "category",
              "complexity",
              "subject_verdict",
            )
            if k in j
          }
          j["provider"] = {"kind": st.job(jid)["provider"]["kind"]}
          j["schedule"] = {
            k: v
            for k, v in st.job(jid)["schedule"].items()
            if k in ("logical_id", "attempt", "parent_attempt", "node", "store")
          }
          proof = st.job(jid).get("lifecycle_evidence") or {}
          j["lifecycle_evidence"] = {k: v for k, v in proof.items() if k in ("report_sha256", "result_chars")}
        j["retention_state"] = target
        st.write("job-" + jid + ".json", j)
        st.sync_root()
        db.transition(row, target)
  if apply:
    for raw in rows:
      jid = st.key(raw["id"])
      if raw["state"] not in {"purging", "tombstone"}:
        continue
      with st.locked(), db.transaction():
        row = db.query("SELECT state FROM delegate_attempt WHERE id=?", (jid,)).fetchone()
        if row and row["state"] == "purging" and st.read("job-" + jid + ".json") is None:
          (st.root() / ("retiring-" + jid + ".json")).unlink(missing_ok=True)
          st.sync_root()
          db.query("DELETE FROM delegate_event WHERE id=?", (jid,))
          db.query("DELETE FROM delegate_attempt WHERE id=?", (jid,))
  return result
