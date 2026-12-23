"""Claude per-model discovery, pins and worker-side observations."""
from pathlib import Path
from unittest.mock import patch
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/delegate/scripts"))
import agy_worker
import optimizer
import result_delivery
import routing_policy as policy
import service
import storage as st
import worker


class ClaudeEffortTests(unittest.TestCase):
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    self.root = Path(tmp.name)
    env = patch.dict(os.environ, DELEGATE_STATE_DIR=tmp.name, CLAUDE_CODE_EFFORT_LEVEL="high")
    env.start()
    self.addCleanup(env.stop)
    self.cfg = st.config()
    self.provider = self.cfg["providers"]["claude"]
    self.role = self.cfg["agents"]["claude-reviewer"]
    self.levels = ["low", "medium", "high", "xhigh", "max"]

  def test_five_levels_survive_discovery_selection_and_command(self):
    cat = service.catalog(agent_name="claude-reviewer")
    for model in policy.CLAUDE_CURRENT.values():
      row = next(row for row in cat["model_details"] if row["id"] == model)
      self.assertEqual(row["effort"]["supported_levels"], self.levels)
      for effort in self.levels:
        pair = optimizer.role_pair(self.role, self.provider, cat, model, effort, "complex", "claude")
        self.assertEqual(pair, (model, effort))
        service.choose(self.role, self.provider, "claude", *pair)
        argv, env = worker.claude_command(dict(role=self.role, provider=self.provider, model=model, effort=effort))
        self.assertEqual(argv[argv.index("--effort")+1], effort)
        self.assertNotIn("CLAUDE_CODE_EFFORT_LEVEL", env)
    self.assertEqual(os.environ["CLAUDE_CODE_EFFORT_LEVEL"], "high")

  def test_limits_and_model_suffixes(self):
    self.role.update(efforts=["low","medium"], models=["claude-sonnet-5-6"])
    st.write("config.json", self.cfg)
    cat = service.catalog(agent_name="claude-reviewer")
    self.assertEqual(cat["models"], self.role["models"])
    self.assertEqual(cat["model_details"][0]["effort"]["supported_levels"], ["low","medium"])
    with self.assertRaisesRegex(ValueError, "low, medium"):
      service.choose(self.role, self.provider, "claude", "claude-sonnet-5-6", "max")
    self.assertEqual(agy_worker.pinned_effort("claude-sonnet-5-5-medium"), "medium")
    self.assertIsNone(agy_worker.pinned_effort("claude-sonnet-5-6"))

  def test_retry_escalates_rejected_work_only_and_caps_auto(self):
    model = "claude-opus-5-6"
    cat = service.catalog("claude")
    def resolve(review, level, requested="auto"):
      previous = dict(model=model, effort=level, status="completed", review=review,
                      inference_state="running", agent="claude-builder")
      return optimizer.role_pair(self.role, self.provider, cat, model, requested, "standard", "claude", previous)[1]
    self.assertEqual(resolve("accepted","high"), "high")
    self.assertEqual(resolve("needs-work","high"), "xhigh")
    self.assertEqual(resolve("needs-work","xhigh"), "xhigh")
    self.assertEqual(resolve("accepted","max"), "xhigh")
    self.assertEqual(resolve("needs-work","high","low"), "low")
    self.assertEqual(policy.claude_effort({"complexity":"complex","profile":{
      "risk":"high","uncertainty":"high","reasoning":"high"}}), "xhigh")

  def test_observed_effort_requires_worker_evidence(self):
    for i, (reported, expected) in enumerate([(None,"unknown"), ("medium","mismatch"), ("xhigh","confirmed")]):
      executable = self.root / "fixture"
      response = json.dumps({"result":"ok","effort":reported})
      executable.write_text("#!/usr/bin/env python3\nprint(" + repr(response) + ")\n")
      executable.chmod(0o700)
      job = dict(id="j"+str(i), session_id="s", role=self.role, provider={**self.provider,"command":str(executable)},
                 cwd=str(self.root), source_cwd=str(self.root), model="claude-opus-5-6", effort="xhigh",
                 status="running", created_at=time.time(), timeout_seconds=30, cancel_requested=False)
      st.write("job-"+job["id"]+".json",job)
      outcome = worker.claude_worker(job, "test")
      self.assertEqual(outcome["effort_observation"]["status"], expected)
      row = st.update_job(job["id"], **outcome)
      brief = result_delivery.deliver_brief(row, "ok")
      self.assertEqual(brief["effort_observation"]["status"], expected)
      exported = result_delivery.artifact("s", job["id"])
      self.assertEqual(exported["effort_observation"]["status"], expected)
