"""Synthetic public-transport, funding, report-delivery and bounded-extension regressions."""
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch
import io
import json
import os
import unittest

import test_result_notifications as delivery_fixtures
import test_routing_policy as routing_fixtures
import accounting
import cli
import delegate
import delivery
import gc_store
import registration
import result_delivery
import routing_policy
import runtime
import service
import storage as st


PROFILE = {"kind": "review", "scope": "bounded", "risk": "low", "uncertainty": "low", "validation": "inspection"}


class ReadRoutingTests(unittest.TestCase):
  setUp = routing_fixtures.RoutingPolicyTests.setUp
  tearDown = routing_fixtures.RoutingPolicyTests.tearDown

  def test_omitted_target_runs_the_shared_planner_and_explicit_model_is_pinned(self) -> None:
    self.cfg["max_concurrency"] = 4
    st.write("config.json", self.cfg)
    args = dict(session_id="s", cwd=self.tmp.name, task="Compare the Markdown release notes", acceptance="List conflicts",
                task_profile=PROFILE, workflow="gate-review", permissions="read-only", work_item="mcp-review")
    with patch("credentials.environment", return_value={}), patch("service.subprocess.Popen", return_value=Mock(pid=os.getpid())):
      a = delegate.dispatch("delegate_run", dict(args, model="gpt-6.1-sol"))
      self.assertEqual((a["model"], a["route_origin"], a["selection"]["pilot"]), ("gpt-6.1-sol", "cross_backend_plan", "bounded-read"))
      out = io.StringIO()
      with redirect_stdout(out), redirect_stderr(io.StringIO()):
        self.assertEqual(cli.main(["ask", args["task"], "--workflow", "gate-review", "--operation", "read", "--background",
          "--work-item", "cli-review", "--session-id", "s", "--host", "claude", "--cwd", self.tmp.name,
          "--task-profile", json.dumps(PROFILE), "--model", "gpt-6.1-sol"], delegate.dispatch, delegate.tool_list), 0)
      self.assertEqual(json.loads(out.getvalue())["model"], a["model"])
      self.assertEqual(json.loads(out.getvalue())["selection"]["providers_compared"], a["selection"]["providers_compared"])

  def test_implicit_admission_excludes_expanded_or_unqualified_work(self) -> None:
    args = {"session_id":"s", "task":"Review documentation", "acceptance":"Show evidence", "cwd":self.tmp.name,
            "workflow":"copy-ux"}
    for changes in ({"complexity":"complex"}, {"escalate":True}, {"operation":"write"}, {"network_access":True},
                    {"requirements":{"gpu":True}}, {"permissions":"workspace-shell"}, {"task_profile":dict(PROFILE,risk="high")},
                    {"task_profile":dict(PROFILE,validation="tests")}, {"required_files":["auth/login.md"]}):
      with self.subTest(changes=changes), patch("service.run") as start, self.assertRaises(ValueError):
        delegate.dispatch("delegate_run", {**args, **changes})
      start.assert_not_called()
    self.assertEqual(st.session("s")["jobs"], [])

  def test_funding_preference_stays_inside_work_and_capability_band(self) -> None:
    def candidate(name: str, paid: bool, remaining: int | None, cost: int) -> dict:
      return {"action":"delegate","provider":name,"agent":name,"funding":"API balance" if paid else "subscription",
              "expected_processed_tokens":cost,"capability_tier":1,"preference_rank":0 if paid else 1,
              "quota":{"remaining_percent":remaining}}
    company = candidate("company",True,None,100)
    sub = candidate("codex",False,75,110)
    win, why = routing_policy.select([company,sub],1,read_pilot=True)
    self.assertEqual(win,sub)
    self.assertEqual(why["alternative"]["provider"],"company")
    for other in (candidate("codex",False,None,110),candidate("codex",False,80,130),
                  {**sub,"capability_tier":2}):
      self.assertEqual(routing_policy.select([company,other],1,read_pilot=True)[0],company)


class CompactDeliveryTests(delivery_fixtures.DeliveryFixture):
  def test_structured_delivery_exports_exact_version_and_preview_is_uncollected(self) -> None:
    brief = "Conclusion: pass. Acceptance: PASS. Evidence: a.py:9. Open issues: none."
    body = "## Delegate summary\n" + brief + "\n## Details\n" + ("完整证据\n" * 8000)
    st.update_job("jfixture", result=body)
    args = {"session_id":"s","job_id":"jfixture","action":"result"}
    preview = delegate.dispatch("delegate_job",dict(args,result_view="summary"))
    self.assertEqual(preview["summary_text"],brief)
    self.assertFalse(st.job("jfixture").get("collected_at"))
    real = delegate.dispatch("delegate_job",args)
    self.assertTrue(real["result_delivery_complete"])
    self.assertLess(len(result_delivery.serialize(real).encode()),2200)
    self.assertEqual(Path(real["result_file"]).read_text(),body)
    self.assertEqual(real["result_sha256"],result_delivery.fingerprint(body))
    self.assertEqual(st.job("jfixture")["review"],"pending")
    self.assertTrue(delegate.dispatch("delegate_job",args)["result_unchanged"])

  def test_gc_selects_only_unchanged_automatic_copy(self) -> None:
    job = st.update_job("jfixture",result="## Delegate summary\nOK\n## Details\nEvidence")
    auto = result_delivery.deliver_brief(job,"OK")
    user_file = Path(self.tmp.name)/"my-report.md"
    result_delivery.export("s","jfixture",str(user_file))
    manual = result_delivery.artifact("s","jfixture")
    recorded = st.job("jfixture")
    self.assertEqual(gc_store.managed_reports(st.root(),"jfixture",recorded),[Path(auto["result_file"])])
    self.assertNotEqual(auto["result_file"],manual["result_file"])
    Path(auto["result_file"]).write_text("User edit")
    self.assertEqual(gc_store.managed_reports(st.root(),"jfixture",recorded),[])
    self.assertEqual(user_file.read_text(),job["result"])

  def test_stale_brief_and_failed_export_never_acknowledge_current_report(self) -> None:
    old = st.update_job("jfixture",result="## Delegate summary\nold\n## Details\nold evidence")
    new = st.update_job("jfixture",result="## Delegate summary\nnew\n## Details\nnew evidence")
    for j, fail in ((old,False),(new,True)):
      with patch("result_delivery.os.link",side_effect=OSError("fixture storage unavailable")) if fail else patch.dict(os.environ,{}):
        view = result_delivery.deliver_brief(j, result_delivery.report_brief(j["result"]))
      self.assertFalse(view["result_delivery_complete"])
      self.assertEqual(view["summary_text"],"new")
      self.assertEqual(view["next_result_call"]["arguments"]["result_sha256"],result_delivery.fingerprint(new["result"]))
    self.assertFalse(st.job("jfixture").get("collected_at"))

  def test_cursor_ignores_heartbeat_and_preserves_notify_readiness_and_new_evidence(self) -> None:
    record = dict(self.job, job_id="jfixture", status="running",runtime={"phase":"executing","heartbeat_age_seconds":1},
                  completion={"mode":"notify","watcher_active":False,"stop_may_defer":False,
                              "wait_command":"delegate-agent wait", "wait_stdin":{"job_id":"jfixture"}})
    first = result_delivery.job_head(record)
    self.assertEqual(first["next_action"],"arm_background_wait")
    record["runtime"]["heartbeat_age_seconds"] = 4
    self.assertTrue(result_delivery.job_head(record,first["status_cursor"])["unchanged"])
    self.assertNotIn("unchanged", result_delivery.job_head({**record, "id": "another"}, first["status_cursor"]))
    record["progress_checkpoint"] = {"completed":2,"total":3}
    record["completion"].update(watcher_active=True,stop_may_defer=True)
    changed = result_delivery.job_head(record,first["status_cursor"])
    self.assertNotIn("unchanged",changed)
    self.assertEqual(changed["next_action"],"await_notification")
    self.assertEqual(changed["progress"]["completed"],2)

  def test_active_result_uses_compact_status_but_explicit_pages_keep_partial_text(self) -> None:
    st.update_job("jfixture",status="running",finished_at=None,result="Partial content")
    with patch("service.reconcile",side_effect=st.job):
      brief = service.jobs("s","result","jfixture")
      page = service.jobs("s","result","jfixture",result_view="page")
    self.assertEqual((brief["result_view"], brief["result_delivery_complete"]),("status",False))
    self.assertNotIn("result",brief)
    self.assertEqual(page["result"],"Partial content")
    self.assertFalse(st.job("jfixture").get("collected_at"))

  def test_cli_short_report_broken_stdout_is_not_collected(self) -> None:
    job = st.update_job("jfixture",result="## Delegate summary\nShort valid answer")
    class BrokenOutput(io.StringIO):
      def flush(self) -> None:
        raise BrokenPipeError("fixture closed its pipe")
    with patch("service.start",return_value=job), patch("cli.reconcile",return_value=job), \
         redirect_stdout(BrokenOutput()), redirect_stderr(io.StringIO()):
      rc=cli.main(["ask","codex-review","Check","--cwd",self.tmp.name,"--session-id","s","--host","claude"],
                  delegate.dispatch,delegate.tool_list)
    self.assertNotEqual(rc,0)
    self.assertFalse(st.job("jfixture").get("collected_at"))

  def test_observed_calls_stop_delivery_snapshot_at_first_complete(self) -> None:
    for text, complete in (("abc",False),("证据",True),("ok",True)):
      delivery.record_tool_reply("delegate_job",{"id":"jfixture","result_delivery_complete":complete},text)
    result = accounting.task_tool("s",task_id=self.task["id"])["parent_communication"]
    self.assertEqual(result["observed_jobs"],1)
    self.assertEqual(result["by_job"]["jfixture"]["through_delivery"],{"calls":2,"utf8_bytes":9})
    self.assertEqual(result["calls"],3)
    self.assertFalse(st.job("jfixture").get("collected_at"))


class ShortDeadlineTests(delivery_fixtures.DeliveryFixture):
  def running(self, **changes: object) -> dict:
    return st.update_job("jfixture", **(dict(status="running",finished_at=None,execution_started_at=100,
      phase="executing",timeout_seconds=900,runtime_revision=0,auto_extend={"seconds":200,"max_observed_tokens":1000},
      auto_extension=None,usage_observed_at=990,usage_delta={"inputTokens":400,"outputTokens":50},
      provider={"kind":"codex"},last_completed_command_at=995,cancel_requested=False) | changes))

  def test_soft_warning_grant_once_and_observed_budget_stop(self) -> None:
    job = self.running()
    self.assertIsNone(runtime.parent_warning_deadline(job,819.999))
    self.assertEqual(runtime.parent_warning_deadline(job,820),1000)
    with patch("runtime.time.monotonic", return_value=1000), patch("runtime.time.time",return_value=1000):
      self.assertIsNone(runtime.claim_stop("jfixture",100))
      self.assertEqual(st.job("jfixture")["timeout_seconds"],1100)
      self.assertIsNone(runtime.claim_stop("jfixture",100))
      st.update_job("jfixture",usage_delta={"inputTokens":999,"outputTokens":1})
      self.assertEqual(runtime.claim_stop("jfixture",100),"cancelled")
      self.assertEqual(st.job("jfixture")["runtime_revision"],1)

  def test_no_grant_without_fresh_evidence_measurement_or_both_authorizations(self) -> None:
    for change in ({"auto_extend":None},{"usage_delta":None},{"usage_observed_at":101},{"last_completed_command_at":101},
                   {"runtime_revision":1},{"provider":{"kind":"antigravity"}},{"phase":"collecting-result"}):
      with self.subTest(change=change), patch("runtime.time.monotonic",return_value=1000), patch("runtime.time.time",return_value=1000):
        self.running(**change)
        self.assertEqual(runtime.claim_stop("jfixture",100),"timed_out")
    for grant in ({"seconds":250},{"seconds":250,"max_observed_tokens":0},{"seconds":1000,"max_observed_tokens":100}):
      with self.assertRaises(ValueError):
        runtime.validate_auto_extend(grant,900,1800)

  def test_shared_budget_and_idempotency_compatibility(self) -> None:
    j = self.running()
    self.assertEqual(registration.fingerprint({"cwd":self.tmp.name}),registration.fingerprint({"cwd":self.tmp.name,"auto_extend":None}))
    task = accounting.load(self.task["id"])
    task.update(token_budget=600,detached_controller=True)
    accounting.save(task)
    self.assertEqual(runtime.extension_ceiling(j,1000),600)
    task.update(token_budget=400)
    accounting.save(task)
    with patch("runtime.time.monotonic",return_value=1000), patch("runtime.time.time",return_value=1000):
      self.assertEqual(runtime.claim_stop("jfixture",100),"timed_out")
