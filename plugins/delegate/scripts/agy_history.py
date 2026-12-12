"""Reversibly hide proven Delegate conversations from AGY's active UI and disk inventory."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
import time

import storage as st

_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z")
_SUFFIXES = (".db", ".db-wal", ".db-shm", ".db-journal", ".pb")
_ARCHIVED = b"archived: true\n"


def needs_archive(job: dict) -> bool:
  """Select only assigned AGY jobs with a native result ID or stamped print invocation."""
  if job.get("provider", {}).get("kind") != "antigravity":
    return False
  tid = job.get("thread_id")
  if not _UUID.fullmatch(str(tid or "")):
    return bool(job.get("agy_history_origin")) and job.get("inference_state") != "not_started"
  if (job.get("agy_session") or {}).get("status") != "archived":
    return True
  root = Path((job.get("agy_history_origin") or {}).get("root") or default_root())
  return any((root / "conversations" / (tid + ext)).exists() for ext in _SUFFIXES)


def default_root() -> Path:
  # agy 1.5.x's conversations CLI resolves from HOME; ANTIGRAVITY_APP_DATA_DIR does not select its store.
  return (Path.home() / ".gemini/antigravity-cli").resolve()


@contextmanager
def _db(root: Path):
  path = root / "conversation_summaries.db"
  if not path.is_file() or path.is_symlink():
    raise ValueError("AGY summary database is unavailable")
  try:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
      yield db
  except sqlite3.Error as exc:
    raise ValueError("AGY summary database could not confirm conversation ownership or idle state") from exc


def _safe(root: Path, *parts: str) -> Path:
  path = root
  for part in parts:
    path = path / part
    if path.is_symlink():
      raise ValueError("Symlink in AGY history path")
  return path


def _first(root: Path, tid: str) -> dict:
  path = _safe(root, "brain", tid, ".system_generated", "logs", "transcript.jsonl")
  with path.open("rb") as stream:
    data = stream.readline(262145)
  if len(data) > 262144:
    raise ValueError("AGY first message exceeds inspection bound")
  row = json.loads(data)
  if str(row.get("type")).lower() != "user_input" or row.get("step_index") != 0:
    raise ValueError("AGY first user turn unavailable")
  return row


def _stamp(value: str) -> float:
  d = datetime.fromisoformat(value.replace("Z", "+00:00"))
  if not d.tzinfo:
    raise ValueError("AGY timestamp lacks timezone")
  return d.timestamp()


def marker(job_id: str) -> str:
  return "[delegate-job " + st.key(job_id) + "]"


def _full_legacy_packet(root: Path, tid: str, job: dict) -> bool:
  """Recover a truncated first user projection only from the same native trajectory's first step."""
  path = _safe(root, "conversations", tid + ".db")
  if not path.is_file() or not all(isinstance(job.get(k), str) for k in ("task", "acceptance", "context")):
    return False
  if not job["task"] or not job["acceptance"]:
    return False
  try:
    # The immutable read neither creates sidecars nor replays a user's WAL. Missing evidence defers cleanup.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True, timeout=1)) as db:
      if db.execute("SELECT cascade_id FROM trajectory_meta LIMIT 2").fetchall() != [(tid,)]:
        return False
      # 14 is the AGY step_type for USER_INPUT. Other schemas/formats stay in place for manual inspection.
      row = db.execute("SELECT step_payload FROM steps WHERE idx=0 AND step_type=14 AND step_format=0 "
                       "AND length(step_payload) BETWEEN 1 AND 4194304").fetchone()
  except sqlite3.Error:
    return False
  if not row or not isinstance(row[0], bytes):
    return False
  packet = ("\n\nTASK\n" + job["task"] + "\n\nACCEPTANCE\n" + job["acceptance"] +
            "\n\nCONTEXT\n" + job["context"]).encode()
  signature = row[0].find(b"You are a delegated worker.")
  return signature >= 0 and row[0].find(packet, signature) >= 0


def _matches(root: Path, tid: str, job: dict) -> bool:
  first = _first(root, tid)
  text = first.get("content", "")
  start = job.get("execution_started_at") or (job.get("agy_history_origin") or {}).get("started_at")
  end = job.get("execution_finished_at") or job.get("finished_at") or time.time()
  if not start or not start - 2 <= _stamp(first["created_at"]) <= end + 2:
    return False
  if job.get("agy_history_origin"):
    return text.startswith(("<USER_REQUEST>\n" + marker(job["id"]) + "\n", marker(job["id"]) + "\n"))
  path = st.root() / ("output-" + st.key(job["id"]) + ".json")
  if path.is_symlink() or not path.is_file() or path.stat().st_size > 16 * 1024 * 1024:
    return False
  if json.loads(path.read_bytes()).get("conversation_id") != tid:
    return False
  if job.get("task") and "TASK\n" + job["task"] in text and "You are a delegated worker." in text:
    return True
  return ("content" in (first.get("truncated_fields") or []) and
          bool(re.search(r"\n<truncated [0-9]+ bytes>\n", text)) and _full_legacy_packet(root, tid, job))


def _discover(root: Path, job: dict) -> str:
  # Only prompt markers that we prepared ourselves can recover a lost receipt.
  start = (job.get("agy_history_origin") or {})["started_at"]
  end = job.get("execution_finished_at") or job.get("finished_at") or time.time()
  lower, upper = [datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%d %H:%M:%S") for t in (start - 2, end + 3)]
  with _db(root) as db:
    rows = db.execute("SELECT conversation_id FROM conversation_summaries WHERE last_user_input_time >= ? "
                      "AND last_user_input_time < ? LIMIT 33", (lower, upper)).fetchall()
  matches = []
  if len(rows) <= 32:
    for (candidate,) in rows:
      if _UUID.fullmatch(str(candidate)):
        try:
          if _matches(root, candidate, job):
            matches.append(candidate)
        except (OSError, ValueError, KeyError):
          continue
  if len(matches) != 1:
    raise ValueError("AGY owned conversation ID unconfirmed")
  return matches[0]


@contextmanager
def _idle(root: Path, tid: str, end: float):
  """Use AGY's own open-conversation flock and protect any user turn after the worker finished."""
  lock = _safe(root, "presence", tid + ".lock")
  fd = os.open(lock, os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CREAT | os.O_RDWR, 0o600)
  with os.fdopen(fd, "r+") as stream:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
      raise ValueError("AGY presence record is not an owned regular file")
    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with _db(root) as db:
      row = db.execute("SELECT status,not_fully_idle,last_user_input_time FROM conversation_summaries "
                       "WHERE conversation_id=?", (tid,)).fetchone()
    if (not row or row[0] != "CASCADE_RUN_STATUS_IDLE" or row[1] != 0 or not row[2] or _stamp(row[2]) > end):
      raise ValueError("AGY is active, unconfirmed or was used after the delegated turn")
    yield


def _identity(path: Path) -> list[int]:
  info = path.lstat()
  if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
    raise ValueError("AGY history entry is not an owned regular file")
  return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns]


def _move(source: Path, dest: Path, expected: list[int]) -> None:
  # Hard-link then unlink is no-clobber and restartable on the same filesystem.
  if source.exists():
    if _identity(source) != expected:
      raise ValueError("AGY source changed since archive inventory")
    if not dest.exists():
      os.link(source, dest, follow_symlinks=False)
    if _identity(dest) != expected:
      raise ValueError("AGY destination conflict; preserving both copies")
    source.unlink()
  elif not dest.exists() or _identity(dest) != expected:
    raise ValueError("AGY archived entry missing or replaced")


def _paths(root: Path, tid: str) -> tuple[Path, Path]:
  return _safe(root, "conversations"), _safe(st.root(), "history-archive", "agy", tid)


def _annotation(root: Path, tid: str) -> None:
  """Set AGY's native archived field while preserving existing user annotations."""
  path = _safe(root, "annotations", tid + ".pbtxt")
  path.parent.mkdir(mode=0o700, exist_ok=True)
  if not path.exists():
    # Publish complete bytes exclusively; a writer crash must never expose an empty annotation.
    tmp = None
    try:
      with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".delegate-annotation-", delete=False) as stream:
        tmp = Path(stream.name)
        stream.write(_ARCHIVED)
        stream.flush()
        os.fsync(stream.fileno())
      try:
        os.link(tmp, path, follow_symlinks=False)
      except FileExistsError:
        pass
    finally:
      if tmp:
        tmp.unlink(missing_ok=True)
  if _identity(path)[2] > 65536 or path.read_bytes().strip() != _ARCHIVED.strip():
    raise ValueError("AGY conversation has user annotations; preserve for review")



def archive(job_id: str, finishing: bool = False) -> dict:
  import cli_history
  import lifecycle
  import thread_cleanup
  job = st.job(job_id)
  if job.get("provider", {}).get("kind") != "antigravity":
    raise ValueError("Expected AGY job")
  origin = job.get("agy_history_origin") or {}
  root = Path(origin.get("root") or default_root())
  if not root.is_absolute() or root.resolve() != root:
    raise ValueError("AGY profile path changed")
  tid = job.get("thread_id") or _discover(root, job)
  if not _UUID.fullmatch(str(tid)):
    raise ValueError("AGY did not return a canonical conversation ID")
  with thread_cleanup.guard(tid):
    job = st.job(job_id)
    if (job.get("backend_starting") or lifecycle.group_running(job.get("backend_identity")) or
        (not finishing and (job["status"] in lifecycle.ACTIVE or lifecycle.alive(job.get("worker_identity"))))):
      raise ValueError("AGY worker is still active")
    cli_history.movable({**job, "thread_id":tid}, finishing)
    name = "agy-history-" + tid + ".json"
    journal = st.read(name)
    if journal and (journal.get("session_id") != job["session_id"] or journal.get("root") != str(root)):
      raise ValueError("AGY archive belongs to another parent or profile")
    if not journal and (job.get("resume_job") or not _matches(root, tid, job)):
      raise ValueError("AGY first turn/worker output does not prove a fresh owned conversation")
    if origin.get("parent_id") == tid or job["session_id"] in {
      tid, "antigravity-" + hashlib.sha256(tid.encode()).hexdigest()[:32]}:
      raise ValueError("Refusing to archive the parent AGY conversation")
    source, dest = _paths(root, tid)
    stop = job.get("execution_finished_at") or job.get("finished_at") or time.time()
    with _idle(root, tid, stop):
      if not journal or journal["status"] == "restored":
        files = {suffix: _identity(_safe(source, tid + suffix)) for suffix in _SUFFIXES
                 if _safe(source, tid + suffix).exists()}
        if not {".db", ".pb"}.intersection(files):
          raise ValueError("Expected an owned AGY conversation database")
        if not journal and dest.exists():
          raise ValueError("AGY archive destination already exists")
        if any(ident[0] != st.root().stat().st_dev for ident in files.values()):
          raise ValueError("AGY history is on a different filesystem; preserve native history")
        dest.mkdir(parents=True, mode=0o700, exist_ok=True)
        journal = {"status":"archiving","session_id":job["session_id"],"root":str(root),"thread_id":tid,"files":files}
        st.write(name, journal)
      if journal["status"] not in {"archiving","archived"}:
        raise ValueError("AGY restore is in progress")
      if any(_safe(source, tid + suffix).exists() and suffix not in journal["files"] for suffix in _SUFFIXES):
        raise ValueError("New AGY database companion appeared; leave history for review")
      if any(ident[0] != dest.stat().st_dev for ident in journal["files"].values()):
        raise ValueError("AGY archive mount changed; preserve native history")
      _annotation(root, tid)
      for suffix, ident in journal["files"].items():
        if suffix not in _SUFFIXES:
          raise ValueError("Unexpected AGY journal entry")
        _move(_safe(source, tid+suffix), _safe(dest, tid+suffix), ident)
      journal["status"] = "archived"
      st.write(name, journal)
    receipt = {"status":"archived","thread_id":tid,"native_annotation":True,"archive_path":str(dest),
               "results_preserved":True,"recoverable":True,"completed_at":time.time()}
    st.update_job(job_id, thread_id=tid, agy_session=receipt)
    return receipt


def restore(job: dict, tid: str, expected_root: Path | None = None) -> None:
  """Restore a quarantined database only for a registered same-parent native continuation."""
  import thread_cleanup
  if not _UUID.fullmatch(tid):
    return
  with thread_cleanup.guard(tid):
    name = "agy-history-" + tid + ".json"
    journal = st.read(name)
    if not journal:
      return
    if (not job.get("resume_job") or journal.get("session_id") != job["session_id"]
        or journal.get("thread_id") != tid or journal.get("root") != str(expected_root or default_root())
        or st.job(job["resume_job"]).get("thread_id") != tid):
      raise ValueError("AGY native resume does not match owned archive")
    root = Path(journal["root"])
    source, dest = _paths(root,tid)
    with _idle(root,tid,time.time()):
      if journal["status"] not in {"archived","restoring"}:
        raise ValueError("AGY history is not ready for native resume")
      journal["status"] = "restoring"
      st.write(name,journal)
      for suffix, ident in journal["files"].items():
        if suffix not in _SUFFIXES:
          raise ValueError("Unexpected AGY journal entry")
        _move(_safe(dest,tid+suffix),_safe(source,tid+suffix),ident)
      journal["status"] = "restored"
      st.write(name,journal)
