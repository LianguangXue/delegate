"""Distinguish proven pre-inference failures from model attempts and unknown usage."""
from typing import Any
import ast
import re


REPORT_VERDICTS = ("accepted", "needs-work", "blocked")
SUBJECT_VERDICTS = ("passed", "needs-work", "blocked")


class JobActionError(ValueError):
  """A recoverable tool error tied to a known job and the field that needs correction."""

  def __init__(self, message: str, field: str, session_id: str, job_id: str, **guidance: Any) -> None:
    super().__init__(message)
    self.details = {"error": message, "field": field, "session_id": session_id, "job_id": job_id, **guidance}


class VerificationError(JobActionError):
  """Explain a rejected verification on the existing job across CLI and MCP transports."""

  def __init__(self, job: dict[str, Any], field: str, reason: str, *, action: str = "verify") -> None:
    super().__init__(f"Cannot verify job {job['id']}: {reason}", field, job["session_id"], job["id"])
    args = {"session_id": job["session_id"], "job_id": job["id"], "action": action}
    if action == "verify":
      args.update(verdict="needs-work" if job["status"] == "completed" else "blocked",
                  evidence="<observed evidence for your verdict>")
      if field.startswith("subject_"):
        self.details["allowed_subject_verdicts"] = list(SUBJECT_VERDICTS)
      self.details.update(allowed_verdicts=list(REPORT_VERDICTS),
                          example_call={"name": "delegate_job", "arguments": args})
    else:
      self.details["next_call"] = {"name": "delegate_job", "arguments": args}


def reviewer_role(job: dict[str, Any]) -> bool:
  """Recognize recorded review roles, including old rows with only an agent name."""
  workspace = (job.get("role") or {}).get("workspace")
  agent = str(job.get("agent", ""))
  return bool(job.get("review_gate") or job.get("workflow") == "gate-review" or agent.endswith("-reviewer")
              or (workspace == "read-only" and not agent.endswith("-builder")))


def ambiguous_review(job: dict[str, Any]) -> bool:
  """Recognize old negative reviewer verdicts whose evidence could describe either outcome."""
  # A present null records a deliverable review with no subject judgment.
  return ("subject_verdict" not in job and job.get("review") in {"needs-work", "blocked"}
          and reviewer_role(job))


def report_needs_work(job: dict[str, Any]) -> bool:
  """Use a known deliverable rejection as a model retry signal."""
  return job.get("review") == "needs-work" and not ambiguous_review(job) and model_attempted(job)


def counts_gate_round(job: dict[str, Any]) -> bool:
  """Count subject revisions and preserve the legacy gate-role rule."""
  if job.get("subject_verdict") == "needs-work":
    return True
  if "subject_verdict" in job or job.get("review") != "needs-work" or job.get("status") != "completed":
    return False
  workspace = (job.get("role") or {}).get("workspace")
  return bool(job.get("review_gate") or job.get("workflow") == "gate-review"
              or (workspace != "worktree" and not str(job.get("agent", "")).endswith("-builder")))


def positive_usage(job: dict[str, Any]) -> bool:
  """Let observed usage override any stale not-started marker."""
  raw = job.get("usage_delta")
  if not isinstance(raw, dict) or not {"inputTokens", "outputTokens"} <= raw.keys():
    raw = job.get("usage") or {}
    raw = raw.get("total", raw) if isinstance(raw, dict) else {}
  keys = {"inputTokens", "outputTokens", "totalTokens", "cachedInputTokens", "cacheWriteInputTokens",
          "input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"}
  return any(type(value) in {int, float} and value > 0 for key, value in raw.items() if key in keys)


def legacy_preflight(job: dict[str, Any]) -> bool:
  """Recognize narrowly evidenced old startup errors, never absence of usage alone."""
  if job.get("status") != "failed" or job.get("turn_id") or job.get("execution_started_at") or positive_usage(job):
    return False
  error = job.get("error")
  if not isinstance(error, str):
    return False
  if error.startswith(("Legacy parent has no frozen runtime identity;", "Server/worker runtime mismatch;")):
    return True
  match = re.fullmatch(r"Command '(.+)' timed out after [0-9.]+ seconds", error)
  if match:
    try:
      command = ast.literal_eval(match[1])
      return (isinstance(command, list) and len(command) >= 8 and command[:1] == ["git"]
              and command[1] == "-C" and command[3:5] == ["worktree", "add"])
    except (ValueError, SyntaxError):
      pass
  return False


def model_attempted(job: dict[str, Any]) -> bool:
  """Count uncertain requests conservatively; exempt only proven not-started work."""
  if positive_usage(job):
    return True
  state = job.get("inference_state")
  if state == "not_started" and job.get("failure_kind") in {"capacity", "infrastructure"}:
    return False
  if job.get("turn_id"):
    return True
  if state in {"attempted", "running"}:
    return True
  if state == "not_started":
    return False
  if legacy_preflight(job):
    return False
  return True


def describe(job: dict[str, Any]) -> dict[str, Any]:
  """Expose the counting decision without silently treating unknown usage as zero."""
  counted = model_attempted(job)
  return {"counts_toward_model_attempt_limit": counted,
          "inference_state": job.get("inference_state", "unknown" if counted else "not_started"),
          "failure_kind": job.get("failure_kind") or ("infrastructure" if not counted and job.get("status") == "failed" else None)}


def recovery_advice(job: dict[str, Any]) -> dict[str, Any] | None:
  """Suggest the lowest-cost recovery action for terminal failures or needs-work reviews.

  Args:
    job: Job record dictionary.

  Returns:
    Compact recovery guidance dictionary, or None when no follow-up is indicated.
  """
  status = job.get("status")
  review = job.get("review")
  if status == "timed_out" and job.get("thread_id"):
    return {
      "action": "resume_or_split",
      "resume_job": job.get("id"),
      "note": "Resume with higher timeout_seconds to reuse thread/worktree progress, or split the task",
    }
  if status == "completed" and review == "needs-work" and job.get("thread_id"):
    return {
      "action": "resume",
      "resume_job": job.get("id"),
      "note": "Use resume_job with targeted feedback instead of restarting from scratch",
    }
  if status == "failed" and not model_attempted(job):
    if job.get("failure_kind") == "capacity":
      return {
        "action": "switch_or_wait",
        "note": (
          "Provider reported capacity/quota limit before inference (0 tokens); "
          "wait for cooldown or choose another allowed provider"
        ),
      }
    return {
      "action": "fix_contract",
      "note": "Pre-inference failure (0 model tokens); fix workspace, inputs, or permissions before retrying",
    }
  if status == "failed" and job.get("thread_id") and model_attempted(job):
    return {
      "action": "resume",
      "resume_job": job.get("id"),
      "note": "Inspect error/logs and resume_job if recoverable without repeating full setup",
    }
  return None
