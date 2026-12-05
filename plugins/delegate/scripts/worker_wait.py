"""A Codex dynamic tool that waits in code while the control loop stays responsive."""
from pathlib import Path
from typing import Any
import hashlib
import json
import os
import queue
import stat
import tempfile
import threading
import time

import storage as st
import runtime
import source_inputs
from lifecycle import identity, alive

SPEC = {"type": "function", "name": "delegate_wait",
  "description": "Wait without repeated model calls for a completion file or a job-owned process to exit. Exactly one of path/pid. No shell, network or file contents are exposed. Use a file written atomically at successful completion; process exit alone does not prove success. timeout_seconds=0 waits until ready or job cancellation/deadline warning. Prefer this to repeated short polling of long computations.",
  "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "pid": {"type": "integer"},
    "timeout_seconds": {"type": "integer", "minimum": 0, "maximum": 86400},
    "checkpoint_note": {"type": "string", "maxLength": 500, "description": "Completed stage and exact resume step, without secrets."},
    "checkpoint_file": {"type": "string", "description": "Existing declared output relative to cwd, up to 1 MiB, to save before waiting."},
    "progress_file": {"type": "string", "description": "Optional cwd-relative JSON file with integer completed and total counters, updated atomically by the computation."}},
    "additionalProperties": False}}


def save_artifact(job: dict[str, Any], name: str, *, source: str) -> dict[str, Any]:
  """Atomically preserve the latest explicitly declared small output before the backend can time out."""
  if source not in {"wait", "progress"}:
    raise ValueError("Invalid checkpoint source")
  cwd = Path(job["cwd"])
  if not any(cwd / name == cwd / output for output in (job.get("output_files") or [])):
    raise ValueError("checkpoint_file must name a declared output_file relative to cwd")
  item = source_inputs.read(cwd, name)
  if item is None:
    raise ValueError("Checkpoint output does not exist; save it before waiting")
  data, _ = item
  # Write the inactive slot. Until the job JSON is atomically published, the
  # preceding receipt and its bytes must stay usable (also after a crash).
  current = st.job(job["id"])
  previous = (current.get(source + "_checkpoint") or {}).get("artifact") or current.get("last_wait_artifact") or {}
  slot = 1 if previous.get("source") == source and previous.get("slot") == 0 else 0
  dest = st.root() / f"{source}-artifact-{st.key(job['id'])}-{slot}.bin"
  with tempfile.NamedTemporaryFile(dir=dest.parent, prefix=".wait-checkpoint-", delete=False) as out:
    try:
      out.write(data)
      out.flush()
      os.fsync(out.fileno())
      os.replace(out.name, dest)
    finally:
      Path(out.name).unlink(missing_ok=True)
  return {"file": name, "source": source, "slot": slot, "saved_path": str(dest), "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
          "saved_at": time.time()}


def read_progress(cwd: Path, name: str) -> dict[str, Any]:
  """Read a small computation manifest, returning only validated counters and checkpoint fields."""
  try:
    name = source_inputs.validate([name])[0]
    directory, leaf = source_inputs.parent(cwd, name)
    try:
      fd = os.open(leaf, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
      with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 4096:
          return {"status": "invalid"}
        raw = stream.read(4097)
    finally:
      os.close(directory)
    if len(raw) <= 4096:
      progress = json.loads(raw)
      if isinstance(progress, dict):
        done, total = progress.get("completed"), progress.get("total")
        if type(done) is int and type(total) is int and 0 <= done <= total and 0 < total <= 2**53 - 1:
          sample = {"status": "reported", "completed": done, "total": total, "source_version": f"{info.st_ino}/{info.st_mtime_ns}/{info.st_size}"}
          if isinstance(progress.get("checkpoint_note"), str):
            sample["checkpoint_note"] = progress["checkpoint_note"][:500]
          if "checkpoint_file" in progress:
            sample["checkpoint_file"] = source_inputs.validate([progress["checkpoint_file"]])[0]
          return sample
    return {"status": "invalid"}
  except FileNotFoundError:
    return {"status": "not_yet_available"}
  except (OSError, ValueError, RecursionError):
    return {"status": "unreadable"}


class ProgressMonitor:
  """Sample a declared computation manifest on existing worker heartbeats, with no inference."""

  def __init__(self, job: dict[str, Any], path: str | None = None) -> None:
    self.job = job
    self.path = path or job.get("progress_file")
    self.next_sample = 0.0
    self.last: dict[str, Any] | None = None

  def sample(self, force: bool = False) -> None:
    if not self.path:
      return
    now = time.monotonic()
    if not force and now < self.next_sample:
      return
    self.next_sample = now + 15
    sample = read_progress(Path(self.job["cwd"]), self.path)
    if sample.get("status") == "reported" and sample == self.job.get("_progress_before_launch"):
      sample = {"status": "preexisting"}
    if sample == self.last:
      return
    if self.last is None and sample.get("source_version"):
      reported = st.job(self.job["id"]).get("computation_progress") or {}
      if reported.get("file") == self.path and reported.get("source_version") == sample["source_version"]:
        self.last = sample
        return
    stamp = time.time()
    updates = {"computation_progress": {k: sample[k] for k in ("status", "completed", "total", "source_version") if k in sample}}
    updates["computation_progress"].update(file=self.path, observed_at=stamp)
    if sample["status"] == "reported":
      checkpoint = {"recorded_at": stamp, "progress_file": self.path, "completed": sample["completed"],
                    "total": sample["total"], "note": sample.get("checkpoint_note", "")}
      if sample.get("checkpoint_file"):
        try:
          artifact = save_artifact(self.job, sample["checkpoint_file"], source="progress")
          updates["last_wait_artifact"] = artifact
          checkpoint["artifact"] = artifact
        except (OSError, ValueError) as exc:
          checkpoint["artifact_error"] = str(exc)[:500]
      # Keep the last valid program checkpoint even if a later observation is missing.
      updates["progress_checkpoint"] = checkpoint
    st.update_job(self.job["id"], **updates)
    self.last = sample


def meter_sample(job: dict[str, Any]) -> dict[str, Any]:
  """Sample explicit backend counters; a token update is not a model invocation."""
  usage = job.get("usage_delta") or {}
  inp, cached, out = (usage.get(k) for k in ("inputTokens", "cachedInputTokens", "outputTokens"))
  noncached = None
  if all(type(v) is int and v >= 0 for v in (inp, cached, out)) and inp >= cached:
    noncached = inp - cached + out
  calls = usage.get("modelCalls")
  return {"noncached_tokens": noncached, "model_calls": calls if type(calls) is int and calls >= 0 else None,
          "usage_observed_at": job.get("usage_observed_at")}


def close_wait_meter(current: dict[str, Any]) -> None:
  """Attach boundary snapshots to the wait and aggregate only monotonic observed deltas."""
  wait = current["worker_wait"]
  start, end = wait.get("meter_start", {}), meter_sample(current)
  wait["meter_end"] = end
  totals = current.setdefault("wait_meter", {"finished": 0})
  totals["finished"] += 1
  for key in ("noncached_tokens", "model_calls"):
    a, b = start.get(key), end[key]
    # Identical observation timestamps are one stale sample, not a measured zero.
    first, last = start.get("usage_observed_at"), end.get("usage_observed_at")
    measured = (a is not None and b is not None and b >= a and isinstance(first, (int, float))
                and isinstance(last, (int, float)) and last > first)
    wait[key + "_delta"] = b - a if measured else None
    if measured:
      totals[key] = totals.get(key, 0) + b - a
      totals[key + "_windows"] = totals.get(key + "_windows", 0) + 1
  recent = current.setdefault("wait_meter_recent", [])
  recent.append({key: wait.get(key) for key in ("started_at", "finished_at", "meter_start", "meter_end",
                                                "noncached_tokens_delta", "model_calls_delta")})
  del recent[:-32]


class Waiter:
  """Own at most one asynchronous condition wait; never start another inference turn."""

  def __init__(self, job: dict[str, Any]) -> None:
    self.job = job
    self.stop = threading.Event()
    self.results: queue.Queue[tuple[Any, dict[str, Any]]] = queue.Queue()
    self.thread: threading.Thread | None = None

  def start(self, message: dict[str, Any]) -> None:
    """Validate and launch a tool wait without blocking event/steering processing."""
    if self.thread and self.thread.is_alive():
      raise ValueError("One delegate_wait is already active")
    arguments = message["params"]["arguments"]
    if isinstance(arguments, str):
      arguments = json.loads(arguments)
    if not isinstance(arguments, dict) or set(arguments) - SPEC["inputSchema"]["properties"].keys():
      raise ValueError("Invalid delegate_wait arguments")
    path, pid = arguments.get("path"), arguments.get("pid")
    if (path is None) == (pid is None):
      raise ValueError("Specify exactly one of path or pid")
    seconds = arguments.get("timeout_seconds", 0)
    if type(seconds) is not int or not 0 <= seconds <= 86400:
      raise ValueError("timeout_seconds must be 0..86400")
    note = arguments.get("checkpoint_note", "")
    if not isinstance(note, str) or len(note) > 500:
      raise ValueError("checkpoint_note must be at most 500 characters")
    names = {}
    for field in ("checkpoint_file", "progress_file"):
      if field in arguments:
        names[field] = source_inputs.validate([arguments[field]])[0]
    target, process = None, None
    if path is not None:
      if not isinstance(path, str) or not path:
        raise ValueError("path must be non-empty")
      target = Path(self.job["cwd"]) / path
      self.validate_path(target)
    else:
      if type(pid) is not int or pid < 1:
        raise ValueError("pid must be positive")
      rows = runtime.processes(st.job(self.job["id"])).get("processes", [])
      row = next((r for r in rows if r["pid"] == pid), None)
      if not row:
        matches = [r for r in rows if r["namespace_pids"] and r["namespace_pids"][-1] == pid]
        row = matches[0] if len(matches) == 1 else None
      if not row:
        raise ValueError("PID is not a currently verified child of this job; use an explicit completion file")
      process = identity(row["pid"])
      if not process or process != row["identity"]:
        raise ValueError("Process exited before wait registration; verify its completion artifact")
    parent_progress = self.job.get("progress_file")
    if names.get("progress_file") and parent_progress and names["progress_file"] != parent_progress:
      raise ValueError("Use the progress_file declared by the parent")
    self.stop.clear()
    wait = {"state": "waiting", "path": str(target) if target else None,
            "pid": process["pid"] if process else None, "started_at": time.time(), "inference_calls": 0}
    updates: dict[str, Any] = {"worker_wait": wait}
    if note or "checkpoint_file" in names:
      checkpoint = {"recorded_at": time.time(), "note": note}
      if "checkpoint_file" in names:
        artifact = save_artifact(self.job, names["checkpoint_file"], source="wait")
        updates["last_wait_artifact"] = artifact
        checkpoint["artifact"] = artifact
      updates["wait_checkpoint"] = checkpoint
    if parent_progress or names.get("progress_file"):
      wait["progress_file"] = parent_progress or names["progress_file"]
    wait["meter_start"] = meter_sample(st.job(self.job["id"]))
    st.update_job(self.job["id"], **updates)
    self.thread = threading.Thread(target=self._wait, args=(message["id"], target, process, seconds,
                                  None if parent_progress else names.get("progress_file")), daemon=True)
    self.thread.start()

  def validate_path(self, target: Path) -> None:
    """Allow only workspace paths, rechecking symlink resolution on every probe."""
    roots = [Path(self.job[k]).resolve() for k in ("cwd", "source_cwd") if self.job.get(k)]
    if not any(target.resolve().is_relative_to(root) for root in roots):
      raise ValueError("Completion file must be inside this job's workspace/source directory")

  def _wait(self, request_id: Any, target: Path | None, process: dict[str, Any] | None, seconds: int,
            progress_file: str | None) -> None:
    started = time.monotonic()
    status = "stopped"
    success = True
    monitor = ProgressMonitor(self.job, progress_file) if progress_file else None
    try:
      while not self.stop.is_set():
        if monitor:
          monitor.sample()
        if target:
          self.validate_path(target)
          if target.is_file():
            status = "file_exists"
            break
        elif not alive(process):
          status = "process_exited; exit status unknown, verify artifacts"
          break
        if seconds and time.monotonic() - started >= seconds:
          status = "wait_timeout"
          break
        self.stop.wait(2)
      if monitor:
        monitor.sample(force=True)
    except Exception as exc:
      status, success = str(exc), False
    result = {"state": status, "elapsed_seconds": round(time.monotonic() - started, 1), "inference_calls": 0}
    job_id = self.job["id"]
    with st.locked():
      current = st.job(job_id)
      current["worker_wait"] = {**current["worker_wait"], **result, "finished_at": time.time()}
      close_wait_meter(current)
      current["worker_wait_total_seconds"] = round(current.get("worker_wait_total_seconds", 0) + result["elapsed_seconds"], 1)
      st.write("job-" + st.key(job_id) + ".json", current)
    self.results.put((request_id, {"success": success,
      "contentItems": [{"type": "inputText", "text": json.dumps(result)}]}))

  def drain(self, rpc: Any) -> None:
    """Deliver only completed waits; no response is sent during the waiting period."""
    while True:
      try:
        request_id, result = self.results.get_nowait()
      except queue.Empty:
        break
      rpc.send({"id": request_id, "result": result})

  def close(self) -> None:
    """Stop a wait before backend teardown or timeout checkpoint steering."""
    self.stop.set()
    if self.thread:
      self.thread.join(timeout=3)

  def __enter__(self) -> "Waiter":
    return self

  def __exit__(self, *args: Any) -> None:
    self.close()
    current = st.job(self.job["id"])
    st.update_job(self.job["id"], shutdown_observation={**runtime.processes(current),
      "active_commands": current.get("active_commands", []), "observed_at": time.time(),
      "note": "Before backend teardown: raw child count includes runtime helpers. Inspect process_kind and cleanup; helper presence alone is not unfinished computation."})
