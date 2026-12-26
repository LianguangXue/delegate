"""Valid bounded result pages with complete-delivery bookkeeping, separate from acceptance."""
from contextlib import contextmanager
from typing import Any, Iterator
import hashlib
import json
import os
from pathlib import Path
import stat
import tempfile
import time

import storage as st
import attempts as at
import runtime_image
from lifecycle import ACTIVE
import hosts

DEFAULT_LIMIT = 24000
MAX_LIMIT = 32000
WIRE_LIMIT = 32000  # UTF-8 JSON bytes, including metadata/escaping rather than only text characters.


def serialize(value: Any) -> str:
  """Require strict JSON before any result is recorded as deliverable."""
  return json.dumps(value, ensure_ascii=False, allow_nan=False)


def fingerprint(text: str) -> str:
  """Identify the exact text version, including Unicode, across result pages."""
  return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate(offset: int, limit: int, expected: str) -> None:
  """Reject invalid paging arguments before a result call can wait or mark collection."""
  if type(offset) is not int or offset < 0:
    raise ValueError("result_offset must be a non-negative character offset")
  if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
    raise ValueError(f"result_limit must be 1..{MAX_LIMIT} characters (default {DEFAULT_LIMIT})")
  if not isinstance(expected, str) or (expected and (len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected))):
    raise ValueError("result_sha256 must be the fingerprint returned by a previous result page")
  if offset and not expected:
    raise ValueError("Pass result_sha256 from the previous page when result_offset is nonzero")


@contextmanager
def capture_messages(job_id: str) -> Iterator[dict[str, tuple[str | None, str]]]:
  """Retain already received text when the app-server fails before returning a terminal event."""
  messages: dict[str, tuple[str | None, str]] = {}
  try:
    yield messages
  except Exception:
    if messages:
      st.update_job(job_id, **codex_report(job_id, messages, "failed"))
    raise


def add_agent_message(messages: dict[str, tuple[str | None, str]], item: dict[str, Any]) -> None:
  """Retain observable assistant messages by item ID, including the provider's phase when known."""
  if item.get("type") != "agentMessage" or not isinstance(item.get("text"), str):
    return
  key = item.get("id") or str(len(messages))
  old_phase = messages[key][0] if key in messages else None
  phase = item.get("phase") or old_phase
  text = item["text"] or messages.get(key, (None, ""))[1]
  messages[key] = (phase, text)


def merge_turn_messages(messages: dict[str, tuple[str | None, str]],
                        items: list[dict[str, Any]]) -> dict[str, tuple[str | None, str]]:
  """Use terminal item order, keeping stream-only messages next to their preceding shared item."""
  snapshot = {}
  for item in items:
    if not isinstance(item, dict) or item.get("type") != "agentMessage" or not isinstance(item.get("id"), str):
      continue
    key = item["id"]
    if key in messages and key not in snapshot:
      snapshot[key] = messages[key]
    add_agent_message(snapshot, item)
  if not snapshot:
    return messages
  extras: dict[str | None, dict[str, tuple[str | None, str]]] = {}
  previous = None
  for key, value in messages.items():
    if key in snapshot:
      previous = key
    else:
      extras.setdefault(previous, {})[key] = value
  ordered = dict(extras.get(None, {}))
  for key, value in snapshot.items():
    ordered[key] = value
    ordered.update(extras.get(key, {}))
  return ordered


def codex_report(job_id: str, messages: dict[str, tuple[str | None, str]], status: str) -> dict[str, Any]:
  """Use explicit terminal answers on success and preserve ambiguous or interrupted output in full."""
  full = "\n\n".join(text for _, text in messages.values())
  finals = [text for phase, text in messages.values() if phase == "final_answer" and text.strip()]
  if status != "completed" or not finals:
    return {"result": full, "report_source": "all_agent_messages"}
  result = {"result": "\n\n".join(finals), "report_source": "final_answer"}
  if len(messages) != len(finals):
    try:
      st.write("message-trace-" + st.key(job_id) + ".json", {"job_id": job_id, "messages": [
        {"id": key, "phase": phase, "text": text} for key, (phase, text) in messages.items()]})
    except OSError:
      return {"result": full, "report_source": "all_agent_messages", "trace_storage_failed": True}
    result["trace_message_count"] = len(messages)
  return result


def trace_receipt(job: dict[str, Any]) -> dict[str, Any]:
  """Point to the job's private assistant-message trace without acknowledging report delivery."""
  response = receipt(job)
  path = st.root() / ("message-trace-" + st.key(job["id"]) + ".json")
  available = bool(job.get("trace_message_count") and not path.is_symlink() and path.is_file())
  return {**response, "result_view": "trace", "trace_file": str(path) if available else None,
          "trace_message_count": job.get("trace_message_count", 0), "trace_available": available}


def job_head(value: dict[str, Any], since: str = "") -> dict[str, Any]:
  """Project a public status/admission to actionable fields. The cursor ignores heartbeat/timer noise."""
  keys = ("id", "job_id", "task_id", "logical_task_id", "attempt_id", "attempt_number", "wake_mode", "queue", "scheduler_phase", "retention_state", "session_id", "request_id", "dispatch_state", "work_item", "status", "agent",
          "provider_name", "account_alias", "model", "effort", "effort_observation", "workflow", "route_origin", "review", "subject_verdict",
          "background", "completion_mode", "next_call", "review_followup", "job_runtime_version", "server_runtime_version")
  head = {k: value[k] for k in keys if value.get(k) is not None}
  for field in ("error", "recovery_advice", "permission_denials", "parent_deadline_warning", "auto_extension", "runtime_stop_detail"):
    if value.get(field):
      head[field] = value[field]
  if head.get("error"):
    head["error"] = str(head["error"])[:1000]
  route = value.get("selection") or {}
  if route:
    head["selection"] = {k: route[k] for k in ("providers_compared", "funding", "pilot", "remaining_percent",
      "objective", "expected_parent_tokens", "expected_parent_calls", "parent_estimate_source",
      "reason", "alternative", "requested", "quota_preference") if k in route}
  runtime = value.get("runtime") or {}
  if runtime.get("phase"):
    head["phase"] = runtime["phase"]
  if runtime.get("warnings"):
    head["warnings"] = runtime["warnings"]
  progress = value.get("progress_checkpoint") or value.get("computation_progress") or {}
  if progress:
    head["progress"] = {k: progress[k] for k in ("completed", "total", "status", "progress_file") if k in progress}
  if artifact := value.get("last_wait_artifact"):
    head["checkpoint"] = {k: artifact[k] for k in ("saved_path", "bytes", "sha256") if k in artifact}
  if observation := value.get("shutdown_observation"):
    head["shutdown_observation"] = {k: observation[k] for k in ("live_child_count", "workload_or_unknown_count",
      "active_commands", "cleanup") if observation.get(k)}
  notice = value.get("completion") or {}
  if notice and value["status"] in ACTIVE - {"orphaned"}:
    head["completion"] = {k: notice[k] for k in ("mode", "watcher_active", "stop_may_defer") if k in notice}
    if notice.get("watcher_active"):
      head.update(next_action="await_notification" if notice.get("stop_may_defer") else "waiter_running", next_call=None)
    else:
      head["next_action"] = "arm_background_wait"
      if notice.get("mode") == "wait":
        head["next_call"] = None
        head["completion"]["instruction"] = "Run wait_command once in background with wait_stdin as JSON. Collect on notification."
      head["completion"].update({k: notice[k] for k in ("wait_command", "wait_stdin") if k in notice})
  elif value["status"] in ACTIVE - {"orphaned"}:
    head.update(next_action="notification_optional", completion={"mode": "manual", "watcher_active": False,
      "watch_call": {"name": "delegate_job", "arguments": {
        "action": "watch", "job_id": value["id"], "session_id": value["session_id"]}}})
  # A warning appears once; the seconds remaining subsequently change on every read.
  warning = head.get("parent_deadline_warning") or {}
  state = [head.get(k) for k in ("status", "phase", "review", "subject_verdict", "progress", "checkpoint",
                                 "next_action", "completion", "warnings", "error", "auto_extension")]
  cursor = fingerprint(serialize([value["session_id"], value["id"], (head.get("queue") or {}).get("sample_position"), (head.get("queue") or {}).get("reason"), *state, warning.get("deadline_at"), runtime.get("timeout_seconds")]))[:20]
  if since and cursor == since and value["status"] in ACTIVE - {"orphaned"}:
    head = {k: head[k] for k in ("id", "session_id", "status", "next_action", "completion") if k in head}
    head["unchanged"] = True
  head["status_cursor"] = cursor
  return head


def report_brief(text: str) -> str | None:
  """Recognize the worker's complete, bounded executive summary preceding a Markdown appendix."""
  lines = text.strip().splitlines()
  if not lines or lines[0].strip() != "## Delegate summary":
    return None
  brief = []
  for line in lines[1:]:
    if line.strip() == "## Details":
      break
    if line.lstrip().startswith(("```", "~~~")):
      return None  # Treat examples and ambiguous Markdown as a full report.
    brief.append(line)
  body = "\n".join(brief).strip()
  if not body or len(body) > 1800:
    return None
  return body


def report_preview(job: dict[str, Any]) -> dict[str, Any]:
  """Return the worker-written summary, with a labelled excerpt for historical/free-form reports."""
  text = job.get("result") or ""
  brief = report_brief(text)
  return {**receipt(job), "result_view": "summary", "summary_text": brief or text[:1200],
          "summary_source": "worker" if brief else "excerpt", "summary_truncated": not brief and len(text) > 1200}


def deliver_brief(job: dict[str, Any], brief: str) -> dict[str, Any]:
  """Deliver the exact full report via a private artifact and the worker's summary in-band."""
  caller_sid = job["session_id"]
  try:
    digest = fingerprint(job["result"])
    if len(job["result"]) <= 1850 and "## Details" not in job["result"]:
      value = {k: job[k] for k in ("id", "session_id", "status", "review", "result", "effort_observation") if k in job}
      return page(job, value, 0, digest, DEFAULT_LIMIT)
    artifact_receipt = artifact(caller_sid, job["id"], expected_sha=digest, managed=True)
  except (OSError, ValueError):
    # The caller can still retrieve every character through the ordinary paging protocol.
    import handoff
    return {**report_preview(handoff.job_view_for_caller(st.job(job["id"]), caller_sid)),
            "delivery_note": "Full artifact unavailable; use next_result_call for the report."}
  return {**artifact_receipt, "summary_text": brief, "summary_source": "worker", "result_view": "summary",
          "job_id": job["id"], "reread_result_call": next_call(job, expected=artifact_receipt["result_sha256"])}


def next_call(job: dict[str, Any], offset: int = 0, expected: str = "", limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
  """Return a ready-to-use tool request rather than requiring private-record reads."""
  arguments = {"session_id": job["session_id"], "action": "result", "job_id": job["id"],
               "result_offset": offset, "result_limit": limit, "result_view": "page"}
  if expected:
    arguments["result_sha256"] = expected
  return {"name": "delegate_job", "arguments": arguments}


def proof(job: dict[str, Any]) -> tuple[str, list[list[int]], bool]:
  """Use coverage only for the current text, never a stale legacy collection flag."""
  text = job.get("result") or ""
  digest = fingerprint(text)
  if job.get("_view"):
    delivery = (job.get("adopted_collections") or {}).get(job["session_id"]) or {}
  else:
    delivery = job.get("result_delivery") or {}
  ranges = delivery.get("ranges", []) if delivery.get("sha256") == digest else []
  complete = delivery.get("complete") is True and ranges == [[0, len(text)]]
  return digest, ranges, complete


def review_followup(job: dict[str, Any]) -> dict[str, Any] | None:
  """Offer review coordinates only; the parent supplies the revised brief and acceptance."""
  if job.get("status") != "completed" or job.get("error") or not job.get("collected_at") or not at.counts_gate_round(job):
    return None
  import advisory
  number = job.get("review_round_number")
  if number is not None and number >= advisory.MAX_REVIEW_ROUNDS:
    return {"action": "escalate_to_user", "work_item": job.get("work_item"), "review_round_number": number}
  if job.get("loop_id"):
    loop = st.read("loop-" + st.key(job["loop_id"]) + ".json") or {}
    if loop.get("current_job") != job["id"] or loop.get("session_id") != job["session_id"]:
      return None
    return {"name": "delegate_loop", "arguments": {"action": "retry", "session_id": job["session_id"],
            "loop_id": job["loop_id"], "job_id": job["id"]},
            "instruction": "Review the current loop step and supply its revised run_spec before retrying."}
  sid, tid = job["session_id"], job.get("task_id")
  state = st.session(sid)
  if not tid or state.get("active_task") != tid:
    return None
  if state["mode"] != "auto":
    return {"action": "manual_review", "review_of": job["id"], "work_item": job.get("work_item", "main"),
            "instruction": "A new review requires an explicitly authorized role in this session."}
  return {"name": "delegate_run", "arguments": {"session_id": sid, "review_of": job["id"],
          "work_item": job.get("work_item", "main"), "agent": "auto", "model": "auto", "effort": "auto",
          "operation": "read", "permissions": "read-only", "workflow": "gate-review",
          "cwd": job.get("source_cwd") or job.get("cwd")},
          "required_from_parent": ["task", "acceptance", "rationale"],
          "instruction": "After revising the subject, supply its revision, checks and current input files. Keep the same work item."}


def receipt(job: dict[str, Any], unchanged: bool = False) -> dict[str, Any]:
  """Return a small acknowledgement or continuation handle, never repeat the report body."""
  text = job.get("result") or ""
  digest, ranges, complete = proof(job)
  offset = 0
  for lo, hi in sorted(ranges):
    if lo > offset:
      break
    offset = max(offset, hi)
  result = {k: job[k] for k in ("id", "session_id", "status", "agent", "provider_name", "model", "effort", "effort_observation", "review",
    "work_item", "task_id", "review_of", "review_round_number", "subject_verdict", "route_origin", "report_source", "trace_message_count", "codex_session", "cli_session", "agy_session") if k in job}
  result.update(result_view="receipt", result_text_included=False, result_unchanged=unchanged,
    result_total_chars=len(text), result_sha256=digest, result_delivery_complete=complete,
    next_result_call=next_call(job, offset if offset < len(text) else 0, digest) if not complete else None,
    full_result_call={"name": "delegate_job", "arguments": {"session_id": job["session_id"], "job_id": job["id"], "action": "result", "result_view": "file"}},
    reread_result_call=next_call(job, 0, digest), job_runtime_version=runtime_image.job_version(job),
    server_runtime_version=runtime_image.VERSION, record_path=str(st.root() / ("job-" + job["id"] + ".json")))
  if job.get("subject_evidence"):
    result["subject_evidence"] = str(job["subject_evidence"])[:1024]
    result["subject_evidence_truncated"] = len(str(job["subject_evidence"])) > 1024
  if job.get("review_evidence"):
    evidence = str(job["review_evidence"])
    result.update(review_evidence=evidence[:1024], review_evidence_truncated=len(evidence) > 1024)
  if job.get("error"):
    result["error"] = str(job["error"])[:2000]
  advice = at.recovery_advice(job)
  if advice is not None:
    result["recovery_advice"] = advice
  host = st.session(job["session_id"]).get("host_kind", "claude")
  result["export_command"] = (
    "delegate-agent result " + job["id"] + " --session-id " + job["session_id"]
    + (" --host " + host if host in hosts.NATIVE_HOSTS else "")
    + " --output /tmp/delegate-" + job["id"] + "-" + digest[:12] + ".md"
  )
  if len(serialize(result).encode("utf-8")) > 12000:
    result = {**compact(result), "result_view": "receipt", "result_text_included": False,
      "result_sha256": digest, "result_total_chars": len(text), "result_delivery_complete": complete,
      "next_result_call": result["next_result_call"], "reread_result_call": result["reread_result_call"],
      "full_result_call": result["full_result_call"],
      "export_command": result["export_command"]}
  followup = review_followup(job)
  if followup:
    result["review_followup"] = followup
  return result


def compact(value: dict[str, Any]) -> dict[str, Any]:
  """Keep identity/recovery metadata when a detailed record leaves no room for text."""
  fields = {"id", "job_id", "request_id", "dispatch_state", "action", "route_origin", "work_item", "review_round_number", "review_of", "session_id", "status", "agent", "provider_name", "model", "effort", "review", "subject_verdict",
            "record_path", "background", "await_completion", "completion_mode", "job_runtime_version", "server_runtime_version"}
  result = {}
  shortened = []
  for key in fields:
    item = value.get(key)
    if key not in value:
      continue
    if isinstance(item, str):
      encoded = item.encode("utf-8")
      result[key] = encoded[:512].decode("utf-8", errors="ignore")
      if len(encoded) > 512:
        shortened.append(key)
    elif item is None or type(item) in {bool, int, float}:
      result[key] = item
    else:
      shortened.append(key)
  if isinstance(value.get("effort_observation"), dict) and len(serialize(value["effort_observation"])) <= 256:
    result["effort_observation"] = value["effort_observation"]
  followup = value.get("next_call")
  if isinstance(followup, dict) and followup.get("name") == "delegate_job" and len(serialize(followup).encode()) <= 1024:
    result["next_call"] = followup
  omitted = sorted(set(value) - fields - set(result) - {"result"})
  result["metadata_omitted"] = [k[:64] for k in omitted[:64]]
  result["metadata_omitted_count"] = len(omitted)
  if shortened:
    result["metadata_shortened"] = shortened
  result["metadata_note"] = "Large metadata omitted to keep result text pageable; inspect the job for diagnostics"
  if value.get("error"):
    result["error"] = str(value["error"]).encode("utf-8")[:2000].decode("utf-8", errors="ignore")
  return result


def acknowledge(job: dict[str, Any], digest: str, start: int, end: int, total: int,
                source: str = "complete result tool delivery", caller_session_id: str = "") -> bool:
  """Collect only a terminal result whose entire current text has been returned by tool calls."""
  if job["status"] in ACTIVE - {"orphaned"}:
    return False
  with st.locked():
    current = st.job(job["id"])
    if current["status"] in ACTIVE - {"orphaned"} or fingerprint(current.get("result") or "") != digest:
      return False
    effective_sid = caller_session_id or job["session_id"]
    is_adopter = effective_sid != current["session_id"]
    if is_adopter:
      previous = (current.get("adopted_collections") or {}).get(effective_sid) or {}
    else:
      previous = current.get("result_delivery") or {}
    ranges = previous.get("ranges", []) if previous.get("sha256") == digest else []
    ranges = sorted([*ranges, [start, end]])
    merged = []
    for lo, hi in ranges:
      if merged and lo <= merged[-1][1]:
        merged[-1][1] = max(merged[-1][1], hi)
      else:
        merged.append([lo, hi])
    if len(merged) > 256:
      raise ValueError("Too many disjoint result pages; collect sequentially from result_offset=0")
    complete = bool(merged and merged[0] == [0, total])
    entry = {"sha256": digest, "total_chars": total, "ranges": merged,
             "complete": complete, "last_page_at": time.time()}
    if is_adopter:
      if complete:
        entry["collected_at"] = time.time()
        entry["collection_source"] = source
      current.setdefault("adopted_collections", {})[effective_sid] = entry
    else:
      current["result_delivery"] = entry
      if complete:
        current.update(collected_at=time.time(), collection_source=source)
      elif previous.get("sha256") != digest:
        current.pop("collected_at", None)
    st.write("job-" + current["id"] + ".json", current)
  return complete


def page(job: dict[str, Any], value: dict[str, Any], offset: int, limit: int, expected: str) -> dict[str, Any]:
  """Fit valid JSON on the wire, preserving every remaining character through explicit continuation."""
  validate(offset, limit, expected)
  text = job.get("result") or ""
  digest = fingerprint(text)
  if expected and expected != digest:
    raise ValueError("Result text changed; restart at result_offset=0 and use its new result_sha256")
  if offset > len(text):
    raise ValueError(f"result_offset exceeds this result's length ({len(text)} characters)")
  metadata = {k: v for k, v in value.items() if k != "result"}
  if len(serialize(metadata).encode("utf-8")) > 12000:
    metadata = compact(metadata)
  full_call = {"name": "delegate_job", "arguments": {"session_id": job["session_id"], "job_id": job["id"],
    "action": "result", "result_view": "file"}}
  def render(end: int) -> dict[str, Any]:
    more = end < len(text)
    return {**metadata, "result": text[offset:end], "result_offset": offset, "result_chars": end - offset,
      "result_view": "page", "result_text_included": True,
      "result_total_chars": len(text), "result_sha256": digest, "result_truncated": more,
      "next_result_offset": end if more else None, "result_delivery_complete": False,
      "next_result_call": next_call(job, end, digest, limit) if more else None, "full_result_call": full_call}
  # JSON escaping can expand quotes/control characters; budget the serialized page.
  low, high = offset, min(len(text), offset + limit)
  while low < high:
    middle = (low + high + 1) // 2
    if len(serialize(render(middle)).encode("utf-8")) <= WIRE_LIMIT - 1024:
      low = middle
    else:
      high = middle - 1
  if low == offset and offset < len(text):
    raise ValueError("Result metadata exceeds the transport budget; use compact result delivery")
  result = render(low)
  if len(serialize(result).encode("utf-8")) > WIRE_LIMIT - 1024:
    raise ValueError("Result metadata exceeds the transport budget; no collection was recorded")
  result["result_delivery_complete"] = acknowledge(job, digest, offset, low, len(text))
  if not result["result_delivery_complete"] and low == len(text) and job["status"] not in ACTIVE - {"orphaned"}:
    result["next_result_call"] = next_call(job, 0, digest, limit)
    result["collection_note"] = "Earlier text has not been fully delivered; collect missing pages before acceptance"
  return result


def export(session_id: str, job_id: str, destination: str, force: bool = False, *, expected_sha: str = "") -> dict[str, Any]:
  """Publish the exact full report as a parent-requested artifact before marking delivery."""
  import handoff
  from lifecycle import reconcile
  raw = st.job(job_id)
  if raw["session_id"] != session_id and not handoff.is_adopted(session_id, raw):
    raise ValueError("Job belongs to another session")
  job = reconcile(job_id)
  if job["session_id"] != session_id and not handoff.is_adopted(session_id, job):
    raise ValueError("Job belongs to another session")
  if job["status"] in ACTIVE - {"orphaned"}:
    raise ValueError("Job is still active; use the managed waiter before exporting its terminal report")
  if job.get("retention_state")=="tombstone":raise ValueError("Full report expired")
  text = job.get("result") or ""
  digest = fingerprint(text)
  if expected_sha and digest != expected_sha:
    raise ValueError("Report changed before export; retrieve the current result")
  target = Path(destination).expanduser().absolute()
  if target.is_symlink():
    raise ValueError("Refusing to overwrite a symlink report destination")
  reused = False
  if target.exists():
    fd = os.open(target, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as existing:
      info = os.fstat(existing.fileno())
      if not stat.S_ISREG(info.st_mode):
        raise ValueError("Report destination must be a regular file")
      if info.st_uid == os.getuid() and info.st_size == len(text.encode("utf-8")):
        value = hashlib.sha256()
        while chunk := existing.read(65536):
          value.update(chunk)
        reused = value.hexdigest() == digest
    if not reused and not force:
      raise FileExistsError("Report destination exists; choose another path or explicitly pass --force")
  target.parent.mkdir(parents=True, exist_ok=True)
  temp = None
  try:
    if not reused:
      fd, temp = tempfile.mkstemp(prefix=".delegate-report-", dir=target.parent)
      with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())
      # No completion is recorded if publication fails (including an existing target).
      if force:
        os.replace(temp, target)
      else:
        os.link(temp, target)
    complete = acknowledge(job, digest, 0, len(text), len(text),
                           source="full report artifact export", caller_session_id=session_id)
  finally:
    if temp and os.path.exists(temp):
      os.unlink(temp)
  view = handoff.job_view_for_caller(st.job(job_id), session_id)
  return {"id": job_id, "session_id": session_id, "status": job["status"], "review": job.get("review"),
    **({"effort_observation": job["effort_observation"]} if job.get("effort_observation") else {}),
    "result_file": str(target), "result_chars": len(text), "result_sha256": digest,
    "result_delivery_complete": complete, "result_text_included": False, "result_file_reused": reused,
    "next_result_call": None if complete else next_call(view),
    "note": "Full report exported, not accepted; read the artifact and verify evidence before acceptance"}


def artifact(session_id: str, job_id: str, *, expected_sha: str = "", managed: bool = False) -> dict[str, Any]:
  """Export to a private immutable report artifact without granting arbitrary MCP writes."""
  import handoff
  job = st.job(job_id)
  if job["session_id"] != session_id and not handoff.is_adopted(session_id, job):
    raise ValueError("Job belongs to another session")
  directory = st.root() / "reports"
  if directory.is_symlink():
    raise ValueError("Report artifact directory must not be a symlink")
  digest = expected_sha or fingerprint(job.get("result") or "")
  prefix = "auto-" if managed else ""
  path = directory / (prefix + st.key(job_id) + "-" + digest + ".md")
  if managed:
    # Record ownership before publication. GC only considers this reserved name and digest.
    with st.locked():
      current = st.job(job_id)
      if (current["session_id"] != session_id and not handoff.is_adopted(session_id, current)) or fingerprint(current.get("result") or "") != digest:
        raise ValueError("Report changed before export; retrieve the current result")
      owned = current.setdefault("managed_report_digests", [])
      if digest not in owned and not path.exists():
        owned.append(digest)
        st.write("job-" + st.key(job_id) + ".json", current)
  return export(session_id, job_id, str(path), expected_sha=digest)


def wire(value: Any) -> str:
  """Never emit sliced, invalid JSON when another tool returns oversized diagnostic metadata."""
  rendered = serialize(value)
  if len(rendered.encode("utf-8")) <= WIRE_LIMIT:
    return rendered
  fallback = compact(value) if isinstance(value, dict) else {"items": len(value) if isinstance(value, list) else None}
  fallback.update(response_truncated=True,
    message="Diagnostic response exceeds transport budget; request a narrower scope. Job result text uses paginated action=result.")
  rendered = serialize(fallback)
  if len(rendered.encode("utf-8")) > WIRE_LIMIT:
    return serialize({"response_truncated": True, "message": "Response metadata exceeds transport budget; request a specific job result page"})
  return rendered
