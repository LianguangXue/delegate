"""Durable lifecycle acceptance with local SQLite and no model inference."""

from pathlib import Path
from unittest.mock import patch
import os
import socket
import select
import subprocess
import tempfile
import time
import unittest

import test_routing_policy as fixtures
import accounting
import lifecycle
import retention
import scheduler
import lifecycle
from scheduler_db import Ledger
import service
import storage as st


class DurableTests(unittest.TestCase):
  def setUp(self):
    fixtures.RoutingPolicyTests.setUp(self)
    self.disk = tempfile.TemporaryDirectory(dir="/var/tmp", prefix="delegate-sql-")
    self.guard_env = patch.dict(os.environ, {"XDG_RUNTIME_DIR": self.disk.name})
    self.guard_env.start()
    self.node = scheduler.local_node()
    self.cfg = scheduler.initialize(
      "sqlite", str(Path(self.disk.name) / "ledger.db"), [self.node], 2, {"codex": 1}, [7, 30, 90]
    )
    self.db = Ledger(self.cfg)
    st.write("scheduler-heartbeat-" + self.node + ".json", {"at": time.time(), "store": self.cfg["identity"]})
    self.cfg = scheduler.settings(mode="active")

  def tearDown(self):
    st.WORKER_FENCE = None
    self.db.close()
    self.guard_env.stop()
    self.disk.cleanup()
    fixtures.RoutingPolicyTests.tearDown(self)

  def run_job(self, item, **kw):
    return service.run(
      **(
        dict(
          session_id="s",
          agent="codex-reviewer",
          model="gpt-6.1-sol",
          effort="high",
          task="Review " + item,
          acceptance="Evidence",
          rationale="Fixture",
          cwd=self.tmp.name,
          work_item=item,
          request_id=item,
          one_shot=True,
          durable=True,
        )
        | kw
      )
    )

  def finish(self, jid, result="Fixture evidence"):
    st.update_job(
      jid, status="completed", finished_at=time.time(), result=result, collected_at=time.time(), review="accepted"
    )
    scheduler.reconcile_claims(self.db)

  def test_wake_and_drain_multiple_slots_in_one_pass(self):
    self.cfg["provider_limits"]["codex"] = 2
    st.write("scheduler-config.json", self.cfg)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as listener:
      listener.bind(scheduler.wake_address(self.cfg))
      listener.setblocking(False)
      jobs = [self.run_job(item) for item in ("first", "second", "third")]
      self.assertEqual(jobs[0]["queue"]["reason"], "awaiting_scheduler")
      self.assertTrue(select.select([listener], [], [], 0)[0])
      scheduler.wait_for_work(listener, 0)
      self.assertFalse(select.select([listener], [], [], 0)[0])
    with patch.object(scheduler, "launch") as launch:
      scheduler.tick(self.db, self.cfg)
      self.assertEqual([c.args[0]["id"] for c in launch.call_args_list], [j["id"] for j in jobs[:2]])
      self.assertEqual(len(st.read("active.json")), 2)
      self.assertEqual(st.job(jobs[2]["id"])["status"], "scheduled")
      scheduler.tick(self.db, self.cfg)
      self.assertEqual(launch.call_count, 2)

  def test_slow_launch_yields_before_claiming_next_slot(self):
    self.cfg["provider_limits"]["codex"] = 2
    st.write("scheduler-config.json", self.cfg)
    self.run_job("first")
    second = self.run_job("second")
    with patch.object(scheduler, "launch") as launch, patch.object(scheduler, "time") as clock:
      clock.time.side_effect = time.time
      clock.monotonic.side_effect = [0, 6]
      self.assertTrue(scheduler.tick(self.db, self.cfg))
      self.assertEqual(launch.call_count, 1)
      self.assertEqual(st.job(second["id"])["status"], "scheduled")

  def test_missing_listener_preserves_pending_submission_and_provider_cap(self):
    first = self.run_job("first")
    second = self.run_job("second")
    with patch.object(scheduler, "launch") as launch:
      scheduler.tick(self.db, self.cfg)
      self.assertEqual(launch.call_count, 1)
      self.assertEqual(launch.call_args.args[0]["id"], first["id"])
      self.assertEqual(st.job(second["id"])["status"], "scheduled")
    st.write("scheduler-heartbeat-" + self.node + ".json", {})
    self.assertEqual(service.summary(st.job(second["id"]))["queue"]["reason"], "heartbeat_stale")

  def test_disconnect_duplicate_claim_restore_and_no_second_worker(self):
    real = subprocess.Popen

    def no_inference(argv, *args, **kw):
      if argv[0] != "git":
        self.fail("submission tried to start a worker or provider")
      return real(argv, *args, **kw)

    with patch("service.subprocess.Popen", side_effect=no_inference):
      job = self.run_job("one")
      self.assertEqual(job["status"], "scheduled")
      self.assertEqual(self.run_job("one")["id"], job["id"])
      self.assertEqual(st.read("active.json", []), [])
      self.assertEqual(lifecycle.reconcile(job["id"])["status"], "scheduled")

    scheduler.ingest(self.db, self.cfg)
    self.db.close()
    self.db = Ledger(self.cfg)
    claimed, ticket = scheduler.claim(self.db, self.cfg)
    self.assertEqual(claimed["id"], job["id"])
    self.assertTrue(scheduler.attach(job["id"], ticket))
    st.WORKER_FENCE = None
    st.write("job-" + job["id"] + ".json", claimed)
    self.assertFalse(scheduler.attach(job["id"], ticket))
    rolled = dict(claimed, status="scheduled", phase="waiting_capacity")
    st.write("job-" + job["id"] + ".json", rolled)
    st.write("active.json", [])
    self.run_job("two")
    scheduler.ingest(self.db, self.cfg)
    scheduler.reconcile_claims(self.db)
    self.assertEqual(
      self.db.query("SELECT state FROM delegate_attempt WHERE id=?", (job["id"],)).fetchone()["state"], "recovery"
    )
    self.assertIsNone(scheduler.claim(self.db, self.cfg))

  def test_db_rollback_cannot_relaunch_an_attached_shared_record(self):
    a = self.run_job("one")
    scheduler.ingest(self.db, self.cfg)
    j, ticket = scheduler.claim(self.db, self.cfg)
    self.assertTrue(scheduler.attach(j["id"], ticket))
    st.WORKER_FENCE = None
    with self.db.transaction():
      self.db.query("UPDATE delegate_attempt SET state='waiting',fence=0 WHERE id=?", (a["id"],))
    st.write("active.json", [])
    self.assertIsNone(scheduler.claim(self.db, self.cfg))
    self.assertEqual(
      self.db.query("SELECT state FROM delegate_attempt WHERE id=?", (a["id"],)).fetchone()["state"], "recovery"
    )

  def test_wake_twice_with_verified_checkpoint_and_preserved_original(self):
    first = self.run_job("original")
    scheduler.ingest(self.db, self.cfg)
    j, t = scheduler.claim(self.db, self.cfg)
    self.finish(j["id"])
    logical = first["logical_task_id"]
    for n in (2, 3):
      key = "revision" + str(n)
      new = self.run_job(
        "original", request_id=key, resume_job=logical, wake_mode="auto", task="Check revision " + str(n)
      )
      self.assertEqual(
        (new["attempt_number"], new["logical_task_id"], new["wake_mode"]), (n, logical, "checkpoint")
      )
      self.assertIn("Fixture evidence", st.job(new["id"])["context"])
      self.assertIsNone(st.job(new["id"])["thread_id"])
      self.assertEqual(
        self.run_job(
          "original", request_id=key, resume_job=logical, wake_mode="auto", task="Check revision " + str(n)
        )["id"],
        new["id"],
      )
      scheduler.ingest(self.db, self.cfg)
      j, _ = scheduler.claim(self.db, self.cfg)
      self.finish(j["id"])
    hist = service.jobs("s", "history", logical)
    self.assertEqual(len(hist["attempts"]), 3)
    self.assertEqual(st.job(first["id"])["result"], "Fixture evidence")
    with self.assertRaisesRegex(ValueError, "permission"):
      self.run_job(
        "original", request_id="expand", resume_job=logical, wake_mode="checkpoint", permissions="full-access"
      )

  def test_explicit_network_cannot_expand_checkpoint_grant(self):
    first=self.run_job("original",network_access=False)
    scheduler.ingest(self.db,self.cfg)
    job,_=scheduler.claim(self.db,self.cfg)
    self.finish(job["id"])
    with self.assertRaisesRegex(ValueError,"network scope"):
      self.run_job("original",resume_job=first["logical_task_id"],request_id="wider",wake_mode="checkpoint",network_access=True)
    resumed=self.run_job("original",resume_job=first["logical_task_id"],request_id="same",wake_mode="checkpoint")
    self.assertIs(st.job(resumed["id"])["execution_environment"]["network_access_requested"],False)

  def test_lost_config_cannot_fall_back_to_paid_direct_run(self):
    (st.root() / "scheduler-config.json").rename(st.root() / "lost-config")
    with (
      patch("service.subprocess.Popen") as launch,
      self.assertRaisesRegex(ValueError, "direct admission is disabled"),
    ):
      self.run_job("lost", durable=None)
    launch.assert_not_called()

  def test_queued_independent_reviews_and_native_wake(self):
    first = self.run_job("blind", blind_context=True)
    second = self.run_job("blind", request_id="blind-b", blind_context=True)
    self.assertNotEqual(first["id"], second["id"])
    self.assertEqual(second["status"], "scheduled")
    scheduler.ingest(self.db, self.cfg)
    j, _ = scheduler.claim(self.db, self.cfg)
    self.finish(j["id"])
    st.update_job(j["id"], thread_id="fixture-thread")
    prior = st.job(j["id"])
    with patch("codex_rpc.CodexRPC") as rpc:
      rpc.return_value.__enter__.return_value.call.return_value = {
        "thread": {"id": "fixture-thread", "threadSource": "claude_delegate"}
      }
      self.assertEqual(scheduler.restore_kind(prior, "native", retention.windows(prior, self.cfg)), "native")
    with patch.dict(os.environ, {"CODEX_HOME": str(st.root() / "different-profile")}), patch("codex_rpc.CodexRPC") as rpc:
      self.assertEqual(scheduler.restore_kind(prior, "auto", retention.windows(prior, self.cfg)), "checkpoint")
      with self.assertRaisesRegex(ValueError, "cannot be verified"):
        scheduler.restore_kind(prior, "native", retention.windows(prior, self.cfg))
      rpc.assert_not_called()
    with self.assertRaisesRegex(ValueError, "cannot be verified"):
      scheduler.restore_kind(prior, "native", {"wake_until": 0})

  def test_persistent_child_is_checked_again_when_actually_claimed(self):
    import persistent_tasks

    loop = {
      "id": "loop-fixture",
      "controller_identity": lifecycle.identity(os.getpid()),
      "task_id": self.task["id"],
      "session_id": "s",
      "pending": {"key": "cycle-1"},
      "cycle": 1,
      "attempt": 1,
      "max_cycles": 3,
      "authorized_agents": ["codex-reviewer"],
      "requested": "run",
      "mode_revision": st.session("s").get("mode_revision", 0),
      "token_budget": 50000,
    }
    st.write("loop-loop-fixture.json", loop)
    with persistent_tasks.launch_binding(loop):
      item = self.run_job("cycle")
    scheduler.ingest(self.db, self.cfg)
    claimed = scheduler.claim(self.db, self.cfg)
    self.assertIsNotNone(claimed)
    job, ticket = claimed
    self.assertEqual(job["id"], item["id"])
    st.write("loop-loop-fixture.json", {**loop, "requested": "pause"})
    self.assertFalse(scheduler.attach(job["id"], ticket))
    self.assertEqual(st.job(job["id"])["status"], "cancelled")

  def test_detached_queue_survives_parent_stop_and_keeps_ledger(self):
    item = self.run_job("later", background=True)
    accounting.hook({"session_id": "s", "hook_event_name": "Stop"})
    self.assertEqual(accounting.load(item["task_id"])["status"], "closed")
    self.assertNotEqual(st.session("s").get("active_task"), item["task_id"])
    scheduler.ingest(self.db, self.cfg)
    job, ticket = scheduler.claim(self.db, self.cfg)
    self.assertEqual(job["id"], item["id"])
    self.assertTrue(scheduler.attach(job["id"], ticket))

  def test_capacity_and_authorization_revocation(self):
    a = self.run_job("one")
    b = self.run_job("two")
    scheduler.ingest(self.db, self.cfg)
    first, _ = scheduler.claim(self.db, self.cfg)
    self.assertEqual(a["id"], first["id"])
    self.assertIsNone(scheduler.claim(self.db, self.cfg))
    service.jobs("s", "cancel", b["id"])
    scheduler.ingest(self.db, self.cfg)
    self.assertEqual(st.job(b["id"])["status"], "cancelled")
    self.finish(a["id"])
    c = self.run_job("three")
    scheduler.ingest(self.db, self.cfg)
    cfg = st.config()
    cfg["agents"]["codex-reviewer"]["enabled"] = False
    st.write("config.json", cfg)
    self.assertIsNone(scheduler.claim(self.db, self.cfg))
    self.assertEqual(st.job(c["id"])["status"], "failed")

  def test_expiry_uncollected_pin_am_reference_tombstone_and_retired_key(self):
    a = self.run_job("one")
    scheduler.ingest(self.db, self.cfg)
    j, _ = scheduler.claim(self.db, self.cfg)
    self.finish(j["id"])
    jid = j["id"]
    task = accounting.load(a["task_id"])
    task["status"] = "closed"
    accounting.save(task)
    now = time.time()
    st.update_job(jid, collected_at=None)
    self.assertTrue(retention.collect(self.db, self.cfg, apply=True, now=now + 8 * retention.DAY)["held"])
    st.update_job(jid, collected_at=now)
    service.jobs("s", "retain", jid, pin=True)
    self.assertTrue(retention.collect(self.db, self.cfg, apply=True, now=now + 9 * retention.DAY)["held"])
    service.jobs("s", "retain", jid, pin=False)
    self.assertTrue(retention.collect(self.db, self.cfg, now=now + 10 * retention.DAY)["candidates"])
    self.assertEqual(st.job(jid)["retention_state"], "hot")
    retention.collect(self.db, self.cfg, apply=True, now=now + 10 * retention.DAY)
    self.assertEqual(st.job(jid)["retention_state"], "archived")
    am = Path(self.tmp.name) / "private" / ".agents"
    (am / "work").mkdir(parents=True)
    (am / "config.json").write_text("{}")
    alias = Path(self.tmp.name) / "alias"
    alias.symlink_to(st.root(), target_is_directory=True)
    import json

    card = am / "work" / "artifact-evidence.json"
    card.write_text(json.dumps({"files": {str(alias / ("job-" + jid + ".json")): "fixture"}}))
    cfg = {**self.cfg, "am_roots": [str(am)]}
    self.assertTrue(retention.collect(self.db, cfg, apply=True, now=now + 31 * retention.DAY)["held"])
    card.unlink()
    retention.collect(self.db, cfg, apply=True, now=now + 32 * retention.DAY)
    self.assertNotIn("result", st.job(jid))
    self.assertEqual(service.jobs("s", "result", jid)["retention_state"], "tombstone")
    retention.collect(self.db, cfg, apply=True, now=now + 91 * retention.DAY)
    self.assertIsNone(st.read("job-" + jid + ".json"))
    with self.assertRaisesRegex(ValueError, "no longer available"):
      self.run_job("one")

  def test_wrong_owner_tree_and_sql_identity_are_never_deleted(self):
    a = self.run_job("a")
    b = self.run_job("b")
    wrong = st.job(a["id"])
    with self.assertRaisesRegex(ValueError, "identity"):
      scheduler.Ledger.verify(
        {
          "id": b["id"],
          "logical_id": "alien",
          "seq": 1,
          "sid": "s",
          "request_key": "b",
          "node": self.node,
          "provider": "codex",
        },
        wrong,
      )
    owned = st.worktree_root() / b["id"]
    owned.mkdir()
    st.update_job(b["id"], worktree=str(owned))
    self.assertIn(
      "different logical",
      retention.clean_tree({**wrong, "worktree": str(owned)}, self.cfg, True, time.time(), set()),
    )
    self.assertTrue(owned.is_dir())

  def test_dirty_worktree_is_preserved(self):
    repo = Path(self.tmp.name) / "repo"
    repo.mkdir()

    def git(*a):
      return subprocess.check_output(["git", "-C", str(repo), *a], stderr=subprocess.DEVNULL, text=True).strip()

    git("init", "-q")
    git(
      "-c",
      "user.name=Fixture",
      "-c",
      "user.email=fixture@invalid",
      "-c",
      "commit.gpgsign=false",
      "commit",
      "--allow-empty",
      "-qm",
      "fixture",
    )
    a = self.run_job("one")
    scheduler.ingest(self.db, self.cfg)
    j, _ = scheduler.claim(self.db, self.cfg)
    path = st.worktree_root() / j["id"]
    git("worktree", "add", "--detach", str(path), "HEAD")
    (path / "uncommitted.txt").write_text("preserve")
    st.update_job(
      j["id"],
      worktree=str(path),
      workspace_setup={
        "created_by_job": True,
        "path": str(path),
        "source_root": str(repo),
        "base_commit": git("rev-parse", "HEAD"),
      },
    )
    self.finish(j["id"])
    task = accounting.load(a["task_id"])
    task["status"] = "closed"
    accounting.save(task)
    now = time.time() + 10 * retention.DAY
    self.assertTrue(retention.collect(self.db, self.cfg, apply=True, now=now)["held"])
    self.assertEqual((path / "uncommitted.txt").read_text(), "preserve")
    (path / "uncommitted.txt").unlink()
    self.assertTrue(retention.collect(self.db, self.cfg, apply=True, now=now + 7200)["candidates"])
    self.assertFalse(path.exists())
