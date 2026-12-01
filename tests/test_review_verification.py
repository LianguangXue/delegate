"""Independent report acceptance and subject findings, with disposable state and no inference."""
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch
import os
import io
import json

from test_result_notifications import DeliveryFixture
import accounting as ac
import cli
import delegate
import dispatch_policy
import handoff
import inspection
import optimizer
import service
import storage as st


class ReviewVerificationTests(DeliveryFixture):
  def setUp(self) -> None:
    super().setUp()
    st.update_job("jfixture", work_item="gate", cwd=self.tmp.name, role={"workspace": "read-only"},
      model="gpt-6.2-sol", worker_identity=None, inference_state="attempted",
      usage_delta={"inputTokens": 10, "outputTokens": 1})

  def add_review(self, job_id: str, **changes: object) -> None:
    job = {**st.job("jfixture"), "id": job_id, "review": "pending"}
    for key in ("subject_verdict", "review_evidence", "evidence_checkpoint"):
      job.pop(key, None)
    st.write("job-" + job_id + ".json", {**job, **changes})
    self.task["jobs"].append(job_id)
    ac.save(self.task)
    state = st.session("s")
    state["jobs"].append(job_id)
    st.save_session("s", state)

  def samples(self) -> dict:
    with st.locked():
      ac.calibrate_locked({**self.task, "status": "closed"})
    return st.read("optimization-samples.json")

  def astra_rejection(self, job_id: str) -> str:
    return dispatch_policy.reason("gpt-6-astra", {}, {}, previous=st.job(job_id),
      cfg={"model_policy": {"mode": "sol-first"}}, complexity="standard")

  def test_valid_finding_is_worker_success_in_receipt_status_report_and_handoff(self) -> None:
    evidence = "Confirmed the report reproduces the rounding error in the proposed code."
    schemas = {tool["name"]: tool["inputSchema"] for tool in delegate.tool_list()}
    for tool in ("delegate_job", "delegate_loop"):
      self.assertEqual(schemas[tool]["properties"]["subject_verdict"]["enum"], ["passed", "needs-work", "blocked"])
      self.assertNotIn("subject_verdict", schemas[tool]["required"])
    verify = delegate.TOOL_FUNCTIONS["delegate_job"]
    with patch("service.subprocess.Popen") as spawn:
      receipt = verify("s", "verify", "jfixture", verdict="accepted", subject_verdict="needs-work", evidence=evidence)
      spawn.assert_not_called()
    self.assertFalse(receipt["result_text_included"])
    self.assertEqual(receipt["review_evidence"], evidence)
    second = verify("s", "verify", "jfixture", verdict="accepted", evidence="Reviewed report format and citations.")
    self.assertEqual(second["subject_evidence"], evidence)
    self.assertNotEqual(second["subject_evidence"], second["review_evidence"])
    for value in (receipt, verify("s", "status", "jfixture"), verify("s", "list")[0], ac.report(self.task)["jobs"][0]):
      self.assertEqual((value["review"], value["subject_verdict"]), ("accepted", "needs-work"))

    st.update_job("jfixture", cli_session="native-conversation-id")
    state = st.session("s")
    state["am_binding"] = {"task_id": "fixture", "root": self.tmp.name}
    st.save_session("s", state)
    with patch("handoff.subprocess.run", side_effect=OSError("fixture receiver unavailable")) as sender:
      handed_off = handoff.link("s", "report")
    job = handed_off["snapshot"]["jobs"][0]
    self.assertEqual((job["review"], job["subject_verdict"], job["subject_evidence"]),
                     ("accepted", "needs-work", evidence))
    self.assertEqual(json.loads(sender.call_args.kwargs["input"])["jobs"][0], job)
    row = self.samples()[self.task["id"]]["rows"][0]
    self.assertTrue(row["accepted"])
    self.assertTrue(row["quality_known"])
    self.assertTrue(self.astra_rejection("jfixture"))

  def test_new_findings_after_a_pass_start_a_fresh_gate_round(self) -> None:
    jobs = [{"id": "old", "subject_verdict": "needs-work"}, {"id": "resolved", "subject_verdict": "passed"},
            {"id": "new", "subject_verdict": "needs-work"}]
    self.assertEqual([j["id"] for j in optimizer.open_gate_rounds(jobs)], ["new"])

  def test_late_verified_report_refreshes_the_closed_task_sample(self) -> None:
    self.task["status"] = "closed"
    ac.save(self.task)
    service.jobs("s", "verify", "jfixture", verdict="accepted", subject_verdict="needs-work",
                 evidence="The reproduced discrepancy supports the reviewed finding.")
    self.assertTrue(st.read("optimization-samples.json")[self.task["id"]]["rows"][0]["accepted"])

  def test_failed_execution_cannot_supply_an_accepted_sample(self) -> None:
    st.update_job("jfixture", status="failed", error="Fixture transport error", review="accepted")
    with self.assertRaisesRegex(ValueError, "successfully completed"):
      service.jobs("s", "verify", "jfixture", verdict="accepted", evidence="Inspected partial output")
    self.assertFalse(self.samples()[self.task["id"]]["rows"][0]["accepted"])
    self.assertNotEqual((optimizer.work_state(self.task, "gate") or {}).get("action"), "reuse")

  def test_followup_coordinates_preserve_subject_and_cap_under_registration_lock(self) -> None:
    service.control("s","on",agents=["codex-reviewer"])
    service.jobs("s","result","jfixture")
    first = service.jobs("s","verify","jfixture",verdict="accepted",subject_verdict="needs-work",evidence="Found discrepancy")
    suggested = first["review_followup"]["arguments"]
    self.assertEqual(suggested["work_item"], "gate")
    args = dict(suggested, task="Check revised output",acceptance="Verify round-one findings",rationale="Revised fixture")
    with patch("service.catalog",return_value={"models":[{"model":"gpt-6.2-sol","supportedReasoningEfforts":[{"reasoningEffort":"high"}]}]}), \
         patch("service.quota",return_value={"status":"unknown"}),patch("service.subprocess.Popen",return_value=Mock(pid=os.getpid())) as spawn:
      for changes in ({"work_item":"gate-r2"}, {"session_id":"other"}, {"operation":"write"}, {"cwd":"/"}):
        with self.assertRaises(ValueError):
          service.run(**{**args, **changes})
      spawn.assert_not_called()
      second = service.run(**args)
      self.assertEqual((second["work_item"],second["review_round_number"],second["review_of"]),("gate",2,"jfixture"))
      st.update_job(second["id"],status="completed",worker_identity=None,collected_at=1,review="accepted",subject_verdict="needs-work")
      third = service.run(**{**args,"review_of":second["id"]})
      self.assertEqual(third["action"],"escalate_to_user")
      self.assertEqual(spawn.call_count,1)
      self.assertEqual(service.jobs("s","result",second["id"],result_view="summary")["review_followup"]["action"],"escalate_to_user")
    state = st.session("s"); state.pop("active_task"); st.save_session("s",state)
    with self.assertRaisesRegex(ValueError,"original open task"):
      service.run(**args)

  def test_cli_verify_forwards_both_verdicts_and_requires_evidence(self) -> None:
    args = ["verify", "jfixture", "--session-id", "s", "--verdict", "accepted", "--subject-verdict", "blocked"]
    output = io.StringIO()
    with redirect_stdout(output):
      code = cli.main([*args, "--evidence", "Report checked; required subject fixture is unavailable"],
        lambda name, arguments: delegate.TOOL_FUNCTIONS[name](**arguments), delegate.tool_list)
    self.assertEqual(code, 0)
    self.assertEqual(json.loads(output.getvalue())["subject_verdict"], "blocked")
    record = st.job("jfixture")
    for changes in ({"evidence": " "}, {"subject_verdict": "accepted"}, {"verdict": ""}):
      arguments = {"verdict": "accepted", "evidence": "Checked", "subject_verdict": "passed", **changes}
      with self.assertRaises(ValueError):
        service.jobs("s", "verify", "jfixture", **arguments)
      self.assertEqual(st.job("jfixture"), record)

  def test_subject_redo_and_cap_are_distinct_from_acceptance_and_reuse(self) -> None:
    artifact = Path(self.tmp.name) / "subject.txt"
    artifact.write_text("original")
    inspection.inspect("s", "checkpoint", "jfixture", ["subject.txt"])
    service.jobs("s", "verify", "jfixture", verdict="accepted", evidence="Original checks passed", subject_verdict="passed")
    self.assertEqual(optimizer.work_state(self.task, "gate")["action"], "reuse")

    self.add_review("jblock")
    service.jobs("s", "verify", "jblock", verdict="accepted", evidence="Missing input", subject_verdict="blocked")
    decision = optimizer.work_state(self.task, "gate")
    self.assertEqual((decision["action"], decision["job_id"], decision["subject_verdict"]), ("replan", "jblock", "blocked"))
    self.assertEqual(service._review_rounds("s", "gate"), 0)

    # Resolve the validation blocker and record the reproduced defect on the same result.
    service.jobs("s", "verify", "jblock", verdict="accepted", evidence="Defect reproduced", subject_verdict="needs-work")
    self.assertEqual(service._review_rounds("s", "gate"), 1)
    self.assertIsNone(optimizer.work_state(self.task, "gate"))
    with st.locked():
      optimizer.validate_locked(self.task, {"work_item": "gate"})

    artifact.write_text("revision")
    self.add_review("jredo")
    inspection.inspect("s", "checkpoint", "jredo", ["subject.txt"])
    service.jobs("s", "verify", "jredo", verdict="accepted", evidence="Revision still fails", subject_verdict="needs-work")
    decision = optimizer.work_state(self.task, "gate")
    self.assertEqual((decision["action"], decision["review_round"]), ("escalate_to_user", 2))
    service.control("s", "on")
    with patch("service.catalog") as catalog, patch("service.quota") as quota:
      planned = service.plan_task("s", work_item="gate", workflow="gate-review")
      self.assertEqual((planned["action"], planned["review_round"]), ("escalate_to_user", 2))
      catalog.assert_not_called()
      quota.assert_not_called()
    with st.locked(), self.assertRaisesRegex(ValueError, "Review round cap"):
      optimizer.validate_locked(self.task, {"work_item": "gate"})
    inspection.inspect("s", "checkpoint", "jredo", ["subject.txt"])
    self.assertEqual(st.job("jredo")["subject_verdict"], "needs-work")
    self.assertEqual(service._review_rounds("s", "gate"), 2)
    service.jobs("s", "verify", "jredo", verdict="accepted", evidence="Parent confirmed fix after cap", subject_verdict="passed")
    self.assertEqual(optimizer.work_state(self.task, "gate")["job_id"], "jredo")
    artifact.write_text("another revision")
    self.assertEqual(optimizer.work_state(self.task, "gate")["action"], "replan")
    inspection.inspect("s", "checkpoint", "jredo", ["subject.txt"])
    self.assertIsNone(st.job("jredo")["subject_verdict"])

  def test_legacy_review_unknown_and_known_report_failure_drive_different_learning(self) -> None:
    st.update_job("jfixture", review="needs-work", review_evidence="Counterexample found")
    legacy = st.job("jfixture")
    self.add_review("jreport", work_item="report")
    service.jobs("s", "verify", "jreport", verdict="needs-work", evidence="The report omitted the required counterexample")
    self.add_review("jpreflight", work_item="report", status="failed", inference_state="not_started",
      failure_kind="infrastructure", usage_delta={"inputTokens": 0, "outputTokens": 0}, error="Fixture preflight failed")
    service.jobs("s", "verify", "jpreflight", verdict="needs-work", evidence="Could not launch worker")
    self.assertTrue(self.astra_rejection("jfixture"))
    self.assertFalse(self.astra_rejection("jreport"))
    self.assertTrue(self.astra_rejection("jpreflight"))
    self.assertEqual(service._review_rounds("s", "gate"), 1)
    self.assertEqual(service._review_rounds("s", "report"), 0)
    history = self.samples()
    rows = history[self.task["id"]]["rows"]
    self.assertEqual([(row["quality_known"], row["model_attempted"]) for row in rows],
                     [(False, True), (True, True), (False, False)])
    # Older compact samples lacked review provenance. Preserve cost while withholding quality.
    rows[0].pop("review_ambiguous")
    rows[0]["quality_known"] = True
    history[self.task["id"]]["parent_share"] = 10
    observed = optimizer.observations(self.task, "codex-reviewer", "gpt-6.2-sol", "medium", history)
    self.assertEqual((observed["attempts"], observed["quality_known_attempts"], observed["cost_samples"]), (2, 1, 2))
    self.assertAlmostEqual(observed["smoothed_success_rate"], 1 / 3)
    self.assertEqual(st.job("jfixture"), legacy)
