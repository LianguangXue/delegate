"""Retry receipts, concurrency and verification recovery through the public dispatch paths."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from threading import Barrier
from unittest.mock import Mock, patch
import io
import json
import os
import time
import unittest

import test_routing_policy as fixtures
import accounting
import attempts
import cli
import delegate
import result_delivery
import service
import storage as st


class DispatchReceiptTests(unittest.TestCase):
  setUp = fixtures.RoutingPolicyTests.setUp
  tearDown = fixtures.RoutingPolicyTests.tearDown

  def args(self, **changes: object) -> dict:
    return dict(session_id="s", agent="codex-reviewer", model="gpt-6.1-sol", effort="high",
                task="Assess this proposal", acceptance="List evidence", rationale="Independent review",
                cwd=self.tmp.name, work_item="architecture", request_id="design-a") | changes

  def test_concurrent_retransmit_has_one_worker_and_one_registration(self) -> None:
    start = Barrier(2)
    def send(_: int) -> dict:
      start.wait(timeout=10)
      return delegate.dispatch("delegate_run", self.args(agent="auto", model="auto", effort="auto",
        workflow="gate-review", permissions="read-only"))
    with patch("service.subprocess.Popen", return_value=Mock(pid=os.getpid())) as launch:
      with ThreadPoolExecutor(max_workers=2) as pool:
        a, b = list(pool.map(send, [0, 1]))
    launch.assert_called_once()
    self.assertEqual((a["id"], a["request_id"]), (b["id"], "design-a"))
    self.assertEqual({a["dispatch_state"], b["dispatch_state"]}, {"created", "replayed"})
    self.assertEqual(a["next_call"], {"name": "delegate_job", "arguments": {
      "action": "status", "session_id": "s", "job_id": a["id"]}})
    self.assertEqual(st.session("s")["jobs"], [a["id"]])
    self.assertEqual(accounting.load(a["task_id"])["jobs"], [a["id"]])

  def test_lost_reply_and_completed_result_replay_even_when_config_changes(self) -> None:
    with patch("service.subprocess.Popen", return_value=Mock(pid=os.getpid())) as launch:
      with patch("service._dispatch_receipt", side_effect=BrokenPipeError("client disconnected")), self.assertRaises(BrokenPipeError):
        delegate.dispatch("delegate_run", self.args())
      jid, = st.session("s")["jobs"]
      st.update_job(jid, status="completed", result="evidence", finished_at=time.time())
      # Use the CLI JSON transport with the original MCP request. Reading the receipt spends no quota.
      service.control("s", "off")
      payload = {"name": "delegate_run", "arguments": self.args(notify=True, rationale="lost reply")}
      out = io.StringIO()
      with patch("sys.stdin", io.StringIO(json.dumps(payload))), redirect_stdout(out):
        self.assertEqual(cli.main(["call"], delegate.dispatch, delegate.tool_list), 0)
      receipt = json.loads(out.getvalue())
      self.assertEqual((receipt["id"], receipt["dispatch_state"], receipt["next_call"]["arguments"]["action"]),
                       (jid, "replayed", "result"))
      self.assertFalse(st.job(jid).get("collected_at"))
      with self.assertRaisesRegex(ValueError, f"{jid} with different dispatch arguments"):
        delegate.dispatch("delegate_run", self.args(permissions="full-access"))
      self.assertEqual(st.session("s")["jobs"], [jid])
    launch.assert_called_once()

  def test_independent_readonly_opinions_share_work_item_and_limits(self) -> None:
    with patch("credentials.environment", return_value={}), \
         patch("service.subprocess.Popen", return_value=Mock(pid=os.getpid())) as launch:
      a = service.run(**self.args(blind_context=True))
      b = service.run(**self.args(agent="company-reviewer", model="deepseek-flash", blind_context=True, request_id="design-b"))
      self.assertEqual(a["work_item"], b["work_item"])
      self.assertNotEqual(a["id"], b["id"])
      # A new ID alone does not authorize concurrent work on the same item.
      blocked = service.run(**self.args(request_id="design-c"))
      self.assertEqual((blocked["action"], set(blocked["job_ids"])), ("wait", {a["id"], b["id"]}))
      self.assertIn(blocked["next_call"]["arguments"]["job_id"], blocked["job_ids"])
      task = accounting.load(a["task_id"])
      task["max_attempts"] = 2
      accounting.save(task)
      with self.assertRaisesRegex(ValueError, "attempt limit"):
        service.run(**self.args(request_id="design-c", blind_context=True))
    self.assertEqual(launch.call_count, 2)

  def test_unkeyed_pending_result_and_legacy_records_return_original_coordinates(self) -> None:
    args = self.args()
    del args["request_id"]
    with patch("service.subprocess.Popen", return_value=Mock(pid=os.getpid())) as launch:
      first = service.run(**args)
      st.update_job(first["id"], status="completed", review="pending", finished_at=time.time(), result="done")
      for a in (args, dict(args, agent="auto", model="auto", effort="auto")):
        repeat = service.run(**a)
        self.assertEqual((repeat["action"], repeat["job_id"]), ("collect", first["id"]))
        self.assertEqual(repeat["next_call"]["arguments"]["action"], "result")
    launch.assert_called_once()

  def test_waited_replay_finishes_delivery_without_requesting_the_report_again(self) -> None:
    with patch("service.subprocess.Popen", return_value=Mock(pid=os.getpid())) as spawn:
      first = service.run(**self.args())
      st.update_job(first["id"], status="completed", result="Final report", finished_at=time.time())
      receipt = service.run(**self.args(wait_seconds=1))
    spawn.assert_called_once()
    self.assertEqual(receipt["result"], "Final report")
    self.assertTrue(receipt["result_delivery_complete"])
    self.assertIsNone(receipt["next_call"])

  def test_interrupted_registration_and_failed_spawn_keep_request(self) -> None:
    with patch("service.subprocess.Popen", side_effect=OSError("fixture spawn failure")) as launch:
      job = service.run(**self.args())
      self.assertEqual(job["status"], "failed")
      self.assertEqual(service.run(**self.args())["id"], job["id"])
    launch.assert_called_once()
    # Simulate loss of the session-index write while its WAL entry is still present.
    state = st.session("s")
    del state["dispatch_requests"]
    st.save_session("s", state)
    jid = job["id"]
    st.write("dispatch-pending.json", [jid])
    st.write("dispatch-" + jid + ".json", {"job": st.job(jid)})
    with patch("service.subprocess.Popen") as no_spawn:
      self.assertEqual(service.run(**self.args())["id"], jid)
      self.assertEqual(st.session("s")["dispatch_requests"]["design-a"], jid)
      self.assertEqual(st.read("dispatch-pending.json"), [])
    no_spawn.assert_not_called()

  def test_verify_schema_and_cli_error_identify_the_field_and_original_job(self) -> None:
    props = next(t for t in delegate.tool_list() if t["name"] == "delegate_job")["inputSchema"]["properties"]
    self.assertEqual(props["verdict"]["enum"], list(attempts.REPORT_VERDICTS))
    with patch("service.subprocess.Popen", return_value=Mock(pid=os.getpid())):
      jid = service.run(**self.args())["id"]
    st.update_job(jid, status="completed", result="done", finished_at=time.time())
    payload = {"name": "delegate_job", "arguments": {"session_id": "s", "job_id": jid, "action": "verify",
               "verdict": "rejected", "evidence": "Observed an invalid result"}}
    err = io.StringIO()
    with patch("sys.stdin", io.StringIO(json.dumps(payload))), redirect_stderr(err):
      self.assertEqual(cli.main(["call"], delegate.dispatch, delegate.tool_list), 2)
    problem = json.loads(err.getvalue())
    self.assertEqual((problem["job_id"], problem["field"]), (jid, "verdict"))
    self.assertEqual(problem["example_call"]["arguments"]["action"], "verify")
    self.assertEqual(st.job(jid)["review"], "pending")
    direct_error = io.StringIO()
    with redirect_stderr(direct_error):
      self.assertEqual(cli.main(["verify", jid, "--session-id", "s", "--verdict", "rejected", "--evidence", "Fixture"],
                                delegate.dispatch, delegate.tool_list), 2)
    self.assertEqual(json.loads(direct_error.getvalue())["example_call"], problem["example_call"])

  def test_cli_delivers_coordinates_before_wait_and_forwards_key(self) -> None:
    stdout, stderr = io.StringIO(), io.StringIO()
    def finish(payload: dict) -> None:
      jid = payload["job_id"]
      early = json.loads(stderr.getvalue().splitlines()[-1])
      self.assertEqual((early["job_id"], early["session_id"], early["request_id"]), (jid, "s", "cli-review"))
      self.assertEqual(early["next_call"]["arguments"]["action"], "status")
      self.assertEqual(stdout.getvalue(), "")
      st.update_job(jid, status="completed", result="Delivered report", finished_at=time.time())
    with patch("service.subprocess.Popen", return_value=Mock(pid=os.getpid())) as spawn, \
         patch("cli.completion.wait", side_effect=finish) as wait, redirect_stdout(stdout), redirect_stderr(stderr):
      code = cli.main(["ask", "codex-review", "Inspect the evidence", "--host", "claude", "--session-id", "s",
                       "--model", "gpt-6.1-sol", "--effort", "high", "--cwd", self.tmp.name,
                       "--request-id", "cli-review"], delegate.dispatch, delegate.tool_list)
    self.assertEqual(code, 0)
    self.assertIn("Delivered report", stdout.getvalue())
    spawn.assert_called_once()
    wait.assert_called_once()

  def test_oversized_dispatch_receipt_keeps_job_and_next_call(self) -> None:
    followup = {"name": "delegate_job", "arguments": {"action": "status", "session_id": "s", "job_id": "j1"}}
    encoded = result_delivery.wire({"id": "j1", "job_id": "j1", "request_id": "review", "dispatch_state": "created",
                                 "next_call": followup, "acceptance": "x" * (1 + result_delivery.WIRE_LIMIT)})
    receipt = json.loads(encoded)
    self.assertTrue(receipt["response_truncated"])
    self.assertEqual((receipt["job_id"], receipt["request_id"], receipt["next_call"]), ("j1", "review", followup))

  def test_key_is_local_to_session_and_unbound_on_rejection(self) -> None:
    with patch("service.subprocess.Popen", return_value=Mock(pid=os.getpid())) as spawn:
      with self.assertRaisesRegex(ValueError, "operation"):
        service.run(**self.args(operation="typo"))
      self.assertNotIn("design-a", st.session("s").get("dispatch_requests", {}))
      first = service.run(**self.args())
      second = service.run(**self.args(session_id="other", one_shot=True))
      self.assertNotEqual(first["id"], second["id"])
      self.assertEqual(st.session("other")["jobs"], [second["id"]])
    self.assertEqual(spawn.call_count, 2)
