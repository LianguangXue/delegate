"""The native-chat repair sweep is indexed, bounded and safe across host boundaries."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/delegate/scripts"))
import history_repair as repair
import storage as st


class RepairTests(unittest.TestCase):
  def setUp(self):
    directory = tempfile.TemporaryDirectory()
    self.addCleanup(directory.cleanup)
    env = patch.dict(os.environ, DELEGATE_STATE_DIR=directory.name)
    env.start()
    self.addCleanup(env.stop)
    st.write("task-index.json", ["t"])
    st.write("task-t.json", {"id":"t", "session_id":"s", "jobs":["one","two","three"]})
    for jid in ["one","two","three"]:
      st.write("job-"+jid+".json", {"id":jid,"task_id":"t","session_id":"s","status":"completed",
        "thread_id":jid,"provider":{"kind":"codex"},"execution_host":repair.lifecycle.execution_host()})

  def test_dry_run_and_resume_cursor_do_not_skip_older_jobs(self):
    with patch.object(repair.thread_cleanup, "archive", return_value={"status":"archived"}) as archive:
      preview = repair.repair(limit=2)
      self.assertEqual(preview["candidates"], ["three"])
      archive.assert_not_called()
      st.update_job("two", status="running")
      second = repair.repair(apply=True, cursor=preview["next"], limit=3)
      self.assertEqual(second["archived"], ["one"])
      self.assertIsNone(second["next"])
      archive.assert_called_once_with("one")

  def test_active_successor_is_deferred_even_in_preview(self):
    st.update_job("two", status="running", thread_id="one")
    st.write("active.json", ["two"])
    result = repair.repair(["one"])
    self.assertFalse(result["candidates"])
    self.assertIn("another attempt", result["deferred"][0]["reason"])

  def test_rejected_runtime_foreign_host_and_mismatched_parent_are_preserved(self):
    st.update_job("three", execution_host={"node":"other"})
    st.update_job("two", phase="runtime-preflight")
    st.update_job("one", session_id="elsewhere")
    with patch.object(repair.thread_cleanup,"archive") as archive:
      result = repair.repair(apply=True)
      self.assertEqual([r["id"] for r in result["deferred"]], ["three"])
      archive.assert_not_called()
