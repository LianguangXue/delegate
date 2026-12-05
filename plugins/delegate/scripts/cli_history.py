"""Recoverable archival of exact plugin-owned Claude/Anthropic worker conversations."""
from pathlib import Path
from typing import Any
import ctypes
import errno
import hashlib
import json
import os
import re
import stat
import time

import storage as st
from lifecycle import ACTIVE, alive, group_running


def movable(value: dict[str, Any], finishing: bool = False) -> None:
  """Reject archival while any registered attempt can still use this conversation."""
  for other in siblings(value):
    jid = other["id"]
    own_finish = finishing and jid == value["id"]
    if (other.get("backend_starting") or group_running(other.get("backend_identity"))
        or (not own_finish and (other["status"] in ACTIVE or alive(other.get("worker_identity"))))):
      raise ValueError("Conversation is still in use; leave its history untouched")


def siblings(value: dict[str, Any]) -> list[dict[str, Any]]:
  """Read retained attempts sharing this exact parent and thread, including the finishing worker."""
  rows = []
  indexed = st.session(value["session_id"])["jobs"]
  active = set(st.read("active.json", []))
  for jid in dict.fromkeys([value["id"], *indexed, *active]):
    other = st.read("job-" + st.key(jid) + ".json")
    if other is None:
      if jid in active:
        raise ValueError("Active job record missing; defer conversation archival")
      continue
    if jid not in indexed and jid != value["id"] and other.get("thread_id") != value["thread_id"]:
      continue
    if other.get("id") != jid or other.get("session_id") != value["session_id"]:
      raise ValueError("Inconsistent job identity or entry belongs to another parent; leave conversations untouched")
    if other.get("thread_id") == value["thread_id"]:
      if (other.get("provider", {}).get("kind"), other.get("provider_name")) != (
          value["provider"]["kind"], value.get("provider_name")):
        raise ValueError("Conversation has a conflicting provider registration")
      rows.append(other)
  return rows


def check_external_use(value: dict[str, Any], primary: Path, finishing: bool) -> None:
  """Defer live history with later writes or a native session registration on an active/unknown host."""
  if not finishing and (primary.exists() or primary.with_suffix("").exists()):
    finished = [row.get("execution_finished_at") or row.get("finished_at") for row in siblings(value)
                if row.get("inference_state") != "not_started"]
    latest = max((v for v in finished if type(v) in (float, int) and v > 0), default=None)
    if latest is None or any(p.stat().st_mtime > latest + 1.0
                             for p in (primary, primary.with_suffix("")) if p.exists()):
      raise ValueError("Live Claude history changed after the last owned execution or lacks a finish time")
  # Claude 2.1.x stores local/remote process registrations separately from project transcripts.
  home = Path(value.get("backend_config_dir") or os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()/".claude")
  sessions = home / "sessions"
  if not sessions.is_dir():
    return
  from lifecycle import execution_host, identity
  host = execution_host()
  domain = "linux:" + host["machine"] + ":" + host["pidns"]
  with os.scandir(sessions) as entries:
    for i, entry in enumerate(entries):
      if i >= 2048:
        raise ValueError("Claude session registry exceeds the safe inspection limit")
      if not re.fullmatch(r"[0-9]+\.json", entry.name):
        continue
      try:
        fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
      except FileNotFoundError:
        continue
      with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
          raise ValueError("Cannot verify Claude session registration")
        row = json.loads(stream.read(65537))
      if not isinstance(row, dict) or row.get("sessionId") != value["thread_id"]:
        continue
      pid = int(entry.name[:-5])
      if row.get("pid") != pid or row.get("pidDomain") != domain:
        raise ValueError("Native Claude registration belongs to an unverified writer or host")
      owner = identity(pid)
      if owner and (not row.get("procStart") or owner["start"] == str(row["procStart"])):
        raise ValueError("Native Claude writer is active; leave this conversation untouched")


def child_projects(pid: int, owner: dict[str, Any] | None, tid: str) -> tuple[str, str] | None:
  """Read the storage root of the exact launched CLI, including wrappers that exec another profile."""
  from lifecycle import identity
  if owner is None or owner != identity(pid):
    return None
  proc = Path("/proc") / str(pid)
  try:
    args = (proc / "cmdline").read_bytes().split(b"\0")
    if not any(a in (b"--resume", b"--session-id") and b == tid.encode() for a, b in zip(args, args[1:])):
      return None
    # Only store these two non-secret path settings; never log the process environment.
    with (proc / "environ").open("rb") as stream:
      data = stream.read(2_097_153)
    if len(data) > 2_097_152:
      return None
    paths = {key: os.fsdecode(val) for row in data.split(b"\0") for key, _, val in [row.partition(b"=")]
             if key in (b"CLAUDE_CONFIG_DIR", b"HOME") and val}
    home = Path(paths[b"CLAUDE_CONFIG_DIR"]) if b"CLAUDE_CONFIG_DIR" in paths else Path(paths[b"HOME"]) / ".claude"
    if not home.is_absolute() or identity(pid) != owner:
      return None
    return str(home.resolve()), str((home / "projects").resolve())
  except (OSError, ValueError, KeyError, RuntimeError):
    return None


def project_dirs(value: dict[str, Any]) -> list[Path]:
  """Locate exact cwd spellings beneath the recorded project store."""
  home = Path(value.get("backend_config_dir") or os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
  projects = Path(value.get("cli_projects_dir") or home / "projects")
  return list(dict.fromkeys(projects / re.sub(r"[^a-zA-Z0-9]", "-", cwd)
                            for cwd in (value["cwd"], str(Path(value["cwd"]).resolve()))))


def needs_archive(value: dict[str, Any]) -> bool:
  """Report unfinished cleanup or the reappearance of an exact registered transcript/companion."""
  if not value.get("thread_id") or value.get("provider", {}).get("kind") not in ("claude", "anthropic"):
    return False
  receipt = value.get("cli_session") or {}
  tid = st.key(value["thread_id"])
  if not isinstance(receipt, dict) or receipt.get("status") != "archived" or receipt.get("thread_id") != tid:
    return True
  journal = st.read("cli-history-" + tid + ".json", {})
  if not isinstance(journal, dict) or journal.get("status") != "archived":
    return True
  primary = checked_journal(value, journal)
  return any(p.exists() or p.is_symlink() for p in (primary, primary.with_suffix("")))


def checked_journal(value: dict[str, Any], journal: dict[str, Any]) -> Path:
  """Allow exactly the selected project's UUID transcript and its own private destination."""
  tid = st.key(value["thread_id"])
  if journal.get("thread_id") != tid or journal.get("session_id") != value["session_id"]:
    raise ValueError("Conversation archive belongs to another parent or thread")
  entries = journal.get("entries")
  if not isinstance(entries, list) or len(entries) not in (1, 2) or not isinstance(entries[0], dict):
    raise ValueError("Conversation archive journal has invalid entries")
  primary = Path(entries[0].get("source") or "")
  base = st.root() / "history-archive" / "cli" / tid
  if (primary.name != tid + ".jsonl" or not primary.is_absolute()
      or primary.parent.parent != project_dirs(value)[0].parent.resolve()):
    raise ValueError("Conversation journal source is outside its recorded project store")
  for entry, source in zip(entries, (primary, primary.with_suffix(""))):
    dest = base / source.name
    if not isinstance(entry, dict) or entry.get("source") != str(source):
      raise ValueError("Conversation archive journal source mismatch")
    archived = Path(entry.get("archive") or "")
    if (not archived.is_absolute() or archived.parts[-4:] != dest.parts[-4:] or
        archived.parents[3].resolve() != st.root()):
      raise ValueError("Conversation archive journal destination mismatch")
    # Early releases journaled ~/.claude (an account-root alias). Use the canonical
    # private path from here on, even if that external alias changes after validation.
    entry["archive"] = str(dest)
    if source.resolve() != source or dest.resolve() != dest:
      raise ValueError("Refusing symlinked conversation journal path")
  return primary


def require_owned(value: dict[str, Any], primary: Path) -> None:
  """Require a generated launch UUID, or match the first legacy user turn to a Delegate work packet."""
  tid = value["thread_id"]
  rows = siblings(value)
  if any(row.get("cli_requested_thread_id") == tid for row in rows):
    return
  # Releases before launch UUID receipts trusted the ID in the CLI's final output.
  # Match the original user message, not a later quotation or an assistant's response.
  if primary.is_symlink() or not primary.is_file():
    raise ValueError("Legacy CLI ownership lacks a verifiable transcript; defer archival")
  with primary.open("rb") as stream:
    for line in stream.read(524288).splitlines():
      try:
        row = json.loads(line)
      except (ValueError, UnicodeError):
        continue
      if not isinstance(row, dict) or row.get("type") != "user":
        continue
      content = (row.get("message") or {}).get("content")
      if (isinstance(content, str) and row.get("sessionId") == tid and
          "You are a delegated worker. Complete only this task." in content):
        for attempt in rows:
          task, criteria = attempt.get("task"), attempt.get("acceptance")
          cwd = attempt.get("cwd")
          if (cwd and row.get("cwd") in (cwd, str(Path(cwd).resolve())) and task and criteria and
              "\n\nTASK\n" + task + "\n\nACCEPTANCE\n" + criteria + "\n\nCONTEXT\n" in content):
            return
      break
  raise ValueError("Legacy transcript lacks the matching Delegate launch packet; leave it untouched")


def locations(value: dict[str, Any]) -> list[Path]:
  """Address known session paths; validate exact ID and cwd before using a relocated project."""
  tid = st.key(value["thread_id"])
  projects = project_dirs(value)
  paths = []
  def candidate(project: Path) -> Path | None:
    path = project / (tid + ".jsonl")
    if path.is_symlink() or project.is_symlink():
      raise ValueError("Refusing symlinked conversation history")
    return path if path.is_file() else None
  for project in projects:
    if path := candidate(project):
      paths.append(path)
  if not paths:
    # Claude can group a nested working directory under its parent project, or
    # shorten long project keys. Probe the exact ID only, never read other conversations.
    expected = {value["cwd"], str(Path(value["cwd"]).resolve())}
    parent = projects[0].parent
    if parent.is_dir():
      with os.scandir(parent) as dirs:
        for i, entry in enumerate(dirs):
          if i >= 512:
            raise ValueError("Too many project dirs to safely discover the exact transcript")
          if not entry.is_dir(follow_symlinks=False) or not (path := candidate(Path(entry.path))):
            continue
          with path.open("rb") as stream:
            for line in stream.read(65536).splitlines():
              try:
                row = json.loads(line)
              except (ValueError, UnicodeError):
                continue
              if isinstance(row, dict) and row.get("sessionId") == tid and row.get("cwd") in expected:
                paths.append(path)
                break
  return list(dict.fromkeys(p.resolve() for p in paths))


def _linux_rename(source: Path, target: Path) -> None:
  """Try the kernel no-replace primitive for files and whole directory trees."""
  libc = ctypes.CDLL(None, use_errno=True)
  try:
    rename = libc.renameat2
  except AttributeError as exc:
    raise OSError(errno.ENOTSUP, "No renameat2 wrapper") from exc
  rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
  rename.restype = ctypes.c_int
  if rename(-100, os.fsencode(source), -100, os.fsencode(target), 1) != 0:
    code = ctypes.get_errno()
    raise OSError(code, os.strerror(code), str(target))


def _move_key(source: Path, target: Path) -> str:
  key = hashlib.sha256(os.fsencode(source) + b"\0" + os.fsencode(target)).hexdigest()
  return "cli-move-" + key + ".json"


def _link_move(source: Path, target: Path) -> None:
  """A hard link reserves the destination without replacement, even when replaying after a crash."""
  original = source.lstat()
  if not (stat.S_ISREG(original.st_mode) or stat.S_ISLNK(original.st_mode)):
    raise ValueError("Unsupported entry in private CLI conversation")
  try:
    os.link(source, target, follow_symlinks=False)
  except FileExistsError:
    if not os.path.samestat(original, target.lstat()):
      raise ValueError("Both history locations exist; preserve both for inspection")
  if not os.path.samestat(original, source.lstat()) or not os.path.samestat(original, target.lstat()):
    raise ValueError("Conversation entry changed during archival")
  source.unlink()


def rename_noreplace(source: Path, target: Path) -> None:
  """Move without clobbering a racing native writer on Linux and parallel filesystems."""
  if not target.exists() and not target.is_symlink():
    try:
      _linux_rename(source, target)
      return
    except OSError as exc:
      if exc.errno not in (errno.ENOSYS, errno.ENOTSUP, errno.EINVAL):
        raise
  if not stat.S_ISDIR(source.lstat().st_mode):
    _link_move(source, target)
    return
  # Lustre may reject renameat2 flags. Reserve each exact companion directory with
  # mkdir and each file with link. Never replace an existing live directory, even if empty.
  key = _move_key(source, target)
  dirs = st.read(key, {})
  def transfer(src: Path, dst: Path, depth: int) -> None:
    if depth > 32:
      raise ValueError("CLI companion nesting exceeds archival limit")
    rel = str(src.relative_to(source))
    original = src.lstat()
    if not stat.S_ISDIR(original.st_mode):
      _link_move(src, dst)
      return
    try:
      dst.mkdir(mode=0o700)
    except FileExistsError:
      pass
    else:
      created = dst.lstat()
      dirs[rel] = [original.st_dev, original.st_ino, created.st_dev, created.st_ino]
      st.write(key, dirs)
    created = dst.lstat()
    if (not stat.S_ISDIR(created.st_mode)
        or dirs.get(rel) != [original.st_dev, original.st_ino, created.st_dev, created.st_ino]):
      raise ValueError("Both history locations exist; preserve both for inspection")
    with os.scandir(src) as entries:
      for entry in entries:
        transfer(src / entry.name, dst / entry.name, depth + 1)
    if not os.path.samestat(original, src.lstat()) or not os.path.samestat(created, dst.lstat()):
      raise ValueError("Conversation directory changed during archival")
    src.rmdir()  # Any concurrent addition prevents removal.
  transfer(source, target, 0)
  (st.root() / key).unlink(missing_ok=True)


def move(entries: list[dict[str, str]], restore: bool = False) -> None:
  """Move a journaled unit idempotently, refusing ambiguous source/destination pairs."""
  for entry in entries:
    source, target = Path(entry["source"]), Path(entry["archive"])
    if restore:
      source, target = target, source
    if source.is_symlink() or target.is_symlink():
      raise ValueError("Refusing symlinked history entry")
    if source.exists():
      target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
      rename_noreplace(source, target)
    elif not target.exists():
      raise ValueError("Conversation history entry is missing from both locations")


def new_journal(value: dict[str, Any]) -> dict[str, Any]:
  """Inventory the exact JSONL and companion before the first archive or prepared resume."""
  tid = st.key(value["thread_id"])
  found = locations(value)
  if len(found) != 1:
    raise ValueError("Expected one exact conversation history; found " + str(len(found)))
  source = found[0]
  destination = st.root() / "history-archive" / "cli" / tid
  entries = [{"source": str(source), "archive": str(destination / source.name)}]
  companion = source.with_suffix("")
  if companion.exists() or companion.is_symlink():
    entries.append({"source": str(companion), "archive": str(destination / companion.name)})
  return {"thread_id": tid, "session_id": value["session_id"], "entries": entries}


def archive(job_id: str, finishing: bool = False) -> dict[str, Any]:
  """Hide a finished conversation from live project lists while retaining exact resume files."""
  import thread_cleanup
  value = st.job(job_id)
  tid = st.key(value["thread_id"])
  with thread_cleanup.guard(tid):
    value = st.job(job_id)
    if value.get("cli_requested_thread_id", tid) != tid:
      raise ValueError("Conversation differs from the launched CLI session; leave it untouched")
    movable(value, finishing)
    name = "cli-history-" + tid + ".json"
    journal = st.read(name)
    if journal and time.time() - journal.get("resume_prepared_at", 0) < 900:
      attempts = [row["id"] for row in siblings(value)]
      if not set(attempts) - set(journal.get("prepared_jobs", [])):
        raise ValueError("Resume is prepared; keep the conversation available for dispatch")
    if journal is None:
      journal = new_journal(value)
    primary = checked_journal(value, journal)
    require_owned(value, primary if primary.exists() else Path(journal["entries"][0]["archive"]))
    # A resumed CLI can create new per-thread tool/subagent files.
    companion = primary.with_suffix("")
    if (companion.exists() or companion.is_symlink()) and not any(
        entry["source"] == str(companion) for entry in journal["entries"]):
      destination = Path(journal["entries"][0]["archive"]).parent
      journal["entries"].append({"source": str(companion), "archive": str(destination / companion.name)})
    checked_journal(value, journal)
    check_external_use(value, primary, finishing)
    journal["status"] = "archiving"
    st.write(name, journal)  # Recover partial moves using these exact paths.
    try:
      move(journal["entries"])
      for entry in journal["entries"]:
        if Path(entry["source"]).exists() or not Path(entry["archive"]).exists():
          raise ValueError("Private conversation archive readback did not confirm the move")
    except Exception as exc:
      st.update_job(job_id, cli_session={"status": "pending", "error": str(exc)})
      raise
    journal.pop("resume_prepared_at", None)
    journal.pop("prepared_jobs", None)
    if value.get("schedule"):
      identities={}
      for entry in journal["entries"]:
        path=Path(entry["archive"])
        info=path.lstat()
        identities[path.name]=[info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns]
      journal["retention_identities"]=identities
    journal.update(status="archived", archived_at=time.time())
    st.write(name, journal)
    receipt = {"status": "archived", "thread_id": tid, "results_preserved": True,
               "recoverable": True, "archive_path": str(st.root() / "history-archive" / "cli" / tid)}
    with st.locked():
      for row in siblings(value):
        st.write("job-" + st.key(row["id"]) + ".json", {**row, "cli_session": receipt})
    return receipt


def restore(value: dict[str, Any], prepare: bool = False) -> None:
  """Restore only a registered resumed job's journal, before the backend launches."""
  import thread_cleanup
  if not value.get("resume_job") or not value.get("thread_id"):
    return
  tid = st.key(value["thread_id"])
  with thread_cleanup.guard(tid, wait_seconds=15):
    movable(value, finishing=True)
    name = "cli-history-" + tid + ".json"
    journal = st.read(name)
    if journal is None:
      journal = new_journal(value)
    primary = checked_journal(value, journal)
    require_owned(value, primary if primary.exists() else Path(journal["entries"][0]["archive"]))
    check_external_use(value, primary, finishing=False)
    journal["status"] = "restoring"
    st.write(name, journal)
    move(journal["entries"], restore=True)
    journal["status"] = "restored"
    if prepare:
      journal["resume_prepared_at"] = time.time()
      journal["prepared_jobs"] = [row["id"] for row in siblings(value)]
    st.write(name, journal)
    st.update_job(value["id"], cli_session={"status": "restored", "thread_id": tid})


def prepare_resume(payload: dict[str, Any]) -> None:
  """Restore an exact authorized parent-owned resume before even a legacy MCP executes."""
  if payload.get("agent_id"):
    return
  name = str(payload.get("tool_name", ""))
  args = payload.get("tool_input", {})
  if not name.startswith("mcp__") or not name.endswith("__delegate_run") or not isinstance(args, dict):
    return
  sid = payload.get("session_id")
  if not sid or args.get("session_id") != sid or not args.get("resume_job"):
    return
  previous = st.job(args["resume_job"])
  if previous["session_id"] != sid:
    raise ValueError("Resume belongs to another parent session")
  if previous["provider"]["kind"] in {"codex", "antigravity"}:
    return
  if previous["status"] in ACTIVE:
    raise ValueError("Cannot restore an active conversation")
  if args.get("agent") != previous["agent"] or args.get("cwd") != previous["source_cwd"]:
    return  # Let the service reject the unmatched role/workspace.
  one_shot = args.get("one_shot", False)
  state, cfg = st.session(sid), st.config()
  role = cfg["agents"].get(args.get("agent"), {})
  provider = cfg["providers"].get(role.get("provider"), {})
  if (type(one_shot) is not bool or not role.get("enabled") or not provider.get("enabled")
      or (not one_shot and (state["mode"] != "auto" or not role.get("automatic")))
      or (state.get("agents") is not None and args["agent"] not in state["agents"])):
    return
  restore({**previous, "resume_job": previous["id"]}, prepare=True)
