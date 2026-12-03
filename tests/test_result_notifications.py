"""Complete review delivery and model-free waiting must agree with Stop and collection."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from typing import Any
from unittest.mock import patch
import json
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "plugins/delegate/scripts"
sys.path.insert(0, str(SCRIPTS))
import accounting as ac
import completion
import delegate
import delivery
import lifecycle
import persistent_tasks
import result_delivery
import rewake
import service
import storage as st


class DeliveryFixture(unittest.TestCase):
  def setUp(self) -> None:
    self.tmp = tempfile.TemporaryDirectory(prefix="delegate-results-")
    self.env = patch.dict(os.environ, {"DELEGATE_STATE_DIR": self.tmp.name, "DELEGATE_CALLER_HOST": "claude"})
    self.env.start()
    self.task = ac.begin("s")
    self.job = {"id": "jfixture", "session_id": "s", "task_id": self.task["id"], "status": "completed",
      "created_at": time.time(), "finished_at": time.time(), "timeout_seconds": 0, "agent": "codex-reviewer",
      "provider": {"kind": "codex"}, "provider_name": "codex", "model": "fixture", "effort": "medium",
      "review": "pending", "await_completion": True, "result": "complete review",
      "worker_identity": lifecycle.identity(os.getpid())}
    st.write("job-jfixture.json", self.job)
    self.task["jobs"] = ["jfixture"]
    ac.save(self.task)
    state = st.session("s")
    state["jobs"] = ["jfixture"]
    st.save_session("s", state)

  def tearDown(self) -> None:
    self.env.stop()
    self.tmp.cleanup()

  def stop(self) -> str:
    return delegate.stop_feedback("s", False)


class ResultPageTests(DeliveryFixture):
  def test_final_report_preview_trace_and_delivery_have_distinct_proofs(self) -> None:
    messages = {}
    for key, phase, text in [("a","commentary","Working on the task"),("b","partial_answer","Interim hypothesis"),
                              ("c","final_answer","Final evidence " * 600)]:
      result_delivery.add_agent_message(messages, {"type":"agentMessage","id":key,"phase":phase,"text":text})
    result_delivery.add_agent_message(messages, {"type":"agentMessage","id":"c","text":"Final evidence " * 600})
    data = result_delivery.codex_report("jfixture",messages,"completed")
    st.update_job("jfixture",**data)
    for wrong in ("trace","summary"):
      with self.assertRaisesRegex(ValueError,"another session"):
        service.jobs("other","result","jfixture",result_view=wrong)
    trace = service.jobs("s","result","jfixture",result_view="trace")
    self.assertTrue(trace["trace_available"])
    self.assertEqual([m["phase"] for m in json.loads(Path(trace["trace_file"]).read_text())["messages"]],
                     ["commentary","partial_answer","final_answer"])
    preview = service.jobs("s","result","jfixture",result_view="summary")
    self.assertEqual(preview["summary_text"],("Final evidence " * 600)[:1200])
    self.assertTrue(preview["summary_truncated"])
    self.assertFalse(preview["result_delivery_complete"])
    self.assertIsNone(st.job("jfixture").get("collected_at"))
    canonical = service.jobs("s","result","jfixture")
    self.assertEqual(canonical["result"],"Final evidence " * 600)
    self.assertTrue(canonical["result_delivery_complete"])

  def test_terminal_snapshot_restores_order_after_a_missing_event(self) -> None:
    streamed = {"only-streamed": ("commentary", "inspect"), "second": ("final_answer", "Conclusion 2")}
    snapshot = [{"type":"agentMessage", "id":"first", "phase":"final_answer", "text":"Conclusion 1"},
                {"type":"agentMessage", "id":"second", "text":""}]
    messages = result_delivery.merge_turn_messages(streamed, snapshot)
    report = result_delivery.codex_report("jfixture", messages, "completed")
    self.assertEqual(report["result"], "Conclusion 1\n\nConclusion 2")
    self.assertEqual(list(messages), ["only-streamed", "first", "second"])

  def test_transport_failure_preserves_delivered_partial_messages(self) -> None:
    with self.assertRaisesRegex(TimeoutError, "turn/interrupt"):
      with result_delivery.capture_messages("jfixture") as messages:
        result_delivery.add_agent_message(messages, {"type":"agentMessage","id":"m","text":"Completed first stage"})
        raise TimeoutError("turn/interrupt timed out")
    job = st.job("jfixture")
    self.assertEqual(job["result"], "Completed first stage")
    self.assertNotIn("collected_at", job)
    self.assertEqual(job["report_source"], "all_agent_messages")

  def test_unphased_interrupted_and_failed_trace_writes_keep_every_message(self) -> None:
    for messages,status in [({"a":(None,"first"),"b":(None,"last")},"completed"),
                            ({"a":("commentary","first"),"b":("final_answer","last")},"timed_out"),
                            ({"a":("commentary","first"),"b":("final_answer","last")},"completed")]:
      with patch("storage.write",side_effect=OSError("fixture")):
        report=result_delivery.codex_report("jfixture",messages,status)
      self.assertEqual(report["result"],"first\n\nlast")
      self.assertEqual(report["report_source"],"all_agent_messages")
    self.assertFalse(service.jobs("s","result","jfixture",result_view="trace")["trace_available"])
    self.assertIsNone(st.job("jfixture").get("collected_at"))

  def test_agy_native_conversation_does_not_break_terminal_notice(self) -> None:
    st.update_job("jfixture", provider={"kind":"antigravity"}, cli_session="native-id")
    with patch("completion.parent_mode", return_value="interactive"), patch("handoff.sync"):
      self.assertTrue(rewake.watch({"session_id":"s","tool_name":"mcp__delegate__delegate_run",
                                  "tool_response":{"id":"jfixture","status":"completed"}}))

  def test_normal_twelve_finding_review_is_complete_without_old_eight_k_cut(self) -> None:
    text = "\n".join(f"Finding {i}: " + "evidence " * 100 for i in range(1, 13))
    st.update_job("jfixture", result=text)
    value = service.jobs("s", "result", "jfixture")
    self.assertEqual(value["result"], text)
    self.assertIn("Finding 12:", value["result"])
    self.assertFalse(value["result_truncated"])
    self.assertTrue(value["result_delivery_complete"])
    self.assertTrue(st.job("jfixture")["collected_at"])

  def test_all_long_pages_are_recoverable_and_partial_does_not_collect(self) -> None:
    text = "\n".join(f"Finding {i}: " + "证据和边界 " * 800 for i in range(1, 13))
    st.update_job("jfixture", result=text)
    args = dict(session_id="s", action="result", job_id="jfixture", result_limit=7000)
    pages = []
    while True:
      value = service.jobs(**args)
      pages.append(value["result"])
      if value["next_result_call"] is None:
        break
      self.assertFalse(value["result_delivery_complete"])
      self.assertIsNone(st.job("jfixture").get("collected_at"))
      if len(pages) == 1:
        self.assertIn("jfixture", self.stop())
      args = value["next_result_call"]["arguments"]
    self.assertEqual("".join(pages), text)
    self.assertGreater(len(pages), 3)
    self.assertTrue(value["result_delivery_complete"])
    self.assertEqual(self.stop(), "")
    self.assertEqual(st.job("jfixture")["review"], "pending")

  def test_detail_result_and_mcp_transport_remain_valid_for_escaped_text_and_huge_metadata(self) -> None:
    text = ('"\\\x00中文\n' * 12000)
    st.update_job("jfixture", result=text, rationale="x" * 70000, messages=[{"text": "y" * 70000}])
    request = {"id": 1, "method": "tools/call", "params": {"name": "delegate_job", "arguments": {
      "session_id": "s", "action": "result", "job_id": "jfixture", "detail": True}}}
    proc = subprocess.run([sys.executable, str(SCRIPTS / "delegate.py"), "mcp"],
      input=json.dumps(request) + "\n", capture_output=True, text=True, timeout=15, check=True)
    response = json.loads(proc.stdout)["result"]
    self.assertFalse(response.get("isError"))
    rendered = response["content"][0]["text"]
    self.assertLessEqual(len(rendered), result_delivery.WIRE_LIMIT)
    self.assertLessEqual(len(rendered.encode("utf-8")), result_delivery.WIRE_LIMIT)
    page = json.loads(rendered)
    self.assertTrue(page["result_truncated"])
    self.assertTrue(page["next_result_call"])
    self.assertIn("rationale", page["metadata_omitted"])
    self.assertIsNone(st.job("jfixture").get("collected_at"))

  def test_gap_and_stale_hash_cannot_be_mistaken_for_full_delivery(self) -> None:
    text = "abcdefghij" * 10
    st.update_job("jfixture", result=text)
    digest = result_delivery.fingerprint(text)
    value = service.jobs("s", "result", "jfixture", result_offset=50, result_sha256=digest)
    self.assertFalse(value["result_delivery_complete"])
    self.assertEqual(value["next_result_call"]["arguments"]["result_offset"], 0)
    value = service.jobs("s", "result", "jfixture", result_limit=50, result_view="page")
    self.assertTrue(value["result_delivery_complete"])
    st.update_job("jfixture", result=text + "new")
    with self.assertRaisesRegex(ValueError, "changed"):
      service.jobs("s", "result", "jfixture", result_offset=50, result_sha256=digest)
    value = service.jobs("s", "result", "jfixture", result_limit=10)
    self.assertFalse(value["result_delivery_complete"])
    self.assertIsNone(st.job("jfixture").get("collected_at"))

  def test_oversized_identity_metadata_cannot_break_wire_or_ack_an_oversized_page(self) -> None:
    rendered = result_delivery.wire({"id": "jfixture", "model": "中文" * 100000})
    self.assertLessEqual(len(rendered.encode("utf-8")), result_delivery.WIRE_LIMIT)
    self.assertIn("model", json.loads(rendered)["metadata_shortened"])
    st.update_job("jfixture", result="", model="中文" * 100000)
    value = service.jobs("s", "result", "jfixture", detail=True)
    self.assertLessEqual(len(json.dumps(value, ensure_ascii=False).encode("utf-8")), result_delivery.WIRE_LIMIT)
    self.assertTrue(value["result_delivery_complete"])

  def test_invalid_paging_does_not_wait_and_legacy_truncated_hook_does_not_ack(self) -> None:
    with patch("service.time.sleep") as sleep:
      with self.assertRaisesRegex(ValueError, "result_sha256"):
        service.jobs("s", "result", "jfixture", result_offset=1, wait_seconds=50)
      sleep.assert_not_called()
    response = {"id": "jfixture", "session_id": "s", "status": "completed", "result": "partial", "result_truncated": True}
    rewake.observe_collection({"session_id": "s", "hook_event_name": "PostToolUse",
      "tool_name": "mcp__x__delegate_job", "tool_input": {"session_id": "s", "action": "result", "job_id": "jfixture"},
      "tool_response": response})
    self.assertIsNone(st.job("jfixture").get("collected_at"))
    self.assertTrue(json.loads(result_delivery.wire({"diagnostics": "x" * 100000}))["response_truncated"])

  def test_nonfinite_metadata_never_records_an_undeliverable_empty_result_as_collected(self) -> None:
    st.update_job("jfixture", result="", usage={"untrusted": float("nan")})
    with self.assertRaises(ValueError):
      service.jobs("s", "result", "jfixture", detail=True)
    self.assertIsNone(st.job("jfixture").get("collected_at"))
    with self.assertRaises(ValueError):
      result_delivery.wire({"bad": float("inf")})

  def test_mixed_old_server_partial_marker_is_revoked_but_full_coverage_is_preserved(self) -> None:
    response = {"id": "jfixture", "session_id": "s", "status": "completed", "result": "partial", "result_truncated": True}
    payload = {"session_id": "s", "hook_event_name": "PostToolUse", "tool_name": "mcp__x__delegate_job",
      "tool_input": {"session_id": "s", "action": "result", "job_id": "jfixture"}, "tool_response": response}
    st.update_job("jfixture", collected_at=time.time())
    rewake.observe_collection(payload)
    self.assertIsNone(st.job("jfixture").get("collected_at"))
    service.jobs("s", "result", "jfixture")
    rewake.observe_collection(payload)
    self.assertTrue(st.job("jfixture").get("collected_at"))

  def test_legacy_full_delivery_upgrades_existing_marker_to_fingerprinted_coverage(self) -> None:
    st.update_job("jfixture", collected_at=time.time())
    rewake.observe_collection({"session_id": "s", "hook_event_name": "PostToolUse",
      "tool_name": "mcp__x__delegate_job", "tool_input": {"session_id": "s", "action": "result", "job_id": "jfixture"},
      "tool_response": {"id": "jfixture", "session_id": "s", "status": "completed", "result": self.job["result"]}})
    self.assertTrue(st.job("jfixture")["result_delivery"]["complete"])


class NotificationTests(DeliveryFixture):
  def setUp(self) -> None:
    super().setUp()
    st.update_job("jfixture", status="running", completion_mode="wait")

  def test_notify_run_returns_immediately_but_keeps_required_result(self) -> None:
    with patch("service._dispatch", return_value={"id": "jfixture"}) as dispatch, patch("service.jobs") as jobs:
      service.run("s", "codex-reviewer", "fixture", "medium", "task", "accept", "reason", self.tmp.name,
                  notify=True, wait_seconds=50)
    self.assertTrue(dispatch.call_args.kwargs["await_completion"])
    self.assertTrue(dispatch.call_args.kwargs["notify"])
    jobs.assert_not_called()

  def test_parent_mode_recognizes_one_shot_and_persistent_streaming_without_recording_argv(self) -> None:
    cases = [(["/bin/claude", "-p", "prompt"], "one-shot"),
      (["/bin/claude", "--print=true"], "one-shot"),
      (["node", "/pkg/@anthropic-ai/claude-code/cli.js", "-p", "--input-format", "stream-json"], "streaming"),
      (["/bin/claude"], "interactive"), (["/bin/python3", "script.py"], "unknown")]
    for argv, expected in cases:
      with patch("pathlib.Path.open", side_effect=lambda *a, **kw: io.BytesIO("\0".join(argv).encode())), \
          patch("pathlib.Path.read_text", return_value="123 (fixture) S 1"):
        self.assertEqual(completion.parent_mode(), expected)

  def test_stop_does_not_close_task_after_guard_cap_with_undelivered_terminal_result(self) -> None:
    st.update_job("jfixture", status="completed", result="x" * 50000)
    service.jobs("s", "result", "jfixture", result_limit=1000)
    for _ in range(5):
      delegate.hook({"session_id": "s", "hook_event_name": "Stop", "stop_hook_active": False})
    self.assertEqual(ac.load(self.task["id"])["status"], "open")
    self.assertEqual(st.session("s")["active_task"], self.task["id"])

  def test_only_explicit_notify_and_live_waiter_defer_stop_terminal_still_requires_collection(self) -> None:
    service.jobs("s", "watch", "jfixture")
    self.assertTrue(self.stop())
    with patch("completion.parent_mode", return_value="interactive"):
      token = completion.register("jfixture", "claude-asyncRewake")
    self.assertEqual(self.stop(), "")
    self.assertIsNone(st.job("jfixture").get("collected_at"))
    self.assertEqual(ac.load(self.task["id"])["status"], "open")
    st.update_job("jfixture", status="completed")
    self.assertTrue(self.stop())
    completion.close("jfixture", token)
    service.jobs("s", "result", "jfixture")
    self.assertEqual(self.stop(), "")

  def test_stale_dead_recycled_and_one_shot_waiters_do_not_bypass_stop(self) -> None:
    service.jobs("s", "watch", "jfixture")
    for mode, kind, mutation in (("interactive", "claude-asyncRewake", "stale"),
        ("interactive", "host-background", "recycled"), ("one-shot", "claude-asyncRewake", None),
        ("unknown", "claude-asyncRewake", None),
        ("interactive", "foreground", None)):
      with patch("completion.parent_mode", return_value=mode):
        token = completion.register("jfixture", kind)
      job = st.job("jfixture")
      row = job["completion_waiters"][token]
      if mutation == "stale":
        row["heartbeat_at"] -= completion.LEASE_SECONDS + 1
      if mutation == "recycled":
        row["identity"]["start"] = "wrong-start"
      st.write("job-jfixture.json", job)
      self.assertFalse(completion.defers_stop(st.job("jfixture")))
      completion.close("jfixture", token)

  def test_async_hook_registers_waiter_and_notifies_once_without_collecting(self) -> None:
    service.jobs("s", "watch", "jfixture")
    payload = {"session_id": "s", "tool_name": "mcp__x__delegate_job", "tool_input": {"action": "watch"},
      "tool_response": {"id": "jfixture", "status": "running"}}
    def finish(seconds: float) -> None:
      self.assertEqual(self.stop(), "")
      st.update_job("jfixture", status="completed")
    with patch("completion.parent_mode", return_value="interactive"), patch("rewake.time.sleep", side_effect=finish):
      self.assertTrue(rewake.watch(payload))
    self.assertFalse(rewake.watch(payload))
    self.assertFalse(completion.live(st.job("jfixture")))
    self.assertIsNone(st.job("jfixture").get("collected_at"))

  def test_managed_background_wait_is_not_a_result_collector(self) -> None:
    def finish(seconds: float) -> None:
      self.assertTrue(completion.defers_stop(st.job("jfixture")))
      self.assertEqual(self.stop(), "")
      st.update_job("jfixture", status="completed")
    with patch("completion.parent_mode", return_value="interactive"), patch("completion.time.sleep", side_effect=finish):
      notice = completion.wait({"session_id": "s", "job_id": "jfixture", "background": True})
    self.assertTrue(notice["needs_result"])
    self.assertNotIn("result", notice)
    self.assertIsNone(st.job("jfixture").get("collected_at"))
    self.assertTrue(self.stop())
    self.assertEqual(notice["next_result_call"]["arguments"]["job_id"], "jfixture")
    self.assertEqual(notice["next_result_call"]["arguments"]["result_view"], "auto")

  def deadline_fixture(self, **overrides: Any) -> dict[str, Any]:
    fields = {"status": "running", "phase": "executing", "timeout_seconds": 3600,
      "created_at": 990, "execution_started_at": 1000, "finished_at": None, "runtime_control_version": 1,
      "inference_identity": self.job["worker_identity"], "task": "private full task text",
      "computation_progress": {"status": "unreadable", "observed_at": 3650},
      "progress_checkpoint": {"completed": 4, "total": 12, "recorded_at": 3600},
      "wait_checkpoint": {"note": "private resume note with Bearer fixture-secret", "recorded_at": 3640,
        "artifact": {"file": "partial.json", "bytes": 123, "saved_at": 3640, "saved_path": "/private"}}}
    return st.update_job("jfixture", **(fields | overrides))

  def test_parent_deadline_boundary_and_public_snapshot_do_not_claim(self) -> None:
    job = self.deadline_fixture()
    with patch("delivery.time.time", return_value=3699.999):
      self.assertIsNone(delivery.claim_parent_deadline(job, "s", "claude"))
      self.assertNotIn("parent_deadline_warning", service.jobs("s", "status", "jfixture"))
    with patch("delivery.time.time", return_value=3700):
      preview = service.jobs("s", "status", "jfixture")["parent_deadline_warning"]
      self.assertEqual(preview["remaining_seconds"], 900)
      self.assertEqual(preview["deadline_at"], 4600)
      self.assertEqual(preview["last_progress"], {"completed": 4, "total": 12, "observed_at": 3600})
      self.assertEqual(preview["checkpoints"]["wait_checkpoint"], {"recorded_at": 3640, "note_available": True,
        "artifact": {"file": "partial.json", "bytes": 123, "saved_at": 3640}})
      self.assertNotIn("parent_deadline_warning", st.job("jfixture"))
      claimed = delivery.claim_parent_deadline(job, "s", "claude")
      self.assertEqual(claimed, preview | {"claimed_at": 3700})
      self.assertEqual(service.jobs("s", "status", "jfixture")["parent_deadline_warning"], claimed)
    with patch("delivery.time.time", return_value=3701):
      updated = delivery.parent_deadline_status(st.job("jfixture"))
      self.assertEqual((updated["claimed_at"], updated["remaining_seconds"]), (3700, 899))
      self.assertIsNone(delivery.parent_deadline_status({**st.job("jfixture"), "status":"completed"}))
    note = delivery.parent_deadline_notice("jfixture", "s", claimed)
    for part in ("1970-01-01T01:16:40+00:00", "delegate_job status", "extend_seconds", "delegate_job watch", "partial.json"):
      self.assertIn(part, note)
    for part in ("private full task text", "fixture-secret", "/private"):
      self.assertNotIn(part, note)

  def test_parent_deadline_silent_for_inactive_short_and_unbounded_jobs(self) -> None:
    cases = [{"status": status} for status in ("queued", "cancelling", "cancelled", "completed", "orphaned", "archiving")]
    cases += [{"execution_started_at": None}, {"phase": "turn/start"}, {"cancel_requested": True},
      {"execution_finished_at": 3750}, {"finished_at": 3750}, {"inference_identity": {**self.job["worker_identity"], "start": "recycled"}},
      {"timeout_seconds": 3599}, {"timeout_seconds": 0}]
    with patch("delivery.time.time", return_value=3800):
      for case in cases:
        with self.subTest(case=case):
          job = self.deadline_fixture(cancel_requested=False, execution_finished_at=None)
          job = st.update_job(job["id"], **case)
          self.assertIsNone(delivery.claim_parent_deadline(job, "s", "claude"))
          self.assertNotIn("parent_deadline_warning", st.job("jfixture"))
    job = self.deadline_fixture(cancel_requested=False, execution_finished_at=None)
    for now in (4600, 4601):
      with patch("delivery.time.time", return_value=now):
        self.assertIsNone(delivery.claim_parent_deadline(job, "s", "claude"))
    with patch("delivery.time.time", return_value=4599.999):
      self.assertIsNotNone(delivery.claim_parent_deadline(job, "s", "claude"))

  def test_pending_hook_warns_once_and_retains_terminal_notification(self) -> None:
    self.deadline_fixture()
    payload = {"session_id": "s", "hook_event_name": "PostToolUse"}
    with patch("delivery.time.time", return_value=3699.9):
      self.assertEqual(delegate.hook(payload), {})
    with patch("delivery.time.time", return_value=3700):
      context = delegate.hook(payload).get("hookSpecificOutput", {}).get("additionalContext", "")
      self.assertIn("is still running. Its deadline is", context)
      self.assertEqual(delegate.hook(payload), {})
      st.update_job("jfixture", status="completed")
      self.assertIn("completion-jfixture", delegate.hook(payload)["hookSpecificOutput"]["additionalContext"])
    self.assertIsNone(st.job("jfixture").get("collected_at"))

  def test_parent_deadline_rechecks_cancellation_under_lock(self) -> None:
    snapshot = self.deadline_fixture()
    st.update_job("jfixture", cancel_requested=True)
    with patch("delivery.time.time", return_value=3700):
      self.assertIsNone(delivery.claim_parent_deadline(snapshot, "s", "claude"))
    self.assertNotIn("parent_deadline_warning", st.job("jfixture"))

  def test_parent_deadline_deduplicates_hook_rewake_and_background_wait(self) -> None:
    self.deadline_fixture()
    hook = {"session_id": "s", "hook_event_name": "PostToolUse"}
    rewake_payload = {**hook, "tool_name": "mcp__x__delegate_job", "tool_input": {"action": "watch"},
      "tool_response": {"id": "jfixture", "status": "running"}}
    waiter = {"session_id": "s", "job_id": "jfixture", "background": True}
    claim = delivery.claim_parent_deadline
    ready, decided = Barrier(3, timeout=15), Barrier(3, timeout=15)
    stderr = io.StringIO()

    def overlap(job: dict[str, Any], sid: str, host: str) -> dict[str, Any] | None:
      ready.wait()
      result = claim(job, sid, host)
      decided.wait()
      return result

    def finish(_: float) -> None:
      st.update_job("jfixture", status="completed")

    with patch("delivery.time.time", return_value=3700), patch("delivery.claim_parent_deadline", side_effect=overlap), \
        patch("completion.time.sleep", side_effect=finish), patch("rewake.sys.stderr", stderr), ThreadPoolExecutor(3) as pool:
      sync, async_hook, background = (pool.submit(fn, args) for fn, args in
        ((delegate.hook, hook), (rewake.watch, rewake_payload), (completion.wait, waiter)))
      sync_result, background_result = sync.result(), background.result()
      async_hook.result()
      text = json.dumps(sync_result) + stderr.getvalue() + json.dumps(background_result)
    self.assertEqual(text.count("is still running. Its deadline is"), 1)
    self.assertEqual(st.job("jfixture")["parent_deadline_warned_deadlines"], [4600])
    self.assertIsNone(st.job("jfixture").get("collected_at"))

  def test_parent_deadline_rearms_on_extension_and_keeps_terminal_rewake(self) -> None:
    self.deadline_fixture()
    config = st.config()
    st.write("config.json", config | {"max_timeout_seconds": 7200})
    payload = {"session_id": "s", "tool_name": "mcp__x__delegate_job", "tool_input": {"action": "watch"},
      "tool_response": {"id": "jfixture", "status": "running"}}
    stderr = io.StringIO()
    with patch("delivery.time.time", return_value=3700), patch("rewake.sys.stderr", stderr):
      self.assertTrue(rewake.watch(payload))
      service.jobs("s", "runtime", "jfixture", timeout_seconds=3600)
      self.assertIsNone(delivery.claim_parent_deadline(st.job("jfixture"), "s", "claude"))
      result = service.jobs("s", "extend", "jfixture", extend_seconds=500)
      self.assertNotIn("parent_deadline_warning", result)
    extended = {**payload, "tool_input": {"action": "extend"}}
    with patch("delivery.time.time", return_value=4200), patch("rewake.sys.stderr", stderr):
      self.assertTrue(rewake.watch(extended))
      self.assertEqual(st.job("jfixture")["parent_deadline_warned_deadlines"], [4600, 5100])
      service.jobs("s", "runtime", "jfixture", timeout_seconds=3600)
      self.assertIsNone(delivery.claim_parent_deadline(st.job("jfixture"), "s", "claude"))
      self.assertIsNone(st.job("jfixture").get("collected_at"))
      st.update_job("jfixture", status="completed")
      self.assertTrue(rewake.watch(payload))
    self.assertEqual(stderr.getvalue().count("is still running"), 2)
    self.assertIn("completion-jfixture", stderr.getvalue())
    self.assertTrue(service.jobs("s", "result", "jfixture")["result_delivery_complete"])

  def test_native_background_warning_and_rewatch_preserve_foreground_wait(self) -> None:
    self.deadline_fixture()
    sid = "s"
    st.save_session(sid, st.session(sid) | {"host_kind": "codex"})
    payload = {"session_id": sid, "job_id": "jfixture"}
    with patch("delivery.time.time", return_value=3700), patch.dict(os.environ, {"DELEGATE_CALLER_HOST": "codex"}):
      def finish(_: float) -> None:
        self.assertNotIn("parent_deadline_warning", st.job("jfixture"))
        st.update_job("jfixture", status="completed")

      with patch("completion.time.sleep", side_effect=finish):
        self.assertEqual(completion.wait(payload)["status"], "completed")
      self.deadline_fixture()
      warning = completion.wait({**payload, "background": True})
      self.assertEqual(warning["status"], "running")
      self.assertFalse(warning["needs_result"])
      self.assertNotIn("next_result_call", warning)
      self.assertIn("parent_deadline_warning", warning)
      self.assertEqual(service.jobs(sid, "status", "jfixture")["completion"]["wait_command"], "delegate-agent wait codex")
      with patch("completion.time.sleep", side_effect=lambda _: st.update_job("jfixture", status="completed")):
        terminal = completion.wait({**payload, "background": True})
      self.assertTrue(terminal["needs_result"])
      self.assertEqual(terminal["next_result_call"]["arguments"]["job_id"], "jfixture")

  def test_parent_deadline_respects_host_session_and_subagent_ownership(self) -> None:
    job = self.deadline_fixture()
    st.save_session("s", st.session("s") | {"host_kind": "codex"})
    payload = {"session_id": "s", "hook_event_name": "PostToolUse", "tool_name": "mcp__x__delegate_job",
      "tool_input": {"action": "watch"}, "tool_response": {"id": "jfixture", "status": "running"}}
    with patch("delivery.time.time", return_value=3700):
      self.assertIsNone(delivery.claim_parent_deadline(job, "another", "codex"))
      self.assertFalse(rewake.watch(payload))
      self.assertNotIn("is still running", str(delegate.hook(payload)))
      with self.assertRaisesRegex(ValueError, "host conversation"):
        completion.wait({"session_id": "s", "job_id": "jfixture", "background": True})
      st.save_session("s", st.session("s") | {"host_kind": "claude"})
      self.assertFalse(rewake.watch(payload | {"session_id": "another"}))
      self.assertFalse(rewake.watch(payload | {"agent_id": "subagent"}))
      self.assertEqual(delegate.hook(payload | {"agent_id": "subagent"}), {})
    self.assertNotIn("parent_deadline_warning", st.job("jfixture"))

  def test_native_background_loop_wait_can_signal_without_consuming_completion(self) -> None:
    job = self.deadline_fixture(loop_id="lfixture")
    state = st.session("s")
    st.save_session("s", {**state, "host_kind": "codex"})
    st.write("loop-lfixture.json", {"id":"lfixture", "session_id":"s", "task_id":job["task_id"],
             "status":"running","requested":"run","current_job":"jfixture","event_seq":2,"ack_seq":2,
             "controller_identity": job["worker_identity"]})
    payload = {"loop_id":"lfixture", "session_id":"s", "after":2, "background":True}
    with patch.dict(os.environ, {"DELEGATE_CALLER_HOST":"codex"}), patch("delivery.time.time",return_value=3700):
      warning = persistent_tasks.wait(payload)
      self.assertEqual(warning["parent_deadline_warning"]["deadline_at"],4600)
      self.assertEqual(warning["next_wait_stdin"],payload)
      self.assertIsNone(st.job("jfixture").get("collected_at"))
      persistent_tasks.event("lfixture","awaiting_review","fixture completed")
      self.assertEqual(persistent_tasks.wait(payload)["status"],"awaiting_review")

  def test_loop_rewake_advisory_preserves_supervision_sequence(self) -> None:
    job = self.deadline_fixture(loop_id="lfixture")
    st.write("loop-lfixture.json", {"id": "lfixture", "status": "running", "requested": "run", "session_id": "s",
      "current_job": "jfixture", "event_seq": 4, "ack_seq": 4, "controller_identity": job["worker_identity"]})
    payload = {"session_id": "s", "tool_name": "mcp__x__delegate_loop",
      "tool_input": {"session_id": "s", "loop_id": "lfixture", "action": "watch"},
      "tool_response": {"id": "lfixture", "status": "running", "notice_after": 4}}
    stderr = io.StringIO()
    now = 3300

    def advance(_: float) -> None:
      nonlocal now
      now = 3600 if now < 3600 else 3700

    with patch("delivery.time.time", side_effect=lambda: now), patch("rewake.sys.stderr", stderr), \
        patch("persistent_tasks.time.monotonic", side_effect=lambda: now - 3300), \
        patch("persistent_tasks.time.sleep", side_effect=advance):
      self.assertTrue(rewake.watch(payload))
      self.assertEqual(now, 3700)
      self.assertEqual(persistent_tasks.load("lfixture")["event_seq"], 4)
      self.assertEqual(persistent_tasks.load("lfixture")["ack_seq"], 4)
      self.assertIsNone(delivery.claim_parent_deadline(st.job("jfixture"), "s", "claude"))
      persistent_tasks.event("lfixture", "awaiting_review", "A step needs review")
      self.assertTrue(rewake.watch(payload))
    self.assertIn("delegate_loop watch for lfixture", stderr.getvalue())
    self.assertIn("persistent-lfixture-5", stderr.getvalue())


if __name__ == "__main__":
  unittest.main()
