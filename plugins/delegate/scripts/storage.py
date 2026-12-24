"""Small atomic JSON store; no database or recursive filesystem scans."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Iterator, TextIO
import copy
import fcntl
import json
import os
import re
import tempfile

DEFAULT_CONFIG = {
  "version": 1,
  "max_concurrency": 2,
  "max_session_jobs": 20,
  "max_timeout_seconds": 1800,
  "worktree_timeout_seconds": 600,
  "quota_reserve_percent": 5,
  "routing": {"objective": "parent-work", "fast_trial_percent": 10, "claude_low_remaining_percent": 20, "claude_critical_remaining_percent": 5,
              "prefer_external_when_unknown": True},
  "providers": {
    "codex": {"kind": "codex", "enabled": True, "command": "codex"},
    "claude": {"kind": "claude", "enabled": True, "command": "claude",
               "models": ["haiku", "sonnet", "opus", "claude-haiku-5-5", "claude-sonnet-5-6", "claude-opus-5-6"], "efforts": ["low", "medium", "high", "xhigh", "max"]},
    "deepseek": {"kind": "anthropic", "enabled": False, "command": "claude",
                 "base_url": "https://api.deepseek.com/anthropic", "api_key_env": "DEEPSEEK_API_KEY",
                 "default_model": "deepseek-flash", "models": [], "efforts": ["low", "medium", "high"]},
    "antigravity": {
      "kind": "antigravity", "enabled": True, "command": "agy",
      "models": [], "efforts": ["low", "medium", "high", "xhigh", "max"],
    },
  },
  "agents": {
    "claude-explorer": {"provider": "claude", "enabled": True, "automatic": True,
                        "workspace": "read-only", "instructions": "Explore and explain the relevant code."},
    "claude-reviewer": {
      "provider": "claude", "enabled": True, "automatic": False, "workspace": "read-only",
      "instructions": "Review independently. Report actionable defects with concrete file/line evidence.",
    },
    "claude-builder": {
      "provider": "claude", "enabled": True, "automatic": False, "workspace": "worktree",
      "instructions": (
        "Implement the smallest complete change in the isolated worktree; "
        "run focused checks when shell permissions are granted."
      ),
    },
    "agy-advisor": {
      "provider": "antigravity", "enabled": True, "automatic": False, "workspace": "read-only",
      "instructions": (
        "Provide an independent architecture second opinion or natural UX/copy review "
        "grounded in verified code facts; mark unverified guesses [speculative]."
      ),
    },
    "agy-builder": {
      "provider": "antigravity", "enabled": True, "automatic": False, "workspace": "worktree",
      "instructions": (
        "Implement the smallest complete change in the isolated worktree; "
        "run focused checks when shell permissions are granted."
      ),
    },
    "codex-builder": {"provider": "codex", "enabled": True, "automatic": True,
                      "workspace": "worktree", "instructions": "Implement the smallest complete change; run focused tests."},
    "codex-reviewer": {"provider": "codex", "enabled": True, "automatic": True,
                       "workspace": "read-only", "instructions": "Review independently. Report actionable defects with evidence."},
    "deepseek-docs": {"provider": "deepseek", "enabled": False, "automatic": False,
                      "workspace": "read-only", "instructions": "Analyze documentation and propose precise improvements."},
  },
}


def worker_environment() -> dict[str, str]:
  """Keep the parent Orca session out of worker and helper processes."""
  return {key: value for key, value in os.environ.items() if not key.startswith("ORCA_")}


def root() -> Path:
  """Return the private state directory, overridable for isolated tests."""
  path = Path(os.environ.get("DELEGATE_STATE_DIR", str(Path.home() / ".claude" / "delegate")))
  path.mkdir(mode=0o700, parents=True, exist_ok=True)
  return path.resolve()


def worktree_root() -> Path:
  """Return the isolated worktree base outside ``.claude/`` when state lives under ``.claude``.

  Returns:
    Resolved directory path for detached delegate job worktrees.
  """
  override = os.environ.get("DELEGATE_WORKTREE_DIR")
  if override:
    path = Path(override)
  else:
    state = root()
    if ".claude" in state.parts:
      base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
      path = base / "claude-delegate" / "worktrees"
    else:
      path = state / "worktrees"
  path.mkdir(mode=0o700, parents=True, exist_ok=True)
  return path.resolve()


def key(value: str) -> str:
  """Validate an identifier before using it as a filename."""
  if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", value):
    raise ValueError("Invalid identifier")
  return value


def read(name: str, default: Any = None) -> Any:
  """Read one known JSON file without enumerating directories."""
  try:
    return json.loads((root() / name).read_text())
  except FileNotFoundError:
    return copy.deepcopy(default)


# Set only inside the scheduler-owned worker process after atomic ticket consumption.
WORKER_FENCE: tuple[str, int] | None = None


def sync_root() -> None:
  """Persist renamed outbox/ticket files before acknowledging a durable transition."""
  fd=os.open(root(),os.O_RDONLY|os.O_DIRECTORY)
  try:os.fsync(fd)
  finally:os.close(fd)


def write(name: str, value: Any) -> None:
  """Replace a JSON file atomically using a same-directory temporary file."""
  if isinstance(value, dict) and value.get("_view"):
    raise ValueError("Refusing to persist a caller-scoped view record")
  if WORKER_FENCE and name == "job-" + WORKER_FENCE[0] + ".json":
    old = read(name)
    if (not old or (old.get("status") in {"completed","failed","cancelled","timed_out"} and
                    (old.get("status")!=value.get("status") or old.get("result")!=value.get("result")))
        or old.get("schedule", {}).get("generation") != WORKER_FENCE[1]
        or value.get("schedule", {}).get("generation") != WORKER_FENCE[1]):
      raise InterruptedError("Stale worker generation; no record may be published")
  directory = root()
  fd, temp = tempfile.mkstemp(prefix=".write-", dir=directory)
  try:
    with os.fdopen(fd, "w") as stream:
      json.dump(value, stream, ensure_ascii=False)
      stream.flush()
      os.fsync(stream.fileno())
    os.replace(temp, directory / name)
  finally:
    if os.path.exists(temp):
      os.unlink(temp)


@contextmanager
def locked() -> Iterator[None]:
  """Serialize short read-modify-write operations across plugin processes."""
  with (root() / "state.lock").open("a") as stream:
    fcntl.flock(stream, fcntl.LOCK_EX)
    yield


def lock_path(name: str) -> Path:
  """Return a dedicated lock-file path inside ``locks/`` for per-entity coordination.

  Args:
    name: Safe single-segment lock identifier.

  Returns:
    Path to the lock file inside ``root() / "locks"``.

  Raises:
    ValueError: If ``name`` is not a safe identifier.
  """
  locks = root() / "locks"
  locks.mkdir(mode=0o700, exist_ok=True)
  return locks / (key(name) + ".lock")


@contextmanager
def coordination_files(name: str) -> Iterator[list[TextIO]]:
  """Open both historical lock paths so new callers coordinate with either immutable release."""
  safe = key(name)
  with ExitStack() as stack:
    yield [stack.enter_context(path.open("a")) for path in (root() / (safe + ".lock"), lock_path(safe))]


def try_coordination_lock(streams: list[TextIO]) -> None:
  """Acquire both locks nonblocking in a fixed order, releasing partial acquisition on failure."""
  acquired = []
  try:
    for stream in streams:
      fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
      acquired.append(stream)
  except BaseException:
    for stream in reversed(acquired):
      fcntl.flock(stream, fcntl.LOCK_UN)
    raise


def config() -> dict[str, Any]:
  """Return installed configuration or the conservative built-in defaults."""
  cfg = read("config.json", DEFAULT_CONFIG)
  for key in ("objective", "fast_trial_percent"):
    cfg.setdefault("routing", {}).setdefault(key, DEFAULT_CONFIG["routing"][key])
  return cfg


def session(session_id: str) -> dict[str, Any]:
  """Return explicit session state or the configured default for new sessions."""
  return read("session-" + key(session_id) + ".json",
              {"mode": config().get("default_mode", "off"), "agents": None, "strategy": "balanced", "jobs": []})


def save_session(session_id: str, value: dict[str, Any]) -> None:
  """Persist explicit session settings and job references."""
  write("session-" + key(session_id) + ".json", value)


def job(job_id: str) -> dict[str, Any]:
  """Read a known job, rejecting missing identifiers."""
  value = read("job-" + key(job_id) + ".json")
  if value is None:
    raise ValueError("Unknown job")
  return value


def update_job(job_id: str, **updates: Any) -> dict[str, Any]:
  """Apply a small atomic job update without losing concurrent controls."""
  with locked():
    value = job(job_id)
    value.update(updates)
    if value.get("schedule") and updates.get("status") in {"completed","failed","cancelled","timed_out"}:
      import retention
      value["lifecycle_evidence"] = retention.seal(value)
      value.setdefault("retention_state","hot")
    write("job-" + key(job_id) + ".json", value)
    if updates.get("status") in {"completed", "failed", "cancelled", "timed_out"}:
      indexed = read("active.json", [])
      if job_id in indexed:
        write("active.json", [jid for jid in indexed if jid != job_id])
    return value
