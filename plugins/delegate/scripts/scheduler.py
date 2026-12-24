"""Durable admission, owner-host supervision and crash reconciliation, with no model polling."""

from pathlib import Path
from contextlib import closing
import os
import hashlib
import json
import tempfile
import socket
import select
import subprocess
import sys
import time
import uuid

import storage as st
import lifecycle as life
import registration
from scheduler_db import Ledger


def guard_file() -> Path:
  """Host-local activation marker: loss of the shared configuration must not select direct admission."""
  runtime = os.environ.get("XDG_RUNTIME_DIR") or "/run/user/" + str(os.getuid())
  base = Path(runtime) if Path(runtime).is_dir() else Path("/var/tmp") / ("delegate-runtime-" + str(os.getuid()))
  raw = os.path.abspath(
    os.path.expanduser(os.environ.get("DELEGATE_STATE_DIR") or str(Path.home() / ".claude" / "delegate"))
  )
  return base / ("delegate-active-" + hashlib.sha256(raw.encode()).hexdigest()[:32])


def guard(cfg: dict, enable: bool) -> None:
  path = guard_file()
  if not enable:
    path.unlink(missing_ok=True)
    return
  path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
  if path.parent.is_symlink() or path.parent.stat().st_uid != os.getuid() or path.parent.stat().st_mode & 0o022:
    raise ValueError("Scheduler needs a private user runtime directory")
  if not path.exists():
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as out:
      out.write(cfg["identity"])
    os.replace(out.name, path)
  if path.read_text() != cfg["identity"]:
    raise ValueError("Host guard identifies a different scheduler")


def config() -> dict | None:
  cfg = st.read("scheduler-config.json")
  marker = guard_file()
  if marker.exists() and (not cfg or marker.read_text() != cfg.get("identity") or cfg.get("mode") == "shadow"):
    raise ValueError("Active scheduler configuration is unavailable or stale; direct admission is disabled")
  if cfg and cfg.get("state_root") != str(st.root()):
    raise ValueError("Scheduler configuration points to a different shared state root")
  if cfg and cfg.get("mode") in {"active", "drain"} and local_node() in cfg["nodes"] and not marker.exists():
    guard(cfg, True)
  return cfg


def local_node() -> str:
  return socket.gethostname()


def policy(cfg: dict | None) -> bool:
  return bool(cfg and cfg["mode"] == "active" and local_node() in cfg["nodes"])


def initialize(
  engine: str,
  location: str,
  nodes: list[str],
  host_limit: int,
  provider_limits: dict,
  days: list[int],
  am_roots: list[str] | None = None,
) -> dict:
  if engine not in {"sqlite", "postgres"} or not location or not nodes or local_node() not in nodes:
    raise ValueError("Choose sqlite or postgres and include this executor hostname")
  if engine == "sqlite" and nodes != [local_node()]:
    raise ValueError("SQLite has exactly one executor host")
  if (
    type(host_limit) is not int
    or host_limit < 1
    or not isinstance(provider_limits, dict)
    or any(k not in st.config()["providers"] or type(v) is not int or v < 1 for k, v in provider_limits.items())
  ):
    raise ValueError("Host and configured provider limits must be positive")
  if len(days) != 3 or not all(type(x) is int for x in days) or not 1 <= days[0] < days[1] < days[2] <= 3650:
    raise ValueError("Require 1 <= wake_days < archive_days < tombstone_days <= 3650")
  with st.locked():
    if config():
      raise ValueError("Scheduler already initialized; inspect it before changing its storage")
    cfg = {
      "engine": engine,
      "nodes": nodes,
      "host_limit": host_limit,
      "provider_limits": provider_limits,
      "wake_days": days[0],
      "archive_days": days[1],
      "tombstone_days": days[2],
      "identity": uuid.uuid4().hex,
      "state_root": str(st.root()),
      "mode": "shadow",
      "automatic_gc": False,
    }
    cfg["database" if engine == "sqlite" else "pg_service"] = location
    cfg["am_roots"] = sorted({str(Path(p).resolve()) for p in (am_roots or [])})
    for path in cfg["am_roots"]:
      if not (Path(path) / "config.json").is_file():
        raise ValueError("Unknown AM store")
    intent = st.read("scheduler-init.json")
    if intent:
      cfg["identity"] = intent["identity"]
      if cfg != intent:
        raise ValueError("Pending scheduler initialization differs; inspect before changing stores")
    else:
      st.write("scheduler-init.json", cfg)
    db = Ledger(cfg, initialize=True)
    db.close()
    st.write("scheduler-config.json", cfg)
    (st.root() / "scheduler-init.json").unlink(missing_ok=True)
  return cfg


def settings(mode: str | None = None, automatic_gc: bool | None = None) -> dict:
  with st.locked():
    cfg = config()
    if not cfg:
      raise ValueError("Scheduler not initialized")
    if mode is not None:
      if mode not in {"shadow", "active", "drain"}:
        raise ValueError("mode must be shadow, active or drain")
      if mode == "shadow" and cfg["mode"] != "shadow":
        with closing(Ledger(cfg)) as db:
          if (
            st.read("scheduler-inbox.json", [])
            or db.query(
              "SELECT id FROM delegate_attempt WHERE state IN ('waiting','launching','running','recovery') LIMIT 1"
            ).fetchone()
          ):
            raise ValueError("Drain outstanding scheduler work before returning to shadow")
      if mode == "active":
        status = st.read("scheduler-heartbeat-" + st.key(local_node()) + ".json", {})
        with closing(Ledger(cfg)) as db:
          # Already under the shared registration lock.
          indexed = set(st.read("active.json", []))
          reserved = {
            r["id"]
            for r in db.query("SELECT id FROM delegate_attempt WHERE state IN ('launching','running','recovery')")
          }
          managed = {jid for jid in indexed if st.job(jid).get("schedule", {}).get("store") == cfg["identity"]}
          if managed != reserved:
            raise ValueError("SQL/JSON reservation mismatch; reconcile before cutover")
        if status.get("store") != cfg["identity"] or not 0 <= time.time() - status.get("at", 0) < 60:
          raise ValueError("Start the supervisor and verify its shadow heartbeat before enabling admission")
      cfg["mode"] = mode
    if automatic_gc is not None:
      cfg["automatic_gc"] = automatic_gc
    st.write("scheduler-config.json", cfg)
    st.sync_root()
    if mode in {"active", "drain"}:
      guard(cfg, True)
    if mode == "shadow":
      guard(cfg, False)
    return cfg


def source_version(job: dict) -> dict:
  """Bind wakeups to nominated inputs and the repository HEAD without reading whole data trees."""
  import inspection

  try:
    files = list(dict.fromkeys([*job.get("required_files", []), *job.get("source_inputs", [])]))
    if job.get("source_inputs") and job.get("source_inputs_base") == "repo":
      base = Path(
        subprocess.check_output(
          ["git", "-C", job["source_cwd"], "rev-parse", "--show-toplevel"], text=True, timeout=5
        ).strip()
      )
      files = list(dict.fromkeys([*job.get("required_files", []), *(str(base / p) for p in job["source_inputs"])]))
    snap = inspection.snapshot({"cwd": job["source_cwd"]}, files)
    return {"verified": all(v is not None for v in snap["files"].values()), "snapshot": snap}
  except (ValueError, OSError, subprocess.SubprocessError):
    return {"verified": False}


def restore_kind(prior: dict, mode: str, limits: dict) -> str:
  """Verify native ownership and nominated input versions before choosing a continuation."""
  if mode == "checkpoint":
    return "checkpoint"
  version = prior["schedule"]["source_version"]
  native = bool(
    time.time() < limits["wake_until"]
    and prior.get("thread_id")
    and version.get("verified")
    and source_version(prior) == version
    and prior.get("retention_state") not in {"archived", "tombstone"}
  )
  if native and prior.get("worktree"):
    import inspection

    proof = prior.get("evidence_checkpoint")
    try:
      native = bool(
        proof and Path(prior["cwd"]).is_dir() and inspection.snapshot(prior, list(proof.get("files", {}))) == proof
      )
    except (OSError, ValueError):
      native = False
  if native and prior["provider"]["kind"] == "codex":
    import thread_cleanup
    from codex_rpc import CodexRPC

    try:
      thread_cleanup.profile(prior)
      with CodexRPC(prior["provider"]["command"]) as rpc:
        info = rpc.call("thread/read", {"threadId": prior["thread_id"]}, timeout=15)["thread"]
        native = info.get("id") == prior["thread_id"] and thread_cleanup.ownership(
          info, prior["session_id"], prior["thread_id"]
        )
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
      native = False
  elif native:
    receipt = prior.get("cli_session")
    tid = st.key(prior["thread_id"])
    journal = st.read("cli-history-" + tid + ".json") or {}
    base = st.root() / "history-archive" / "cli" / tid
    entries = journal.get("entries", [])
    native = bool(
      isinstance(receipt, dict)
      and receipt.get("recoverable")
      and receipt.get("archive_path") == str(base)
      and journal.get("session_id") == prior["session_id"]
      and journal.get("thread_id") == tid
      and journal.get("status") == "archived"
      and entries
      and base.resolve() == base
      and all(
        Path(e["archive"]).parent == base and Path(e["archive"]).exists() and not Path(e["archive"]).is_symlink()
        for e in entries
      )
      and (base / (tid + ".jsonl")).is_file()
    )
  if native:
    return "native"
  if mode == "native":
    raise ValueError("Native thread or its inputs cannot be verified; use checkpoint wake")
  return "checkpoint"


def account_scope(kind: str) -> str:
  key, default = {
    "codex": ("CODEX_HOME", ".codex"),
    "antigravity": ("ANTIGRAVITY_APP_DATA_DIR", ".gemini/antigravity-cli"),
  }.get(kind, ("CLAUDE_CONFIG_DIR", ".claude"))
  return str(Path(os.environ.get(key) or Path.home() / default).expanduser().resolve())


def enqueue_fields(job: dict, cfg: dict, prior: dict | None, mode: str, automatic: bool, one_shot: bool) -> None:
  meta = (prior or {}).get("schedule") or {}
  job["schedule"] = {
    "store": cfg["identity"],
    "node": local_node(),
    "logical_id": meta.get("logical_id") or "l" + job["id"][1:],
    "attempt": meta.get("attempt", 0) + 1,
    "parent_attempt": prior["id"] if prior else None,
    "wake_mode": mode,
    "automatic": automatic,
    "one_shot": one_shot,
    "mode_revision": st.session(job["session_id"]).get("mode_revision", 0),
    "account_scope": account_scope(job["provider"]["kind"]),
    "source_version": source_version(job),
  }
  job.update(status="scheduled", phase="waiting_capacity", launcher_identity=None)


def validate_head(job: dict, session: dict) -> None:
  m = job["schedule"]
  if session.get("lifecycle_heads", {}).get(m["logical_id"]) != m["parent_attempt"]:
    raise ValueError("Logical task advanced; inspect its latest attempt before waking it")
  if m["parent_attempt"]:
    import retention

    old = st.job(m["parent_attempt"])
    cfg = config()
    if (
      not cfg
      or old.get("retention_state") == "tombstone"
      or old["status"] not in {"completed", "failed", "cancelled", "timed_out"}
      or time.time() >= retention.windows(old, cfg)["archive_until"]
      and not old.get("lifecycle_pin")
    ):
      raise ValueError("Wake source expired or changed during admission")


def authorize(job: dict) -> None:
  import accounting, capabilities, dispatch_policy, persistent_tasks

  cfg = st.config()
  state = st.session(job["session_id"])
  m = job["schedule"]
  role = cfg["agents"].get(job["agent"])
  if m["account_scope"] != account_scope(job["provider"]["kind"]):
    raise ValueError("Executor account profile differs from submitted profile")
  if role != job["configured_role"] or cfg["providers"].get(job["provider_name"]) != job["provider"]:
    raise ValueError("Provider or role changed while queued")
  if state.get("agents") is not None and job["agent"] not in state["agents"]:
    raise ValueError("Role left the session pool")
  if (m["automatic"] or not m["one_shot"]) and (state["mode"] != "auto" or not role.get("automatic")):
    raise ValueError("Parent disabled automatic dispatch while queued")
  task = accounting.load(job["task_id"])
  detached = not job.get("loop_id") and job.get("await_completion", True) is False
  if (
    task["session_id"] != job["session_id"]
    or job["id"] not in task["jobs"]
    or task["arm"] == "baseline"
    or (
      not detached
      and (task["status"] != "open" or not job.get("loop_id") and state.get("active_task") != job["task_id"])
    )
  ):
    raise ValueError("Owning task closed or changed while queued")
  if "mode_revision" in m and state.get("mode_revision", 0) != m["mode_revision"] and state["mode"] != "auto":
    raise ValueError("Parent revoked delegation after submission")
  if task.get("token_budget"):
    accounting.collect(task)
    if accounting.report(task)["total"]["processed_tokens"] >= task["token_budget"]:
      raise ValueError("Task token budget exhausted while queued")
  if job.get("loop_id"):
    controller = persistent_tasks.load(job["loop_id"])
    if controller.get("requested") != "run":
      raise InterruptedError("Persistent controller paused or cancelled before admission")
    if job.get("loop_cycle", 0) > controller["max_cycles"] or job["agent"] not in controller["authorized_agents"]:
      raise ValueError("Persistent controller cycle or agent grant changed")
    spent = persistent_tasks.usage(controller)
    if (
      spent["unknown_attempts"]
      or controller["token_budget"]
      and spent["tokens"]["processed_tokens"] >= controller["token_budget"]
    ):
      raise ValueError("Persistent budget exhausted or unavailable before admission")
  persistent_tasks.check_child_launch(job)
  capabilities.validate_grant(job)
  dispatch_policy.check_job(job)


def attach(jid: str, ticket: str | None) -> bool:
  """Consume the launch ticket exactly once, before worker.main can write or start inference."""
  with st.locked():
    job = st.job(jid)
    m = job.get("schedule")
    if not m:
      return ticket is None
    if (
      not ticket
      or m.get("ticket") != ticket
      or job.get("phase") != "scheduler_launching"
      or job["status"] != "queued"
      or m["node"] != local_node()
      or jid not in st.read("active.json", [])
    ):
      return False
    try:
      if job.get("cancel_requested"):
        raise InterruptedError("Cancelled before worker attachment")
      authorize(job)
    except (ValueError, InterruptedError) as exc:
      m.pop("ticket", None)
      settle_locked(job, "cancelled" if isinstance(exc, InterruptedError) else "failed", str(exc))
      return False
    cfg = config()
    if not cfg or cfg["identity"] != m["store"]:
      return False
    # SQL is an independent fence. A stale copy of the shared JSON ticket alone cannot start inference.
    with closing(Ledger(cfg)) as db, db.transaction():
      row = db.query("SELECT * FROM delegate_attempt WHERE id=?", (jid,)).fetchone()
      if not row or row["state"] != "launching" or row["fence"] != m["generation"]:
        return False
      db.verify(row, job)
      db.transition(dict(row), "running")
    m["attached"] = True
    job.update(
      phase="scheduler_attached",
      worker_identity=life.identity(os.getpid()),
      worker_pid=os.getpid(),
      launcher_identity=None,
    )
    m.pop("ticket")
    st.write("job-" + jid + ".json", job)
    st.sync_root()
    st.WORKER_FENCE = (jid, m["generation"])
    return True


def settle_locked(job: dict, status: str, error: str) -> None:
  job.update(
    status=status, error=error, phase="scheduler_stopped", finished_at=time.time(), launcher_identity=None
  )
  if job.get("schedule"):
    import retention

    job.setdefault("lifecycle_evidence", retention.seal(job))
    job.setdefault("retention_state", "hot")
    if job["id"] not in st.read("scheduler-inbox.json", []):
      st.write("scheduler-inbox.json", st.read("scheduler-inbox.json", []) + [job["id"]])
  st.write("job-" + job["id"] + ".json", job)
  active = st.read("active.json", [])
  if job["id"] in active:
    st.write("active.json", [j for j in active if j != job["id"]])


def ingest(db: Ledger, cfg: dict) -> None:
  with st.locked():
    registration.recover_locked()
    inbox = st.read("scheduler-inbox.json", [])
    if not inbox:
      return
    batch = inbox[:64]
    for jid in batch:
      job = st.job(jid)
      if job["schedule"]["store"] != cfg["identity"]:
        raise ValueError("Inbox belongs to another scheduler database")
      try:
        with db.transaction():
          db.register(job)
          if job["status"] not in life.ACTIVE:
            row = db.query("SELECT * FROM delegate_attempt WHERE id=?", (jid,)).fetchone()
            if row["state"] == "waiting":
              db.transition(dict(row), "terminal", finished=job["finished_at"])
      except ValueError as exc:
        issues = st.read("scheduler-quarantine.json", {})
        issues[jid] = str(exc)
        st.write("scheduler-quarantine.json", issues)
    st.write("scheduler-inbox.json", inbox[len(batch) :])


def reconcile_claims(db: Ledger) -> None:
  """Lease expiry alone never authorizes a replacement worker or frees a global slot."""
  rows = db.query(
    "SELECT * FROM delegate_attempt WHERE node=? AND state IN ('launching','running','recovery')", (local_node(),)
  ).fetchall()
  for raw in rows:
    row = dict(raw)
    job = st.job(row["id"])
    try:
      db.verify(row, job)
    except ValueError:
      if row["state"] != "recovery":
        with db.transaction():
          db.transition(row, "recovery")
      continue
    phase = job.get("phase")
    if phase != "waiting_capacity" and job["schedule"].get("generation") != row["fence"]:
      if row["state"] != "recovery":
        with db.transaction():
          db.transition(row, "recovery")
      continue
    if phase != "waiting_capacity" and not (
      row["state"] in {"running", "recovery"} and phase == "scheduler_launching"
    ):
      life.reconcile(row["id"], reap=True)
    with st.locked(), db.transaction():
      fresh = db.query("SELECT * FROM delegate_attempt WHERE id=?", (row["id"],)).fetchone()
      if not fresh or (fresh["state"], fresh["fence"]) != (row["state"], row["fence"]):
        continue
      current = st.job(row["id"])
      if current["status"] not in life.ACTIVE:
        if row["state"] in {"running", "recovery"} and not current["schedule"].get("attached"):
          if row["state"] != "recovery":
            db.transition(row, "recovery")
        elif not life.alive(current.get("worker_identity")) and not life.has_active_group(current):
          db.transition(row, "terminal", finished=current.get("finished_at") or time.time())
      elif current.get("phase") == "waiting_capacity":
        if row["state"] == "launching" and row["lease_until"] <= time.time():
          # attach requires SQL 'launching' and consumes it before executing even one model request.
          db.transition(row, "waiting")
        elif row["state"] == "running":
          db.transition(row, "recovery")
      elif current.get("phase") == "scheduler_launching" and not any(
        life.alive(current.get(k)) for k in ("launcher_identity", "worker_identity")
      ):
        if row["state"] == "launching":
          current["schedule"].pop("ticket", None)
          settle_locked(current, "failed", "Dispatcher stopped before ticket attachment; no inference authorized")
          db.transition(row, "terminal", finished=current["finished_at"])
        elif row["state"] == "running":
          db.transition(row, "recovery")
      elif life.alive(current.get("worker_identity")) and row["state"] == "running":
        if row["lease_until"] - time.time() < 20:
          db.query(
            "UPDATE delegate_attempt SET lease_until=? WHERE id=? AND fence=?",
            (time.time() + 45, row["id"], row["fence"]),
          )
      elif row["lease_until"] <= time.time() and row["state"] == "running":
        db.transition(row, "recovery")


def claim(db: Ledger, cfg: dict) -> tuple[dict, str] | None:
  import service

  # Serialize reservation with old (direct) admissions; hold through JSON publication.
  with st.locked():
    active = service.active_slots_locked()
    reservations = {
      r["id"]: (r["node"], r["provider"])
      for r in db.query(
        "SELECT id,node,provider FROM delegate_attempt WHERE state IN ('launching','running','recovery')"
      )
    }
    for jid in active:
      j = st.job(jid)
      reservations.setdefault(jid, ((j.get("execution_host") or {}).get("node", local_node()), j["provider_name"]))
    if (
      len(reservations) >= st.config()["max_concurrency"]
      or sum(n == local_node() for n, _ in reservations.values()) >= cfg["host_limit"]
    ):
      return None
    excluded = [
      p for p, limit in cfg["provider_limits"].items() if sum(v == p for _, v in reservations.values()) >= limit
    ]
    with db.transaction():
      row = db.next(local_node(), excluded)
      if not row:
        return None
      job = st.job(row["id"])
      try:
        db.verify(row, job)
      except ValueError:
        db.transition(row, "blocked")
        return None
      if job["status"] not in life.ACTIVE:
        if life.has_active_group(job) or life.alive(job.get("worker_identity")):
          db.transition(row, "recovery")
          return None
        db.transition(row, "terminal", finished=job.get("finished_at") or time.time())
        return None
      if job["phase"] != "waiting_capacity" or job["schedule"]["store"] != cfg["identity"]:
        db.transition(row, "recovery")
        return None
      try:
        if job.get("cancel_requested"):
          raise InterruptedError("Cancelled before scheduler admission")
        authorize(job)
      except (ValueError, InterruptedError) as exc:
        settle_locked(job, "cancelled" if isinstance(exc, InterruptedError) else "failed", str(exc))
        db.transition(row, "terminal", finished=job["finished_at"])
        return None
      fence = db.transition(row, "launching", claim=True)
    ticket = uuid.uuid4().hex
    job["schedule"].update(ticket=ticket, generation=fence)
    job.update(
      status="queued",
      phase="scheduler_launching",
      admitted_at=time.time(),
      execution_host=life.execution_host(),
      launcher_identity=life.identity(os.getpid()),
    )
    st.write("job-" + job["id"] + ".json", job)
    st.write("active.json", active + [job["id"]])
    st.sync_root()
    return job, ticket


def prelaunch(job: dict) -> None:
  """Recheck the frozen entry and provider reserve immediately before spawning, outside the state lock."""
  import runtime_image, service, budget, credentials

  image = job["runtime_image"]
  directory = Path(image["path"])
  if directory != st.root() / "runtimes" / image["digest"] or not (directory / "scheduler_db.py").is_file():
    raise ValueError("Scheduled launch requires a frozen runtime supporting fenced attachment")
  runtime_image.require_worker(job, directory)
  if (
    job["schedule"]["source_version"].get("verified") and source_version(job) != job["schedule"]["source_version"]
  ):
    raise ValueError("Declared inputs changed while queued")
  account = service.choose(job["role"], job["provider"], job["provider_name"], job["model"], job["effort"])
  if job["provider"]["kind"] == "antigravity" and account != job.get("agy_account_id"):
    raise ValueError("AGY account changed during queue wait; replan")
  quota = service.quota(job["provider_name"], session_id=job["session_id"])
  if job["provider"]["kind"] == "antigravity":
    import agy_worker
    if quota.get("agy_account_id") != job.get("agy_account_id"):
      raise ValueError("AGY account changed during quota check; replan")
    agy_worker.check_subscription(quota, job["model"], st.config()["quota_reserve_percent"])
  if job["provider"]["kind"] == "codex":
    service.check_quota(quota, st.config()["quota_reserve_percent"])
  remaining = budget.remaining(quota, "codex" if job["provider"]["kind"] == "codex" else "claude")
  if (
    quota.get("status") == "limited"
    or quota.get("data", {}).get("is_available") is False
    or (remaining is not None and remaining <= st.config()["quota_reserve_percent"])
  ):
    raise ValueError("Provider reserve or balance unavailable at scheduled launch")
  if job["provider"]["kind"] == "anthropic":
    credentials.environment(job["provider"])


def wake_address(cfg: dict) -> str:
  """Linux abstract socket scoped to this executor's user and scheduler store."""
  return "\0delegate-" + str(os.getuid()) + "-" + hashlib.sha256(cfg["identity"].encode()).hexdigest()


def wake(cfg: dict) -> None:
  """Best effort only. The durable inbox is authoritative, including after a restart."""
  try:
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sender:
      sender.setblocking(False)
      sender.sendto(b"1", wake_address(cfg))
  except OSError:
    pass


def wait_for_work(listener: socket.socket | None, timeout: float = 2) -> None:
  """Coalesce bursts while retaining the original recovery interval for older submitters."""
  if listener is None:
    time.sleep(timeout)
    return
  if select.select([listener], [], [], timeout)[0]:
    for _ in range(64):
      try:
        listener.recv(1)
      except BlockingIOError:
        break


def tick(db: Ledger, cfg: dict) -> bool:
  """Return True when a slow launch needs a fresh supervision pass before more work."""
  import service

  if cfg.get("mode") == "shadow":
    return False
  if st.read("scheduler-inbox.json", []) or st.read("dispatch-pending.json", []):
    ingest(db, cfg)
  if not db.query(
    "SELECT id FROM delegate_attempt WHERE node=? AND state IN ('waiting','launching','running','recovery') LIMIT 1",
    (local_node(),),
  ).fetchone():
    return False
  service.sweep_active()
  reconcile_claims(db)
  # Each attempt still takes its own transaction, quota check and fenced launch ticket.
  batch_deadline = time.monotonic() + 5
  for _ in range(min(cfg["host_limit"], 16)):
    if not db.query("SELECT 1 FROM delegate_attempt WHERE node=? AND state='waiting' LIMIT 1",
                    (local_node(),)).fetchone():
      break
    if config() != cfg:
      break
    claimed = claim(db, cfg)
    if not claimed:
      break
    launch(*claimed)
    if time.monotonic() >= batch_deadline:
      return True
  return False


def launch(job: dict, ticket: str) -> None:
  """Start one reserved job outside the admission lock."""
  try:
    prelaunch(job)
    child = subprocess.Popen(
      [sys.executable, "-B", str(Path(job["runtime_image"]["path"]) / "worker.py"), job["id"], ticket],
      env=st.worker_environment(),
      stdin=subprocess.DEVNULL,
      stdout=subprocess.DEVNULL,
      stderr=subprocess.DEVNULL,
      start_new_session=True,
    )
  except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
    with st.locked():
      current = st.job(job["id"])
      if current["phase"] == "scheduler_launching" and current["schedule"].get("ticket") == ticket:
        current["schedule"].pop("ticket")
        settle_locked(current, "failed", str(exc)[:1000])
    return
  with st.locked():
    current = st.job(job["id"])
    if current.get("phase") == "scheduler_launching" and current["schedule"].get("ticket") == ticket:
      current.update(worker_pid=child.pid, worker_identity=life.identity(child.pid), launcher_identity=None)
      st.write("job-" + job["id"] + ".json", current)
  life.watch_child(child, job["id"])


def observe_shadow(db: Ledger) -> None:
  with st.locked(), db.transaction():
    slots = [{"id": jid, "status": st.job(jid)["status"]} for jid in st.read("active.json", [])]
    db.query(
      """INSERT INTO delegate_shadow(node,at,slots) VALUES (?,?,?)
      ON CONFLICT(node) DO UPDATE SET at=excluded.at,slots=excluded.slots""",
      (local_node(), time.time(), json.dumps(slots)),
    )


def audit(db: Ledger, cfg: dict) -> dict:
  """Compare indexed live reservations without scanning legacy job directories or starting jobs."""
  with st.locked():
    active = set(st.read("active.json", []))
    outbox = set(st.read("scheduler-inbox.json", []))
    reserved = {
      r["id"]
      for r in db.query("SELECT id FROM delegate_attempt WHERE state IN ('launching','running','recovery')")
    }
    managed = {jid for jid in active if st.job(jid).get("schedule", {}).get("store") == cfg["identity"]}
    return {
      "legacy_active": len(active - managed),
      "managed_active": len(managed),
      "durable_outbox": len(outbox),
      "sql_reserved": len(reserved),
      "reservation_differences": sorted(managed ^ reserved)[:20],
    }


def serve() -> None:
  import fcntl

  os.umask(0o077)
  node = st.key(local_node())
  with st.lock_path("scheduler-" + node).open("a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    cfg = config()
    if not cfg or node not in cfg["nodes"]:
      raise ValueError("This node is not a configured executor")
    if cfg["mode"] in {"active", "drain"}:
      guard(cfg, True)
    db = Ledger(cfg)
    listener = None
    try:
      listener = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
      listener.bind(wake_address(cfg))
      listener.setblocking(False)
    except OSError:
      if listener is not None:
        listener.close()
      listener = None
    last_gc = last_beat = last_repair = 0.0
    repair_worker = None
    try:
      while True:
        current = config()
        if not current or current["identity"] != cfg["identity"]:
          raise ValueError("Scheduler state changed or disappeared; stopping this owner")
        continue_batch = tick(db, current)
        now = time.time()
        if now - last_beat >= 10:
          if current["mode"] == "shadow":
            observe_shadow(db)
          st.write(
            "scheduler-heartbeat-" + node + ".json",
            {
              "at": now,
              "node": node,
              "store": cfg["identity"],
              "mode": current["mode"],
              "next_waiting": db.queue_sample(node),
            },
          )
          last_beat = now
        if (current["mode"] != "shadow" and now - last_repair >= 60
            and (repair_worker is None or not repair_worker.is_alive())):
          import history_repair
          repair_worker = history_repair.start(node)
          last_repair = now
        if current.get("automatic_gc") and current["mode"] != "shadow" and now - last_gc >= 3600:
          import retention

          try:
            result = retention.collect(db, current, apply=True)
          except (OSError, ValueError, subprocess.SubprocessError) as exc:
            result = {"deferred": str(exc)[:500]}
          st.write("scheduler-gc-" + node + ".json", {"at": now, **result})
          last_gc = now
        if not continue_batch:
          wait_for_work(listener)
    finally:
      if listener is not None:
        listener.close()
      db.close()
