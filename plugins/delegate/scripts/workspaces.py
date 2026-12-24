"""Owned, cancellable worktree preparation with durable recovery receipts."""
from pathlib import Path, PurePosixPath
from collections.abc import Callable
from tempfile import TemporaryDirectory
from typing import Any
from contextvars import ContextVar
import os
import ast
import subprocess
import time

import storage as st
import source_inputs
from lifecycle import group_running, has_active_group, identity, mark_helper, stop_owned

DEFAULT_TIMEOUT = 600
_CLEANUP = ContextVar("delegate_workspace_cleanup", default=False)
_STDLIB_POPEN = subprocess.Popen


def git_environment() -> dict[str, str]:
  """Isolate Git's repository and pathspec settings while preserving author identity."""
  return {
    k: v for k, v in st.worker_environment().items()
    if not k.startswith("GIT_") or k.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))
  }


def _run_git(
  cmd: list[str],
  env: dict[str, str],
  timeout: int,
) -> subprocess.CompletedProcess[str]:
  """Run a short Git preflight command, isolating stdlib Popen from worker-spawn patches."""
  if (
    getattr(subprocess.Popen, "__module__", "").startswith("unittest.mock")
    and not getattr(subprocess.run, "__module__", "").startswith("unittest.mock")
  ):
    with _STDLIB_POPEN(
      cmd,
      stdin=subprocess.DEVNULL,
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      env=env,
    ) as proc:
      try:
        out, err = proc.communicate(timeout=timeout)
      except subprocess.TimeoutExpired:
        proc.kill()
        proc.communicate()
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, os.fsdecode(out), os.fsdecode(err))
  result = subprocess.run(cmd, capture_output=True, env=env, timeout=timeout)
  return subprocess.CompletedProcess(cmd, result.returncode, os.fsdecode(result.stdout), os.fsdecode(result.stderr))


def run(job_id: str, cwd: str, *args: str, timeout: float | None = None,
        phase: str = "preparing-worktree") -> str:
  """Run one owned Git process with configurable timeout, heartbeats and cancellation."""
  seconds = timeout if timeout is not None else st.config().get("worktree_timeout_seconds", DEFAULT_TIMEOUT)
  if _CLEANUP.get():
    seconds = min(seconds, 60)
  if not _CLEANUP.get() and st.job(job_id).get("cancel_requested"):
    raise InterruptedError("Workspace preparation cancelled")
  env = git_environment()
  command = ["git", "-C", cwd, *args]
  mark_helper(job_id, True, phase=phase, heartbeat=time.time())
  try:
    proc = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            env=env, text=True, start_new_session=True)
  except OSError:
    mark_helper(job_id, False)
    raise
  record = identity(proc.pid, include_zombies=True)
  try:
    mark_helper(job_id, False, record, workspace_git_identity=record)
    if args[:2] == ("worktree", "add"):
      receipt(job_id, checkout_identity=record)
    until = time.monotonic() + seconds
    last_heartbeat = time.monotonic()
    while True:
      if not _CLEANUP.get() and st.job(job_id).get("cancel_requested"):
        raise InterruptedError("Workspace preparation cancelled")
      remaining = until - time.monotonic()
      if remaining <= 0:
        raise subprocess.TimeoutExpired(command, seconds)
      try:
        output, error = proc.communicate(timeout=min(2, remaining))
        break
      except subprocess.TimeoutExpired:
        if time.monotonic() - last_heartbeat >= 10:
          st.update_job(job_id, heartbeat=time.time())
          last_heartbeat = time.monotonic()
    if proc.returncode:
      raise subprocess.CalledProcessError(proc.returncode, command, output, error)
    return output if "\0" in output else output.strip()
  finally:
    stop_owned(proc, record)
    proc.stdout.close()
    proc.stderr.close()


def registered(job_id: str, source: str, path: Path) -> dict[str, str] | None:
  """Locate only the exact target in Git's administrative registry."""
  raw = run(job_id, source, "-c", "core.quotePath=false", "worktree", "list", "--porcelain")
  for block in raw.split("\n\n"):
    row = {}
    for field in block.splitlines():
      name, _, value = field.partition(" ")
      row[name] = value
    if row.get("worktree", "").startswith('"'):
      row["worktree"] = ast.literal_eval(row["worktree"])
    if row.get("worktree") and Path(row["worktree"]).resolve() == path.resolve():
      return row
  return None


def receipt(job_id: str, **updates: Any) -> None:
  """Preserve setup ownership/stage independently of the eventual model outcome."""
  with st.locked():
    value = st.job(job_id)
    value["workspace_setup"] = {**value.get("workspace_setup", {}), **updates, "updated_at": time.time()}
    st.write("job-" + job_id + ".json", value)


def unlock(job_id: str, source: str, path: Path) -> None:
  """Unlock only this operation's known lock, once its checkout group has stopped."""
  setup = st.job(job_id)["workspace_setup"]
  if group_running(setup.get("checkout_identity")):
    raise ValueError("Checkout group still running; preserve worktree lock")
  row = registered(job_id, source, path)
  if not row or "locked" not in row:
    receipt(job_id, lock_released=True)
    return
  if row["locked"] not in {setup["lock_reason"], "initializing"}:
    receipt(job_id, lock_released=False)
    raise ValueError("Worktree has an unexpected lock owner; preserve it for inspection")
  run(job_id, source, "worktree", "unlock", str(path))
  receipt(job_id, lock_released=True)


def verify(job_id: str, source: str, path: Path, base: str) -> bool:
  """Require a complete clean detached checkout linked to the expected source."""
  if path.is_symlink() or path.resolve() != Path(st.job(job_id)["workspace_setup"]["path"]):
    return False
  row = registered(job_id, source, path)
  if not row or row.get("HEAD") != base or "detached" not in row or not path.is_dir():
    return False
  if Path(run(job_id, str(path), "rev-parse", "--show-toplevel")).resolve() != path.resolve():
    return False
  source_common = (Path(source) / run(job_id, source, "rev-parse", "--git-common-dir")).resolve()
  target_common = (path / run(job_id, str(path), "rev-parse", "--git-common-dir")).resolve()
  gitdir = Path(run(job_id, str(path), "rev-parse", "--absolute-git-dir")).resolve()
  if target_common != source_common or not gitdir.is_relative_to(source_common / "worktrees"):
    return False
  if (gitdir / "index.lock").exists() or run(job_id, str(path), "rev-parse", "HEAD") != base:
    return False
  return not run(job_id, str(path), "status", "--porcelain", "--untracked-files=all")


def rollback(job_id: str, source: str, path: Path) -> None:
  """Remove only a clean owned checkout; preserve partial/changed artifacts explicitly."""
  setup = st.job(job_id)["workspace_setup"]
  if not setup.get("created_by_job"):
    return
  if path.is_symlink() or path.resolve() != Path(setup["path"]):
    receipt(job_id, status="retained", cleanup_error="Workspace path identity changed; preserve it for inspection")
    return
  token = _CLEANUP.set(True)
  try:
    unlock(job_id, source, path)
    row = registered(job_id, source, path)
    if row:
      if run(job_id, str(path), "ls-files", "--others", "--directory"):
        raise ValueError("Untracked or ignored workspace artifacts retained for inspection")
      # Never force removal of modified, untracked or incomplete files. The exact
      # path stays in the failed receipt instead of silently leaking a locked tree.
      run(job_id, source, "worktree", "remove", str(path))
    if path.exists():
      receipt(job_id, status="retained", cleanup_error="Unregistered files retained for inspection", lock_released=True)
    else:
      receipt(job_id, status="removed", lock_released=True)
  except Exception as exc:
    receipt(job_id, status="retained", cleanup_error=str(exc), recovery="Inspect this exact path; do not retry a write there")
  finally:
    _CLEANUP.reset(token)


def _probe(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
  literal = ["--literal-pathspecs"] if args[0] in {"diff", "ls-files", "ls-tree"} else []
  return _run_git(
    ["git", *literal, "-c", "core.fsmonitor=false", "-C", str(cwd), *args],
    env={**git_environment(), "GIT_OPTIONAL_LOCKS": "0"}, timeout=15,
  )


def _require_checkout(cwd: Path, resume: bool = False) -> tuple[Path, str]:
  remedy = (
    "Restore the original worktree or start a fresh task."
    if resume else "Choose a Git checkout with an existing commit. For inspection only, use permissions='read-only'."
  )
  try:
    top = _probe(cwd, "rev-parse", "--show-toplevel")
    if top.returncode != 0 or not top.stdout.strip():
      raise ValueError(f"Worktree delegation requires a Git checkout at cwd {str(cwd)!r}. {remedy}")
    head = _probe(cwd, "rev-parse", "--verify", "HEAD^{commit}")
    if head.returncode != 0:
      raise ValueError(f"Worktree delegation requires a valid Git HEAD at cwd {str(cwd)!r}. {remedy}")
  except (OSError, subprocess.TimeoutExpired) as exc:
    raise ValueError(f"Could not verify Git checkout at cwd {str(cwd)!r}. {remedy} {exc}") from None
  return Path(top.stdout.removesuffix("\n")).resolve(), head.stdout.strip()


def _ignore_args(paths: list[str]) -> list[str]:
  # check-ignore rejects --literal-pathspecs. A ./ prefix disables pathspec magic;
  # check-ignore tests the literal pathname, including embedded wildcard characters.
  return ["check-ignore", "--no-index", "--", *("./" + name for name in paths)]


def _reject_ignored(root: Path, output: str) -> None:
  if output:
    raise ValueError(
      f"Git ignores declared commit_paths at worktree root for {str(root)!r}: {output.rstrip()}. "
      "Choose commit paths Git can track or update the applicable ignore rules before submitting."
    )


def check_commit_paths(root: Path, paths: list[str], read_git: Callable[..., str]) -> None:
  """Reject ignored explicit paths while allowing exact paths already tracked."""
  if not paths:
    return
  tracked = set(read_git(root, "ls-files", "-z", "--", *paths).split("\0"))
  pending = [name for name in paths if PurePosixPath(name).as_posix() not in tracked]
  if pending:
    _reject_ignored(root, read_git(root, *_ignore_args(pending)))


def _read_probe(cwd: Path, *args: str) -> str:
  result = _probe(cwd, *args)
  if result.returncode and not (args[0] == "check-ignore" and result.returncode == 1):
    raise ValueError(f"Could not check Git paths at {str(cwd)!r}: {result.stderr.strip()}")
  return result.stdout


def preflight_resume(cwd: str, worktree: str | None, commit_paths: list[str]) -> None:
  """Validate the resumed checkout and its current ignore rules without touching its index."""
  root, _ = _require_checkout(Path(cwd), resume=True)
  if not worktree or root != Path(worktree).resolve():
    raise ValueError(f"Resume cwd {cwd!r} is outside its original Git worktree; start a fresh task.")
  check_commit_paths(root, commit_paths, _read_probe)


def _preflight_commit_paths(
  root: Path, base: str, paths: list[str], inputs: list[str], automatic: list[str],
) -> None:
  """Evaluate the relevant ignore files from detached HEAD plus selected draft overlays."""
  pending = []
  pending_names = set()
  directories = set()
  for name in paths:
    rel = PurePosixPath(name).as_posix()
    kind = _probe(root, "cat-file", "-t", f"{base}:{rel}").stdout.strip()
    if kind in {"blob", "commit"}:
      continue
    pending.append(name)
    pending_names.add(rel)
    if kind == "tree":
      directories.add(rel)
  if not pending:
    return
  ignore_files = {
    (parent / ".gitignore").as_posix()
    for name in pending for parent in PurePosixPath(name).parents
  }
  selected = set(inputs)
  auto_candidates = sorted(set(automatic) - selected)
  if auto_candidates:
    changed = _read_probe(root, "diff", "--name-only", "-z", base, "--", *auto_candidates)
    untracked = _read_probe(root, "ls-files", "--others", "--exclude-standard", "-z", "--", *auto_candidates)
    candidates = set(auto_candidates)
    selected.update(candidates & (set(changed.split("\0")) | set(untracked.split("\0"))))
  for name in selected:
    directories.update(p.as_posix() for p in PurePosixPath(name).parents if p.as_posix() in pending_names)
  head_rules = ignore_files - selected
  blobs = {}
  if head_rules:
    entries = _read_probe(root, "ls-tree", "-z", base, "--", *sorted(head_rules))
    for entry in entries.split("\0"):
      metadata, _, name = entry.partition("\t")
      if name in head_rules:
        mode, _, oid = metadata.split()
        if mode in {"100644", "100755"}:
          blobs[name] = oid
  common = (root / _read_probe(root, "rev-parse", "--git-common-dir").removesuffix("\n")).resolve()
  with TemporaryDirectory(prefix="delegate-ignore-") as scratch:
    tree = Path(scratch) / "tree"
    admin = Path(scratch) / "git"
    tree.mkdir()
    admin.mkdir()
    # Supply detached HEAD and the shared config/info/exclude without registering a
    # worktree or writing an index. Git reads only the projected ignore rules.
    (admin / "HEAD").write_text(base + "\n")
    (admin / "commondir").write_text(str(common) + "\n")
    for directory in directories:
      (tree / directory).mkdir(parents=True, exist_ok=True)
    for name in sorted(blobs.keys() | (ignore_files & selected)):
      if name in selected:
        item = source_inputs.read(root, name)
        if item is None:
          continue
        data = item[0]
      else:
        data = os.fsencode(_read_probe(root, "cat-file", "blob", blobs[name]))
      target = tree / name
      target.parent.mkdir(parents=True, exist_ok=True)
      target.write_bytes(data)
    result = _probe(tree, f"--git-dir={admin}", f"--work-tree={tree}", *_ignore_args(pending))
    # Any projection-specific Git error is checked against the actual checkout by the worker.
    if result.returncode in {0, 1}:
      _reject_ignored(root, result.stdout)


def preflight_source(
  cwd: str,
  source_inputs_list: list[str] | None = None,
  source_inputs_base: str = "repo",
  required_files: list[str] | None = None,
  snapshot_required_files: bool = False,
  commit_paths: list[str] | None = None,
) -> dict[str, Any]:
  """Validate source repo cleanliness and HEAD/snapshot availability before starting a worker.

  Args:
    cwd: Requested source working directory.
    source_inputs_list: Explicit draft paths passed via ``source_inputs``.
    source_inputs_base: Base for ``source_inputs`` (``repo`` or ``cwd``).
    required_files: Declared required input file paths.
    snapshot_required_files: Whether dirty/untracked ``required_files`` will be snapshotted.
    commit_paths: Literal commit paths relative to the future worktree root.

  Returns:
    Summary of the source repository and its dirty paths.

  Raises:
    ValueError: If the checkout/HEAD is unavailable, source drafts require selection,
      a required file is missing from the checkout and snapshot, or a commit path is ignored.
  """
  workdir = Path(cwd).resolve()
  top, base = _require_checkout(workdir)
  inputs = source_inputs.repository_paths(top, workdir, source_inputs_list or [], source_inputs_base)
  status = _read_probe(top, "status", "--porcelain", "-z", "--untracked-files=normal")
  dirty_paths: list[str] = []
  untracked_set: set[str] = set()
  parts = status.split("\0")
  idx = 0
  while idx < len(parts):
    entry = parts[idx]
    idx += 1
    if len(entry) < 4:
      continue
    xy = entry[:2]
    rel_path = entry[3:]
    dirty_paths.append(rel_path)
    if xy == "??":
      untracked_set.add(rel_path)
    if xy[0] in {"R", "C"} and idx < len(parts):
      orig_path = parts[idx]
      idx += 1
      dirty_paths.append(orig_path)
  if not inputs and not snapshot_required_files and dirty_paths:
    raise ValueError(
      "Write delegation requires a clean source repository (dirty/untracked: "
      + ", ".join(dirty_paths[:8])
      + "). Pass snapshot_required_files=true with required_files=[...], "
      + "or select exact source_inputs=[...] file paths; no worker was started."
    )
  if required_files and not snapshot_required_files:
    inputs_set = set(inputs)
    for req in required_files:
      abs_req = Path(os.path.abspath(workdir / req))
      try:
        rel = abs_req.relative_to(top).as_posix()
      except ValueError:
        continue
      if rel == "." or rel in inputs_set:
        continue
      in_head = _probe(top, "cat-file", "-e", base + ":" + rel).returncode == 0
      if rel in untracked_set or not in_head:
        raise ValueError(
          "Required input is untracked/absent from HEAD and will not exist in the isolated worktree: "
          + rel + ". Include it in source_inputs or set snapshot_required_files=true; no worker was started."
        )
  if commit_paths:
    automatic = []
    if snapshot_required_files:
      for name in required_files or []:
        path = Path(os.path.abspath(workdir / name))
        if path.is_relative_to(top):
          automatic.append(path.relative_to(top).as_posix())
    _preflight_commit_paths(top, base, commit_paths, inputs, automatic)
  return {"git_repo": True, "source_root": str(top), "dirty_count": len(dirty_paths)}


def prepare(value: dict[str, Any]) -> str:
  """Create one isolated worktree and recover a completed checkout after timeout."""
  job_id = value["id"]
  source = value["source_cwd"]
  top = Path(run(job_id, source, "rev-parse", "--show-toplevel")).resolve()
  inputs = source_inputs.repository_paths(top, Path(source).resolve(), value.get("source_inputs") or [],
    value.get("source_inputs_base", "repo"))
  automatic = value.get("snapshot_required_files", False)
  if automatic:
    selected = []
    required = []
    for name in value.get("required_files", []):
      path = Path(os.path.abspath(Path(source) / name))
      try:
        relative = path.relative_to(top).as_posix()
      except ValueError:
        required.append(name)  # External read-only data is preflighted, never copied.
        continue
      selected.extend(source_inputs.validate([relative]))
      required.append(os.path.relpath(path, source))
    if selected:
      changed = run(job_id, str(top), "--literal-pathspecs", "diff", "--name-only", "-z", "HEAD", "--", *selected)
      untracked = run(job_id, str(top), "--literal-pathspecs", "ls-files", "--others", "--exclude-standard", "-z", "--", *selected)
      dirty = set(changed.split("\0")) | set(untracked.split("\0"))
      inputs = source_inputs.validate(list(dict.fromkeys([*inputs, *(p for p in selected if p in dirty)])) or None)
    st.update_job(job_id, required_files=required)
  snapshot_value = {**value, "source_inputs": inputs}
  if not inputs and not automatic and run(job_id, str(top), "status", "--porcelain", "--untracked-files=normal"):
    raise ValueError("Write delegation requires a clean source repository. Preserve current changes first; "
                     "or select exact source_inputs file paths to snapshot current drafts into an isolated worktree.")
  if "160000 " in run(job_id, str(top), "ls-files", "--stage"):
    raise ValueError("Choose the actual nested repository; automatic submodule checkout is not supported")
  target = st.worktree_root() / job_id
  target.parent.mkdir(mode=0o700, exist_ok=True)
  if target.is_symlink():
    raise ValueError("Workspace target is a symlink; preserve and inspect it")
  target = target.resolve()
  if target.exists() or registered(job_id, str(top), target):
    raise ValueError("Workspace target already exists or is registered; preserve and inspect it")
  base = run(job_id, str(top), "rev-parse", "HEAD")
  snapshot = None
  if inputs:
    if run(job_id, str(top), "ls-files", "--unmerged"):
      raise ValueError("Resolve source index conflicts before taking source_inputs")
    try:
      ignored = run(job_id, str(top), "check-ignore", "--", *inputs)
    except subprocess.CalledProcessError as exc:
      if exc.returncode != 1:
        raise ValueError("Could not validate source_inputs ignore rules; paths may cross symlinks or Git metadata is unavailable") from None
    else:
      if ignored:
        raise ValueError("source_inputs cannot include ignored files; select reviewed source/document files")
    raw = run(job_id, str(top), "--literal-pathspecs", "ls-tree", "-r", "--name-only", "-z", base, "--", *inputs)
    snapshot = source_inputs.capture(snapshot_value, top, base, set(raw.split("\0")))
    if run(job_id, str(top), "rev-parse", "HEAD") != base:
      raise ValueError("Source HEAD changed during snapshot capture; retry after the edit finishes")
  cwd = target / Path(source).resolve().relative_to(top)
  reason = "delegate-workspace-" + job_id
  st.update_job(job_id, worktree=str(target), base_commit=base)
  receipt(job_id, status="creating", path=str(target), source_root=str(top), base_commit=base,
          created_by_job=True, lock_reason=reason,
          timeout_seconds=st.config().get("worktree_timeout_seconds", DEFAULT_TIMEOUT))
  try:
    try:
      # Git 2.31 has no add --reason or list -z; the setup receipt owns the exact
      # fresh target, including Git's temporary "initializing" lock on failure.
      run(job_id, str(top), "worktree", "add", "--detach", str(target), base)
    except subprocess.TimeoutExpired:
      # run() has already stopped the entire owned Git group before validation.
      receipt(job_id, checkout_identity=st.job(job_id).get("workspace_git_identity"), timed_out=True, status="checking-timeout")
      if not verify(job_id, str(top), target, base):
        raise
      receipt(job_id, recovered_after_timeout=True)
    else:
      receipt(job_id, checkout_identity=st.job(job_id).get("workspace_git_identity"))
      if not verify(job_id, str(top), target, base):
        raise ValueError("Worktree checkout did not pass identity/HEAD/cleanliness validation")
    unlock(job_id, str(top), target)
    if snapshot:
      source_inputs.apply(value, target, snapshot)
    if not cwd.is_dir():
      raise ValueError("Original source subdirectory is missing in the prepared worktree")
    receipt(job_id, status="ready", lock_released=True)
    st.update_job(job_id, cwd=str(cwd), phase="workspace-ready")
    return str(cwd)
  except BaseException:
    current = st.job(job_id)
    if has_active_group(current):
      receipt(job_id, status="cleanup-unconfirmed", recovery="Checkout process still running; inspect before cleanup")
    else:
      rollback(job_id, str(top), target)
    raise
