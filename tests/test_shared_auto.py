"""Normal CLI and MCP dispatch must compare the same eligible routes."""
import contextlib
import io
import json
import os
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import test_routing_policy as fixtures
import cli
import delegate
import optimizer
import service
import storage as st


class SharedAutoTests(unittest.TestCase):
  setUp = fixtures.RoutingPolicyTests.setUp
  tearDown = fixtures.RoutingPolicyTests.tearDown

  def test_cli_and_mcp_choose_the_same_provider_and_explain_why(self) -> None:
    Path(self.tmp.name, "brief.md").write_text("known evidence")
    profile = {"kind": "review", "scope": "bounded", "uncertainty": "low",
               "risk": "medium", "validation": "inspection"}
    def quotas(provider: str, **kwargs) -> dict:
      window = {"rateLimits": {"primary": {"usedPercent": 90}}} if provider == "codex" else {"five_hour": {"used_percentage": 20}}
      return {"status": "known", "data": window}
    with patch("service.quota", side_effect=quotas), patch("service.credentials.environment", return_value={}), \
         patch("service.subprocess.Popen", return_value=Mock(pid=os.getpid())), patch.dict(os.environ), \
         contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()) as err:
      code = cli.main(["ask", "auto", "Review brief", "--host", "claude", "--session-id", "s", "--cwd", self.tmp.name,
                       "--files", "brief.md", "--task-profile", json.dumps(profile), "--workflow", "gate-review",
                       "--permissions", "read-only", "--background"], delegate.dispatch, delegate.tool_list)
      self.assertEqual(code, 0, err.getvalue())
      first = st.job(st.session("s")["jobs"][-1])
      second = service.run("s", "auto", "auto", "auto", "Review another brief", "Check the evidence",
                           "Independent review", self.tmp.name, work_item="second", workflow="gate-review",
                           permissions="read-only", required_files=["brief.md"], task_profile=profile)
    for job in (first, second):
      self.assertEqual((job["provider_name"], job["model"], job["effort"]), ("company", "deepseek-flash", "high"))
      self.assertTrue(job["plan_id"])
      self.assertEqual(st.read("plan-" + job["plan_id"] + ".json")["used_by"], job["id"])
      explanation = job["selection"]
      self.assertEqual(explanation["alternative"]["provider"], "codex")
      self.assertEqual(explanation["remaining_percent"], 80)
      self.assertIn("quota headroom", explanation["reason"])
    wire = json.loads(stdout.getvalue())
    self.assertEqual(wire["selection"]["reason"], first["selection"]["reason"])
    self.assertEqual(wire["selection"]["alternative"]["provider"], "codex")

  def test_explicit_model_and_effort_constrain_auto_and_cannot_unlock_manual_account(self) -> None:
    with patch("service.subprocess.Popen", return_value=Mock(pid=os.getpid())) as spawn:
      job = service.run("s", "auto", "gpt-6.1-sol", "xhigh", "Read", "Evidence", "User pin", self.tmp.name,
                        complexity="standard", workflow="gate-review", work_item="pin")
      self.assertEqual((job["model"], job["effort"]), ("gpt-6.1-sol", "xhigh"))
      decision = service.run("s", "auto", "unavailable-model", "high", "Read", "Evidence", "User pin", self.tmp.name,
                             complexity="standard", workflow="gate-review", work_item="missing")
      self.assertEqual(decision["action"], "replan")
      self.assertEqual(spawn.call_count, 1)

  def test_explicit_cli_operation_restricts_fixed_target(self) -> None:
    role, _ = cli.resolve_ask_target("codex", self.cfg, caller_host="claude", task="Write fixture",
                                     workflow="auto", files=[], permissions="auto", operation="write")
    self.assertEqual(role, "codex-builder")
    with patch("service.start") as launch, patch.dict(os.environ), contextlib.redirect_stderr(io.StringIO()):
      code = cli.main(["ask", "codex-build", "Inspect", "--operation", "read", "--cwd", self.tmp.name],
                      delegate.dispatch, delegate.tool_list)
    self.assertNotEqual(code, 0)
    launch.assert_not_called()

  def test_progress_output_does_not_expand_readonly_authorization(self) -> None:
    with patch("service.subprocess.Popen") as launch:
      with self.assertRaisesRegex(ValueError, "writable worktree"):
        service.run("s", "codex-reviewer", "auto", "auto", "Read", "Evidence", "Check", self.tmp.name,
                    progress_file="progress.json")
      with self.assertRaisesRegex(ValueError, "stay inside"):
        service.run("s", "codex-builder", "auto", "auto", "Write", "Evidence", "Check", self.tmp.name,
                    progress_file="../progress.json")
      launch.assert_not_called()

  def test_scoped_advisor_only_probed_for_readonly_pilot_workflows(self) -> None:
    cfg = st.config()
    cfg["providers"]["antigravity"]["enabled"] = True
    for provider in ("company", "official"):
      cfg["providers"][provider].update(api_key_env="FIXTURE_KEY",base_url="https://fixture.invalid")
    cfg["agents"]["agy-advisor"].update(enabled=True, automatic=True, automatic_workflows=["copy-ux", "dual-plan"])
    st.write("config.json", cfg)
    service.validate_config(cfg)
    self.assertTrue(service.automatic_allowed(cfg["agents"]["agy-advisor"], "copy-ux", "read-only"))
    self.assertFalse(service.automatic_allowed(cfg["agents"]["agy-advisor"], "copy-ux", "worktree"))
    service.control("s","on",agents=["agy-advisor"])
    with patch("service.catalog") as catalog:
      optimizer.plan("s", workflow="gate-review", operation="read")
      optimizer.plan("s", workflow="copy-ux", operation="write", permissions="workspace-write")
      catalog.assert_not_called()
    with patch("service.catalog", return_value={"models": ["gemini-4-carbon-medium"], "efforts": ["medium"],
                                                  "launch_available": True}):
      Path(self.tmp.name, "copy.txt").write_text("fixture copy")
      result = optimizer.plan("s", workflow="copy-ux", operation="read", complexity="standard",
                              cwd=self.tmp.name, required_files=["copy.txt"])
    self.assertEqual((result["provider"], result["model"]), ("antigravity", "gemini-4-carbon-medium"))
    self.assertEqual(optimizer.tier("gemini-4-hydrogen-medium"), 0)
    with patch("service.catalog") as catalog:
      with self.assertRaisesRegex(ValueError, "workflow/workspace scope"):
        service.run("s", "agy-advisor", "auto", "auto", "Review", "Evidence", "Fixture", self.tmp.name,
                    workflow="gate-review")
      catalog.assert_not_called()

  def test_implicit_workflow_routes_the_same_through_cli_mcp_and_plan(self) -> None:
    cfg = st.config()
    cfg["providers"]["antigravity"]["enabled"] = True
    cfg["agents"]["agy-advisor"].update(enabled=True, automatic=True, automatic_workflows=["copy-ux", "dual-plan"])
    st.write("config.json", cfg)
    service.control("s", "on", agents=["agy-advisor", "codex-reviewer"])
    Path(self.tmp.name, "copy.md").write_text("fixture")
    profile = {"kind":"documentation", "scope":"bounded", "risk":"medium", "uncertainty":"low", "validation":"inspection"}
    task = "Evaluate the microcopy and UX wording in this guide."
    def catalog(name: str, **kwargs) -> dict:
      return self.codex if name == "codex" else {"models":["gemini-4-carbon-medium"], "efforts":["medium"]}
    with patch("service.catalog", side_effect=catalog), patch("service.subprocess.Popen", return_value=Mock(pid=os.getpid())), \
         patch.dict(os.environ), contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
      planned = service.plan_task("s", work_item="planned", task_hint=task, task_profile=profile,
                                  cwd=self.tmp.name, required_files=["copy.md"])
      self.assertEqual(planned["workflow"], "copy-ux")
      mcp = delegate.dispatch("delegate_run", {"session_id":"s", "task":task, "acceptance":"Check copy",
        "rationale":"Read only", "cwd":self.tmp.name, "agent":"auto", "model":"auto", "effort":"auto",
        "work_item":"mcp-copy", "required_files":["copy.md"], "task_profile":profile})
      code = cli.main(["ask", "auto", task, "--work-item","cli-copy","--cwd", self.tmp.name, "--host","claude",
                       "--session-id","s", "--task-profile",json.dumps(profile), "--files","copy.md","--background"],
                      delegate.dispatch, delegate.tool_list)
      self.assertEqual(code, 0)
      other = st.job(st.session("s")["jobs"][-1])
    for j in (mcp, other):
      self.assertEqual((j["workflow"], j["agent"], j["route_origin"]), ("copy-ux", "agy-advisor", "cross_backend_plan"))
      self.assertEqual(j["selection"]["providers_compared"], planned["route_comparison"]["providers_compared"])
    with patch("service.catalog") as lookup, self.assertRaisesRegex(ValueError, "blind_context=True"):
      service.run("s","auto","auto","auto","Architecture second opinion","check","Read",self.tmp.name,
                  context="My draft plan goes here",task_profile={**profile,"kind":"architecture"})
    lookup.assert_not_called()

  def test_worker_history_can_inform_plan_when_parent_meter_is_missing(self) -> None:
    service.control("s", "on", agents=["codex-reviewer"])
    history = {"fixture": {"category": "review", "complexity": "standard", "parent_share": None,
               "rows": [{"agent": "codex-reviewer", "model": "gpt-6.1-sol", "effort": "high",
                         "tokens": 10000, "accepted": True, "quality_known": True}] * 3}}
    st.write("optimization-samples.json", history)
    result = optimizer.plan("s", workflow="gate-review", complexity="standard", category="review",
                            requested_model="gpt-6.1-sol")
    self.assertEqual(result["estimate_source"], "observed worker + estimated handoff")
    self.assertEqual(result["observations"]["cost_samples"], 0)
    self.assertIsNone(result["observations"]["mean_parent_share"])
