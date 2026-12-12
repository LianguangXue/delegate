"""Bounded completion notices and stable routing advice: no provider calls, disposable state."""
from pathlib import Path
from typing import Any
from unittest.mock import patch
import json
import os
import sys
import tempfile
import time
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "plugins/delegate/scripts"
sys.path.insert(0, str(SCRIPTS))
import accounting as ac
import budget
import delegate
import delivery
import lifecycle
import storage as st

DAY = 86400.0


class NoticeFixture(unittest.TestCase):
  def setUp(self) -> None:
    self.tmp = tempfile.TemporaryDirectory(prefix="delegate-notice-")
    self.env = patch.dict(os.environ, {"DELEGATE_STATE_DIR": self.tmp.name, "DELEGATE_CALLER_HOST": "claude"})
    self.env.start()
    self.task = ac.begin("s")
    self.now = 1_800_000_000.0

  def tearDown(self) -> None:
    self.env.stop()
    self.tmp.cleanup()

  def add_job(self, job_id: str, *, task_id: str | None = None, await_completion: bool = True,
              status: str = "completed", age: float = 60.0) -> dict[str, Any]:
    job = {"id": job_id, "session_id": "s", "task_id": task_id if task_id is not None else self.task["id"],
           "status": status, "created_at": self.now - age - 10, "finished_at": self.now - age, "timeout_seconds": 0,
           "agent": "codex-reviewer", "provider": {"kind": "codex"}, "provider_name": "codex", "model": "fixture",
           "effort": "medium", "review": "pending", "await_completion": await_completion, "result": "report",
           "worker_identity": lifecycle.identity(os.getpid())}
    st.write("job-" + job_id + ".json", job)
    if job["task_id"] == self.task["id"]:
      task = ac.load(self.task["id"])
      task["jobs"].append(job_id)
      ac.save(task)
    state = st.session("s")
    state["jobs"] = [*state["jobs"], job_id]
    st.save_session("s", state)
    return job

  def hook(self, event: str, at: float) -> str:
    with patch("delivery.time.time", return_value=at), patch("delegate.handoff.sync"), \
         patch("budget.schedule_refresh"):
      result = delegate.hook({"session_id": "s", "hook_event_name": event})
    return result.get("hookSpecificOutput", {}).get("additionalContext", "")

  def emit(self, job_id: str, at: float, **kwargs: Any) -> str:
    with patch("delivery.time.time", return_value=at):
      return delivery.notice(job_id, **kwargs)


class CompletionNoticeTests(NoticeFixture):
  def test_required_result_retries_with_backoff_then_only_session_replay(self) -> None:
    self.add_job("jreq")
    self.assertEqual(st.session("s")["active_task"], self.task["id"])
    t = self.now
    self.assertIn("completion-jreq", self.emit("jreq", t))
    for delay in delivery.RETRY_DELAYS:
      self.assertEqual(self.emit("jreq", t + delay - 1), "")
      t += delay
      self.assertIn("completion-jreq", self.emit("jreq", t))
    self.assertEqual(st.read("delivery-jreq.json")["attempts"], 1 + len(delivery.RETRY_DELAYS))
    self.assertEqual(self.emit("jreq", t + 30 * DAY), "")
    self.assertIn("completion-jreq", self.emit("jreq", t + 30 * DAY, force=True))
    st.update_job("jreq", collected_at=t)
    self.assertEqual(self.emit("jreq", t + 31 * DAY, force=True), "")
    self.assertEqual(st.read("delivery-jreq.json")["status"], "acknowledged")

  def test_required_result_still_retries_through_post_tool_hooks(self) -> None:
    self.add_job("jreq")
    self.assertIn("completion-jreq", self.hook("PostToolUse", self.now))
    self.assertNotIn("completion-jreq", self.hook("PostToolUse", self.now + 30))
    self.assertIn("completion-jreq", self.hook("PostToolUse", self.now + 61))

  def test_detached_result_is_announced_once(self) -> None:
    self.add_job("jdet", await_completion=False)
    self.assertIn("completion-jdet", self.hook("PostToolUse", self.now))
    for later in (61, 3600, 2 * DAY):
      self.assertNotIn("completion-jdet", self.hook("PostToolUse", self.now + later))
    self.assertEqual(st.read("delivery-jdet.json")["attempts"], 1)
    self.assertIsNone(st.job("jdet").get("collected_at"))

  def test_background_result_is_summarized_on_session_start_not_repeated(self) -> None:
    self.add_job("jold", task_id="tclosed")
    self.assertIn("completion-jold", self.hook("PostToolUse", self.now))
    self.assertNotIn("jold", self.hook("PostToolUse", self.now + 3600))
    context = self.hook("SessionStart", self.now + 7200)
    self.assertIn("Uncollected delegate results: 1 finished job(s)", context)
    self.assertIn("jold (completed)", context)
    self.assertNotIn("completion-jold", context)
    self.assertIn("jold", st.session("s")["pending_jobs"])

  def test_detached_and_background_share_one_bounded_summary_line(self) -> None:
    for i in range(12):
      self.add_job(f"jbg{i:02d}", task_id="tclosed", await_completion=bool(i % 2))
    context = self.hook("SessionStart", self.now + 60)
    lines = [line for line in context.split("\n") if "Uncollected delegate results" in line]
    self.assertEqual(len(lines), 1)
    self.assertIn("12 finished job(s)", lines[0])
    self.assertIn("and 7 more", lines[0])
    self.assertNotIn("completion-", context)
    self.assertNotIn("completion-", self.hook("PostToolUse", self.now + 120))  # Summary was the announcement.

  def test_results_older_than_window_leave_summary_and_pending_scan(self) -> None:
    self.add_job("jstale", task_id="tclosed", age=8 * DAY)
    self.add_job("jfresh", task_id="tclosed", age=DAY)
    context = self.hook("SessionStart", self.now)
    self.assertIn("jfresh", context)
    self.assertNotIn("jstale", context)
    self.assertNotIn("jstale", st.session("s")["pending_jobs"])
    self.assertEqual(st.job("jstale")["status"], "completed")  # Still listed and collectable.
    self.assertNotIn("jstale", self.hook("SessionStart", self.now + 60))

  def test_old_required_result_leaves_hook_replay_but_stop_guard_still_reports_it(self) -> None:
    self.add_job("jreq", age=8 * DAY)
    self.assertNotIn("jreq", self.hook("SessionStart", self.now))
    self.assertNotIn("jreq", st.session("s")["pending_jobs"])
    with patch("delivery.time.time", return_value=self.now):
      self.assertIn("jreq", delegate.stop_feedback("s", False))
    self.assertIsNone(st.job("jreq").get("collected_at"))

  def test_session_start_overflow_of_required_results_joins_summary_not_queue(self) -> None:
    ids = [f"jreq{i:02d}" for i in range(15)]
    for job_id in ids:
      self.add_job(job_id)
    context = self.hook("SessionStart", self.now)
    shown = {line.split(":")[0].removeprefix("completion-") for line in context.split("\n")
             if line.startswith("completion-")}
    self.assertTrue(0 < len(shown) < len(ids))
    self.assertIn(f"Uncollected delegate results: {len(ids) - len(shown)} more finished job(s)", context)
    self.assertNotIn("queued for later hooks", context)

  def test_hook_output_is_capped_and_deferred_notices_are_not_lost(self) -> None:
    ids = [f"jmany{i:02d}" for i in range(30)]
    for job_id in ids:
      self.add_job(job_id, task_id="tclosed")
    seen: set[str] = set()
    for step in range(20):
      context = self.hook("PostToolUse", self.now + step)
      notices = [line for line in context.split("\n") if line.startswith("completion-")]
      self.assertLessEqual(sum(len(line) for line in notices), delegate.NOTICE_CHAR_BUDGET + 400)
      if step == 0:
        self.assertIn("more delegate completion notice(s) are queued", context)
      seen.update(line.split(":")[0].removeprefix("completion-") for line in notices)
      if seen == set(ids):
        break
    self.assertEqual(seen, set(ids))
    self.assertTrue(all(st.read("delivery-" + j + ".json")["attempts"] == 1 for j in ids))

  def test_collected_result_is_settled_and_silent(self) -> None:
    self.add_job("jdone")
    st.update_job("jdone", collected_at=self.now)
    self.assertNotIn("jdone", self.hook("SessionStart", self.now + 1))
    self.assertNotIn("jdone", st.session("s")["pending_jobs"])
    self.assertEqual(st.read("delivery-jdone.json")["status"], "acknowledged")

  def test_new_terminal_status_is_announced_again(self) -> None:
    self.add_job("jdet", await_completion=False, status="orphaned")
    self.assertIn("has status orphaned", self.hook("PostToolUse", self.now))
    self.assertNotIn("jdet", self.hook("PostToolUse", self.now + 600))
    st.update_job("jdet", status="cancelled", finished_at=self.now + 700)
    self.assertIn("has status cancelled", self.hook("PostToolUse", self.now + 800))
    self.assertNotIn("jdet", self.hook("PostToolUse", self.now + 3600))

  def test_old_orphan_is_not_pruned_before_it_settles(self) -> None:
    self.add_job("jorph", task_id="tclosed", status="orphaned", age=9 * DAY)
    self.hook("SessionStart", self.now)
    self.assertIn("jorph", st.session("s")["pending_jobs"])
    st.update_job("jorph", status="cancelled", finished_at=self.now)
    self.assertIn("has status cancelled", self.hook("PostToolUse", self.now + 60))

  def test_legacy_delivery_record_without_status_is_not_reannounced(self) -> None:
    self.add_job("jlegacy", task_id="tclosed")
    st.write("delivery-jlegacy.json", {"event_id": "completion-jlegacy", "job_id": "jlegacy", "attempts": 3000,
                                       "status": "pending", "last_attempt_at": self.now - 600})
    self.assertNotIn("jlegacy", self.hook("PostToolUse", self.now))

  def test_tier_classification(self) -> None:
    self.assertEqual(delivery.tier({"await_completion": False, "task_id": "t1"}, "t1"), "detached")
    self.assertEqual(delivery.tier({"task_id": "t1"}, "t1"), "required")
    self.assertEqual(delivery.tier({"task_id": "t1"}, "t2"), "background")
    self.assertEqual(delivery.tier({"task_id": "t1"}, None), "background")


class RoutingSignatureTests(NoticeFixture):
  def recommendation(self, mode: str, claude: float | None, codex: float | None) -> dict[str, Any]:
    return {"mode": mode, "reason": "fixture", "claude_remaining_percent": claude, "codex_remaining_percent": codex,
            "external_agents": ["codex-builder", "agy-advisor"], "limits": dict(budget.DEFAULTS)}

  def signature(self, *args: Any) -> str:
    with patch("budget.recommendation", return_value=self.recommendation(*args)):
      return budget.notice("s")[0]

  def test_percentage_ticks_and_codex_gaps_do_not_change_signature(self) -> None:
    base = self.signature("balanced", 47.0, 15)
    self.assertEqual(base, self.signature("balanced", 46.0, 15))
    self.assertEqual(base, self.signature("balanced", 46.0, None))
    with patch("budget.recommendation", return_value=self.recommendation("balanced", 46.0, None)):
      self.assertIn('"claude_remaining_percent": 46.0', budget.notice("s")[1])

  def test_threshold_and_mode_changes_do_change_signature(self) -> None:
    base = self.signature("balanced", 47.0, 15)
    self.assertNotEqual(base, self.signature("external-preferred", 19.0, 15))
    self.assertNotEqual(self.signature("handoff", 6.0, 15), self.signature("handoff", 5.0, 15))
    self.assertNotEqual(base, self.signature("balanced", None, 15))

  def sample(self, age: float, ttl: int = 300) -> None:
    st.write("claude-quota-s.json", {"status": "known", "session_id": "s", "source": "Claude statusline",
      "observed_at": time.time() - age, "ttl_seconds": ttl, "data": {"five_hour": {"used_percentage": 40}}})

  def test_routing_holds_last_known_quota_within_hold_window(self) -> None:
    self.sample(age=budget.QUOTA_HOLD_SECONDS - 60)
    self.assertEqual(budget.recommendation("s")["claude_remaining_percent"], 60)
    self.assertEqual(budget.read_claude("s")["status"], "stale")  # Display/statusline semantics unchanged.
    self.assertTrue(budget.recommendation("s")["quota_held"]["claude"])
    self.sample(age=10)
    self.assertFalse(budget.recommendation("s")["quota_held"]["claude"])
    self.sample(age=budget.QUOTA_HOLD_SECONDS + 60)
    self.assertIsNone(budget.recommendation("s")["claude_remaining_percent"])

  def test_hook_announces_routing_once_per_advice_change(self) -> None:
    state = st.session("s")
    state["mode"] = "auto"
    st.save_session("s", state)
    contexts = []
    for claude in (47.0, 46.0, 45.0, 19.0):
      with patch("budget.recommendation", return_value=self.recommendation("balanced" if claude > 20 else
                 "external-preferred", claude, 15)):
        contexts.append(self.hook("PostToolUse", self.now))
    self.assertEqual([("Quota routing" in c) for c in contexts], [True, False, False, True])


if __name__ == "__main__":
  unittest.main()
