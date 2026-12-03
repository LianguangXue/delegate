"""Parent effort, restoration of total-work policy, and uncertainty in route estimates."""
import os
import unittest
from unittest.mock import Mock, patch

import test_routing_policy as fixtures
import advisory
import delegate
import optimizer
import routing_policy as policy
import service
import storage as st


class ParentObjectiveTests(unittest.TestCase):
  setUp = fixtures.RoutingPolicyTests.setUp
  tearDown = fixtures.RoutingPolicyTests.tearDown

  def test_parent_vs_total_changes_the_normal_plan_with_same_provider_allowed(self) -> None:
    cfg = st.config()
    for name in ("company","official"):
      cfg["providers"][name].update(enabled=False, api_key_env="FIXTURE_UNSET_KEY", base_url="https://example.invalid")
    cfg["routing"].pop("objective")  # configuration written by the previous release
    st.write("config.json", cfg)
    service.control("s", "on", agents=["codex-reviewer"], strategy="balanced")
    state = st.session("s")
    state.update(host_kind="codex", parent_provider="codex")
    st.save_session("s", state)
    args = dict(session_id="s", operation="read", complexity="standard", estimated_main_tokens=40000, cwd=self.tmp.name)
    with patch.dict(os.environ, {"DELEGATE_CALLER_HOST": "codex"}), patch("service.subprocess.Popen") as launch:
      first = delegate.dispatch("delegate_plan", args)
      self.assertEqual((first["action"], first["provider"]), ("delegate", "codex"))
      self.assertEqual(first["route_comparison"]["objective"], "parent-work")
      self.assertLess(first["expected_parent_tokens"], 40000)
      self.assertGreater(first["expected_processed_tokens"], 40000)
      self.assertEqual(first["route_comparison"]["alternative"]["action"], "main")
      service.configure("routing", value={"objective":"total-work"})
      total = delegate.dispatch("delegate_plan", args)
      self.assertEqual(total["action"], "main")
      service.configure("routing", value={"objective":"parent-work"})
      service.control("s","off")
      self.assertEqual(delegate.dispatch("delegate_plan", args)["action"],"main")
    launch.assert_not_called()

  def test_advisory_does_not_assign_substantial_work_to_parent_solely_by_specialty(self) -> None:
    for host,workflow in [("codex","backend-module"),("claude","frontend"),("dsh","bulk-cheap"),("codex","browser-research")]:
      with self.subTest(host=host):
        rec = advisory.recommend("Implement an independent stage",caller_host=host,workflow=workflow,estimated_lines=180)
        self.assertEqual(rec["action"],"delegate")
    self.assertEqual(advisory.recommend("Update a label", estimated_lines=3)["action"],"keep_inline")
    self.assertEqual(advisory.recommend("Implement and replay the isolated module", workflow="backend-module",
      estimated_lines=8, task_profile={**fixtures.DAILY, "validation":"replay"})["action"],"delegate")

  def test_unmetered_routes_share_prior_and_no_measured_calls_are_invented(self) -> None:
    empty = {"attempts":0,"accepted":0,"quality_known_attempts":0}
    trusted = {**empty,"attempts":3,"quality_known_attempts":3,"accepted":3,"smoothed_success_rate":.8,
               "parent_samples":3,"mean_matched_parent_share":10000,"parent_call_samples":3,"mean_parent_calls":2}
    def candidate(name: str, observations: dict, cost: int) -> dict:
      return {"action":"delegate","provider":name,"model":name,"quota":{"remaining_percent":50},
              "capability_tier":1,"observations":observations,"expected_processed_tokens":cost}
    a,b = candidate("known",trusted,20000),candidate("cold",empty,60000)
    optimizer.estimate_parent_work([a,b],"project",4000)
    self.assertEqual(a["expected_parent_tokens"],12500)
    self.assertEqual(a["expected_parent_tokens"],b["expected_parent_tokens"])
    self.assertIsNone(b["expected_parent_calls"])
    self.assertIn("pooled",b["parent_estimate_source"])
    self.assertIs(policy.select([a,b],1)[0],a)
    b["expected_parent_calls"] = 1
    self.assertIs(policy.select([a,b],1)[0],b)
    self.assertIs(policy.select([a,b],1,objective="total-work")[0],a)

  def test_fixed_role_uses_matched_host_delivery_calls_and_preserves_model_pin(self) -> None:
    models = ["gpt-6.2-sol", "gpt-6.1-sol"]
    cat = {"models":[{"model":m,"supportedReasoningEfforts":[{"reasoningEffort":"medium"}]} for m in models]}
    def history(host: str, calls: list[int]) -> dict:
      rows = [{"agent":"codex-reviewer","model":m,"effort":"medium","accepted":True,"quality_known":True,
               "model_attempted":True,"tokens":2000,"parent_calls":n} for m,n in zip(models,calls) for _ in range(3)]
      return dict(category="project",complexity="standard",parent_host=host,parent_share=None,rows=rows)
    st.write("optimization-samples.json",{"codex":history("codex",[9,2]),"agy":history("antigravity",[1,100])})
    state=st.session("s")
    state.update(host_kind="codex",parent_provider="codex")
    st.save_session("s",state)
    args=dict(session_id="s",agent="codex-reviewer",model="auto",effort="medium",task="Review one artifact",
              cwd=self.tmp.name,acceptance="Return evidence",complexity="standard",one_shot=True,
              task_profile={**fixtures.DAILY,"kind":"review","validation":"inspection"})
    with patch.dict(os.environ,{"DELEGATE_CALLER_HOST":"codex"}),patch("service.catalog",return_value=cat), \
         patch("service.subprocess.Popen",return_value=Mock(pid=os.getpid())):
      rec=delegate.dispatch("delegate_run",args)
      self.assertEqual((rec["model"],rec["effort"]),("gpt-6.1-sol","medium"))
      self.assertEqual(st.job(rec["id"])["category"],"project")
      pinned=delegate.dispatch("delegate_run",{**args,"model":models[0],"work_item":"pinned"})
      self.assertEqual((pinned["model"],pinned["effort"]),(models[0],"medium"))

  def test_matched_parent_history_never_reuses_another_hosts_parent_tokens(self) -> None:
    prior={"category":"docs","complexity":"simple","parent_share":700,
           "rows":[{"agent":"r","model":"x","effort":"low","tokens":12,"accepted":True}]*3}
    task={"category":"docs","complexity":"simple","parent_host":"dsh"}
    estimate=optimizer.observations(task,"r","x","low",{"legacy":prior})
    self.assertEqual(estimate["parent_samples"],0)
    self.assertIsNone(estimate["mean_matched_parent_share"])
    self.assertEqual(optimizer.observations({**task,"parent_host":"claude"},"r","x","low",{"legacy":prior})["parent_samples"],3)
