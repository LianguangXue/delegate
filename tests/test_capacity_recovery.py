"""Slot admission under real contention, with disposable worker/session identities."""
from pathlib import Path
from unittest.mock import Mock, patch
import os
import signal
import subprocess
import sys
import time
import unittest

import test_routing_policy as fixtures
import lifecycle
import service
import storage as st


class CapacityTests(unittest.TestCase):
  setUp = fixtures.RoutingPolicyTests.setUp
  tearDown = fixtures.RoutingPolicyTests.tearDown

  def args(self, item):
    return dict(session_id="s", agent="codex-reviewer", model="gpt-6.1-sol", effort="high",
                task="Review "+item, acceptance="Evidence", rationale="Fixture", cwd=self.tmp.name,
                work_item=item, request_id=item)

  def test_capacity_wait_rechecks_and_does_not_collect_or_duplicate(self):
    cfg=st.config();cfg["max_concurrency"]=1;st.write("config.json",cfg)
    with patch("service.subprocess.Popen",return_value=Mock(pid=os.getpid())) as popen:
      first=service.run(**self.args("one"))
      refused=service.run(**self.args("two"),capacity_wait_seconds=0)
      self.assertEqual((refused["action"],refused["dispatch_state"],refused["session_jobs"]),
                       ("wait_capacity","not_created",[first["id"]]))
      with patch("service.time.sleep",side_effect=lambda _:st.update_job(first["id"],status="completed")):
        second=service.run(**self.args("two"),capacity_wait_seconds=20)
      self.assertEqual(st.read("active.json"),[second["id"]])
      self.assertFalse(st.job(first["id"]).get("collected_at"))
      self.assertEqual(service.run(**self.args("two"),capacity_wait_seconds=0)["id"],second["id"])
      self.assertEqual(popen.call_count,2)

  def test_wait_recovers_job_another_submitter_started(self):
    cfg=st.config();cfg["max_concurrency"]=1;st.write("config.json",cfg)
    with patch("service.subprocess.Popen",return_value=Mock(pid=os.getpid())) as launch:
      first=service.run(**self.args("first"))
      def other_submitter(_):
        st.update_job(first["id"],status="completed")
        service.run(**self.args("same"),capacity_wait_seconds=0)
      with patch("service.time.sleep",side_effect=other_submitter):
        replay=service.run(**self.args("same"))
      self.assertEqual(replay["dispatch_state"],"replayed")
      self.assertEqual(launch.call_count,2)

  def test_mcp_reaps_exited_direct_child(self):
    proc = subprocess.Popen(["/bin/true"])
    lifecycle.watch_child(proc)
    deadline = time.monotonic() + 15
    while proc.returncode is None and time.monotonic() < deadline:
      time.sleep(.03)
    self.assertEqual(proc.returncode,0)

  def test_local_orphan_escalation_and_foreign_host(self):
    script="import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print('ready',flush=True);time.sleep(90)"
    with subprocess.Popen([sys.executable,"-c",script],stdout=subprocess.PIPE,text=True,start_new_session=True) as proc:
      try:
        self.assertEqual(proc.stdout.readline().strip(),"ready")
        here=lifecycle.execution_host()
        job=dict(id="jorphan",status="running",created_at=time.time()-100,
                 worker_identity={**lifecycle.identity(os.getpid()),"start":"dead"},
                 backend_identity=lifecycle.identity(proc.pid),execution_host={**here,"node":"other"})
        st.write("job-jorphan.json",job);st.write("active.json",["jorphan","jorphan"])
        self.assertEqual(service.sweep_active(),["jorphan"])
        self.assertEqual(st.job("jorphan")["status"],"running")
        st.update_job("jorphan",execution_host=here)
        service.sweep_active()
        cleanup=st.job("jorphan")["orphan_cleanup"]
        self.assertEqual(cleanup["signal"],"SIGTERM")
        st.update_job("jorphan",orphan_cleanup={**cleanup,"started_at":time.time()-6})
        service.sweep_active()
        self.assertEqual(proc.wait(timeout=5),-signal.SIGKILL)
        self.assertEqual(service.sweep_active(),[])
        self.assertEqual(st.job("jorphan")["status"],"failed")
      finally:
        if proc.poll() is None:proc.kill();proc.wait()
