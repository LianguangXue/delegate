"""Tests and negative controls for Orca cross-provider handoff, adoption, and Codex TOML install."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import tomllib
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
SCRIPTS = REPO / "plugins" / "delegate" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import accounting
import agy_account
import completion
import delegate
import delivery
import gc_store
import handoff
import hosts
import result_delivery
import retention
import service
import storage as st
import worker


def _load_install_hosts():
  spec = importlib.util.spec_from_file_location("install_hosts_mod", REPO / "scripts" / "install-hosts.py")
  assert spec is not None and spec.loader is not None
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


INSTALL_HOSTS = _load_install_hosts()


class OrcaHandoffTests(unittest.TestCase):
  """Verify lease-fenced cross-provider adoption and strict non-Orca isolation."""

  def _setup_am(self, root: Path, task_id: str, *, epoch: int = 1, token: str = "tok-secret-1",
                expired: bool = False) -> Path:
    am = root / ".agents"
    for sub in ("tasks", "leases", "integrations/delegate/" + task_id):
      (am / sub).mkdir(parents=True, exist_ok=True)
    (am / "config.json").write_text(json.dumps({"project": "test", "lease_minutes": 45, "brief_tokens": 800}))
    (am / "tasks" / f"{task_id}.json").write_text(json.dumps({
      "id": task_id,
      "kind": "orca-bot",
      "status": "claimed",
      "owner": "codex",
      "lease_epoch": epoch,
      "claim_token_sha256": hashlib.sha256(token.encode()).hexdigest() if token else "",
    }))
    exp = datetime.now(timezone.utc) + (timedelta(minutes=-5) if expired else timedelta(minutes=30))
    (am / "leases" / f"{task_id}.json").write_text(json.dumps({
      "agent": "codex",
      "session": "sess-b",
      "expires": exp.isoformat(),
      "lease_epoch": epoch,
    }))
    return am

  def _seed_job(self, session_id: str, job_id: str, *, task_id: str = "t1", work_item: str = "w1",
                status: str = "completed", result: str = "Report body\nLine 2\n") -> dict:
    job = {
      "id": job_id,
      "session_id": session_id,
      "task_id": task_id,
      "work_item": work_item,
      "agent": "codex-reviewer",
      "provider_name": "codex",
      "provider": {"kind": "codex"},
      "model": "gpt-6.2-sol",
      "effort": "high",
      "status": status,
      "review": "pending",
      "result": result,
      "completion_mode": "wait",
      "messages": [],
      "created_at": 1000.0,
    }
    st.write(f"job-{job_id}.json", job)
    state = st.session(session_id)
    if job_id not in state["jobs"]:
      state["jobs"].append(job_id)
    st.save_session(session_id, state)
    return job

  def test_view_record_refused_by_storage_write(self) -> None:
    """Negative control: st.write must refuse persisting caller-scoped _view copies."""
    with tempfile.TemporaryDirectory() as td:
      with patch.dict(os.environ, {"DELEGATE_STATE_DIR": td}):
        with self.assertRaises(ValueError):
          st.write("job-jview1.json", {"id": "jview1", "_view": True})

  def test_worker_env_strips_orca_vars(self) -> None:
    """Negative control: delegated workers never inherit ORCA_* env vars."""
    fake_env = {
      "PATH": os.environ.get("PATH", "/usr/bin"),
      "HOME": str(Path.home()),
      "ORCA_AGENT_SESSION_ID": "orca-secret-sid",
      "ORCA_USER_DATA": "/tmp/fake-orca",
      "ORCA_STRUCTURED_SESSION": "1",
    }
    with tempfile.TemporaryDirectory() as td:
      with patch.dict(os.environ, {**fake_env, "DELEGATE_STATE_DIR": td}, clear=True):
        _, c_env = worker.claude_command({
          "id": "j1",
          "provider": {"kind": "claude", "command": "claude"},
          "model": "claude-sonnet-5-6",
          "effort": "high",
          "permissions": "read-only",
          "cwd": td,
        })
        for k in c_env:
          self.assertFalse(k.startswith("ORCA_"), f"Leaked {k} into Claude worker env")
        import workspaces
        for env in (st.worker_environment(), workspaces.git_environment()):
          self.assertFalse(any(key.startswith("ORCA_") for key in env))
        self.assertIn("ORCA_AGENT_SESSION_ID", os.environ)
        a_env = agy_account.environment({})
        for k in a_env:
          self.assertFalse(k.startswith("ORCA_"), f"Leaked {k} into AGY worker env")

  def test_orca_scope_parameters_fail_closed_in_both_orders(self):
    with tempfile.TemporaryDirectory() as td, patch.dict(os.environ, {"DELEGATE_STATE_DIR":td}):
      root = self._setup_am(Path(td),"bot")
      args = dict(am_root=str(root), am_task_id="bot")
      for action in ("orca-bind","adopt"):
        with self.assertRaisesRegex(ValueError, "scope"):
          handoff.link("origin",action=action,**args,delegate_task_id="t1",work_item="wanted")
      self.assertNotIn("orca_binding", st.session("origin"))
      handoff.link("origin", action="orca-bind", **args)
      st.write("task-t1.json", {"session_id":"origin","id":"t1"})
      with self.assertRaisesRegex(ValueError, "binding"):
        handoff.link("origin", action="bind", delegate_task_id="t1", **args)

  def test_adopter_view_excludes_origin_delivery_and_stale_evidence(self):
    job = {"id":"j","session_id":"origin","result":"answer","collected_at":123,
           "result_delivery":{"complete":True},"collection_source":"original","wait_count":4}
    view = handoff.job_view_for_caller(job,"new")
    self.assertIsNone(view.get("collected_at"))
    self.assertNotIn("collection_source",view)
    self.assertFalse(view.get("wait_count"))
    job["adopted_collections"] = {"new":{"sha256":hashlib.sha256(b"answer").hexdigest(),
        "ranges":[[0,6]],"complete":True,"collected_at":456,"collection_source":"page"}}
    self.assertEqual(handoff.job_view_for_caller(job,"new")["collected_at"],456)
    job["result"]="changed"
    self.assertIsNone(handoff.job_view_for_caller(job,"new").get("collected_at"))
    self.assertEqual(job["collected_at"],123)

  def test_cross_provider_adopt_positive_and_negative_controls(self) -> None:
    """End-to-end Claude -> Codex adoption with lease fencing, per-caller delivery, and negative controls."""
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      state_dir = root / "state"
      state_dir.mkdir()
      task_id = "bot-ops-0123456789"
      am = self._setup_am(root, task_id, epoch=1, token="tok-epoch-1")

      with patch.dict(os.environ, {"DELEGATE_STATE_DIR": str(state_dir), "DELEGATE_MCP_HOT_RELOAD": "0"}):
        s_claude = "claude-orig-1"
        s_codex = "codex-new-2"
        st.save_session(s_claude, {**st.session(s_claude), "host_kind": "claude"})
        st.save_session(s_codex, {**st.session(s_codex), "host_kind": "codex"})

        # Origin binds via dedicated orca-bind (does NOT touch am_binding!)
        b_res = handoff.link(s_claude, action="orca-bind", am_task_id=task_id, am_root=str(am))
        self.assertTrue(b_res["linked"])
        self.assertNotIn("am_binding", st.session(s_claude))

        # Origin creates a real ledger for jdone1 + a separate active job jrun1, then "dies" without collecting
        ledger = accounting.task_tool(s_claude, "begin", label="test-origin")
        self._seed_job(s_claude, "jdone1", task_id=ledger["id"], status="completed", result="## Delegate summary\nAll good.\n")
        with st.locked():
          t = st.read("task-" + ledger["id"] + ".json")
          t["jobs"] = ["jdone1"]
          st.write("task-" + ledger["id"] + ".json", t)
        accounting.task_tool(s_claude, "finish", task_id=ledger["id"], verdict="accepted", evidence="closed")
        self._seed_job(s_claude, "jrun1", task_id="t_open_run", status="running", result="")

        # NC1: Adopting with wrong or empty claim_token MUST fail
        with self.assertRaises(ValueError):
          handoff.link(s_codex, action="adopt", am_task_id=task_id, am_root=str(am), claim_token="")
        with self.assertRaises(ValueError):
          handoff.link(s_codex, action="adopt", am_task_id=task_id, am_root=str(am), claim_token="wrong-token")

        # NC4: DELEGATE_WORKER=1 cannot orca-bind or adopt
        with patch.dict(os.environ, {"DELEGATE_WORKER": "1"}):
          with self.assertRaises(ValueError):
            handoff.link(s_codex, action="adopt", am_task_id=task_id, am_root=str(am), claim_token="tok-epoch-1")

        # Positive: S_codex adopts with valid claim_token
        ad = handoff.link(s_codex, action="adopt", am_task_id=task_id, am_root=str(am), claim_token="tok-epoch-1")
        self.assertEqual(set(ad["adopted_jobs"]), {"jdone1", "jrun1"})
        self.assertEqual(ad["active_jobs"], ["jrun1"])
        self.assertEqual(ad["uncollected_jobs"], ["jdone1"])

        # S_codex lists adopted jobs with boolean adopted + am_task_id (NEVER leaking raw origin_session_id)
        listed = service.jobs(s_codex, "list")
        by_id = {row["id"]: row for row in listed}
        self.assertTrue(by_id["jdone1"]["adopted"])
        self.assertEqual(by_id["jdone1"]["am_task_id"], task_id)
        self.assertNotIn("adopted_from", by_id["jdone1"])

        # S_codex reads status & watch (watch must NOT mutate origin completion_mode!)
        st_res = service.jobs(s_codex, "status", "jdone1")
        self.assertEqual(st_res["session_id"], s_codex)
        service.jobs(s_codex, "watch", "jrun1")
        self.assertEqual(st.job("jrun1")["completion_mode"], "wait")
        with patch("service.reconcile", return_value=st.job("jrun1")):
          service.jobs(s_codex, "result", "jrun1", wait_seconds=1)
        self.assertNotIn("wait_count", st.job("jrun1"))

        # S_codex collects result -> origin collected_at & parent_communication MUST stay untouched (Stop hook + B4 safe!)
        res_out = service.jobs(s_codex, "result", "jdone1", result_view="page", result_offset=0)
        self.assertTrue(res_out["result_delivery_complete"])
        self.assertEqual(res_out["session_id"], s_codex)
        raw_done = st.job("jdone1")
        self.assertEqual(raw_done["session_id"], s_claude)
        self.assertNotIn("collected_at", raw_done)
        self.assertTrue(raw_done["adopted_collections"][s_codex]["complete"])
        delivery.record_reply("jdone1", 128, True, caller_session_id=s_codex)
        deliv_doc = st.read("delivery-jdone1.json", {}) or {}
        self.assertEqual(deliv_doc.get("parent_communication"), None)
        self.assertIn(s_codex, deliv_doc.get("adopted_communication", {}))

        # Advisory #2: completion.wait uses result_delivery.proof(view) -> False after full collection, True before
        with patch.object(hosts, "check", return_value=None):
          w_done = completion.wait({"session_id": s_codex, "job_id": "jdone1", "background": False})
          self.assertFalse(w_done["needs_result"])
          w_orig = completion.wait({"session_id": s_claude, "job_id": "jdone1", "background": False})
          self.assertTrue(w_orig["needs_result"])

        # Negative control (B3): adopter registering a background waiter on a notify job MUST NOT flip origin defers_stop
        with st.locked():
          jr = st.job("jrun1")
          jr["completion_mode"] = "notify"
          st.write("job-jrun1.json", jr)
        with patch.object(completion, "parent_mode", return_value="interactive"):
          wtok = completion.register("jrun1", "host-background", session_id=s_codex)
          try:
            self.assertFalse(completion.defers_stop(st.job("jrun1")))
            self.assertFalse(completion.describe(st.job("jrun1"))["watcher_active"])
            adopter_desc = completion.describe(handoff.job_view_for_caller(st.job("jrun1"), s_codex))
            self.assertTrue(adopter_desc["watcher_active"])
            self.assertFalse(adopter_desc["stop_may_defer"])
          finally:
            completion.close("jrun1", wtok)

        # Negative control (B2 + R2): adopter calling status on an orphaned job MUST NEVER call reconcile(..., reap=True)
        self._seed_job(s_claude, "jorph1", status="orphaned", result="")
        handoff.link(s_codex, action="adopt", am_task_id=task_id, am_root=str(am), claim_token="tok-epoch-1")
        real_reconcile = service.reconcile
        reap_calls: list[bool] = []
        def _spy_reconcile(jid: str, *, reap: bool = False):
          reap_calls.append(reap)
          return real_reconcile(jid, reap=reap)
        with patch.object(service, "reconcile", side_effect=_spy_reconcile):
          service.jobs(s_codex, "status", "jorph1")
        self.assertNotIn(True, reap_calls)

        # R2: adopted extend/runtime returns caller session_id & attributes traffic to adopted_communication
        self._seed_job(s_claude, "jext1", status="running", result="")
        with st.locked():
          jext = st.job("jext1")
          jext.update(runtime_control_version=1, timeout_seconds=300, execution_started_at=time.time() - 10)
          st.write("job-jext1.json", jext)
        handoff.link(s_codex, action="adopt", am_task_id=task_id, am_root=str(am), claim_token="tok-epoch-1")
        ext_resp = service.jobs(s_codex, "extend", "jext1", extend_seconds=60)
        self.assertEqual(ext_resp["session_id"], s_codex)
        delivery.record_tool_reply("delegate_job", ext_resp, json.dumps(ext_resp))
        ext_deliv = st.read("delivery-jext1.json", {}) or {}
        self.assertIsNone(ext_deliv.get("parent_communication"))
        self.assertIn(s_codex, ext_deliv.get("adopted_communication", {}))

        # R2: waiting_capacity -> queued admission race during adopter cancel does not re-enter context manager
        self._seed_job(s_claude, "jwait1", status="scheduled", result="")
        with st.locked():
          jw = st.job("jwait1")
          jw["phase"] = "waiting_capacity"
          st.write("job-jwait1.json", jw)
        handoff.link(s_codex, action="adopt", am_task_id=task_id, am_root=str(am), claim_token="tok-epoch-1")
        orig_locked = st.locked
        flipped = {"done": False}
        def _race_locked():
          if not flipped["done"]:
            flipped["done"] = True
            with orig_locked():
              jw_cur = st.job("jwait1")
              jw_cur.update(status="queued", phase="running")
              st.write("job-jwait1.json", jw_cur)
          return orig_locked()
        with patch.object(st, "locked", side_effect=_race_locked):
          c_resp = service.jobs(s_codex, "cancel", "jwait1")
        self.assertEqual(c_resp["session_id"], s_codex)
        self.assertTrue(st.job("jwait1").get("cancel_requested"))

        # R2: expected_am_root mismatch fences re-adoption root-swap under lock
        self.assertTrue(handoff.verify_live_adopt_epoch(s_codex, st.job("jdone1"), expected_am_root=am))
        self.assertFalse(handoff.verify_live_adopt_epoch(s_codex, st.job("jdone1"), expected_am_root=root / "other-am"))

        # S_codex verifies jdone1 while holding live epoch -> receipt uses S_codex, job record keeps S_claude
        ver = service.jobs(s_codex, "verify", "jdone1", verdict="accepted", evidence="checked report")
        self.assertEqual(ver["session_id"], s_codex)
        self.assertEqual(st.job("jdone1")["review"], "accepted")
        self.assertEqual(st.job("jdone1")["session_id"], s_claude)

        # NC5: Adopter CANNOT detach, archive, or retain
        for forbidden in ("detach", "archive", "retain"):
          with self.assertRaises(ValueError):
            service.jobs(s_codex, forbidden, "jdone1", pin=True if forbidden == "retain" else None)

        # Live epoch holder CAN cancel jrun1; once epoch advances, stale adopter CANNOT cancel/extend/tell/verify!
        self._seed_job(s_claude, "jrun2", status="running", result="")
        handoff.link(s_codex, action="adopt", am_task_id=task_id, am_root=str(am), claim_token="tok-epoch-1")
        # Advance epoch on AM (simulating another agent claiming the bot!)
        self._setup_am(root, task_id, epoch=2, token="tok-epoch-2")
        for gated in ("cancel", "extend", "tell"):
          with self.assertRaises(ValueError):
            service.jobs(
              s_codex,
              gated,
              "jrun2",
              message="hi" if gated == "tell" else "",
              extend_seconds=60 if gated == "extend" else None,
            )
        # R2: Stale adopter MUST NOT overwrite origin verdict via verify!
        with self.assertRaises(ValueError):
          service.jobs(s_codex, "verify", "jdone1", verdict="needs-work", evidence="stale overwrite attempt")
        self.assertEqual(st.job("jdone1")["review"], "accepted")

  def test_scoped_binding_does_not_leak_sibling_jobs(self) -> None:
    """Negative control NC3: adopting via a scoped am_binding only exposes jobs in that scope."""
    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      state_dir = root / "state"
      state_dir.mkdir()
      task_id = "bot-scoped-abcdef1234"
      am = self._setup_am(root, task_id, epoch=1, token="tok-sc-1")

      with patch.dict(os.environ, {"DELEGATE_STATE_DIR": str(state_dir)}):
        s_a = "claude-scoped-a"
        s_b = "codex-scoped-b"
        st.save_session(s_a, {**st.session(s_a), "host_kind": "claude"})
        st.save_session(s_b, {**st.session(s_b), "host_kind": "codex"})

        st.write("task-t_allowed.json", {"id": "t_allowed", "session_id": s_a, "status": "open", "jobs": []})
        st.write("task-t_secret.json", {"id": "t_secret", "session_id": s_a, "status": "open", "jobs": []})
        self._seed_job(s_a, "j_allowed", task_id="t_allowed", work_item="w_ok")
        self._seed_job(s_a, "j_secret", task_id="t_secret", work_item="w_other")

        # Bind ONLY t_allowed/w_ok to am task and write snapshot packet into AM
        handoff.link(s_a, action="bind", am_task_id=task_id, am_root=str(am),
                     delegate_task_id="t_allowed", work_item="w_ok")
        pkt_dir = am / "integrations" / "delegate" / task_id
        (pkt_dir / "src1.json").write_text(json.dumps({
          "schema_version": 1, "revision": 1, "source_id": "src1",
          "session_id": s_a, "am_task_id": task_id,
          "jobs": [{"id": "j_allowed", "status": "completed"}, {"id": "j_secret", "status": "completed"}],
        }))

        ad = handoff.link(s_b, action="adopt", am_task_id=task_id, am_root=str(am), claim_token="tok-sc-1")
        self.assertEqual(ad["adopted_jobs"], ["j_allowed"])
        self.assertNotIn("j_secret", ad["adopted_jobs"])
        with self.assertRaises(ValueError):
          service.jobs(s_b, "status", "j_secret")

        # Negative control (B1): adopting must NOT auto-bind adopter's unrelated private jobs!
        self._seed_job(s_b, "j_b_private", status="completed", result="private to B")
        self.assertNotIn("orca_binding", st.session(s_b))
        s_c = "agy-scoped-c"
        st.save_session(s_c, {**st.session(s_c), "host_kind": "antigravity"})
        self._setup_am(root, task_id, epoch=2, token="tok-sc-2")
        ad_c = handoff.link(s_c, action="adopt", am_task_id=task_id, am_root=str(am), claim_token="tok-sc-2")
        self.assertNotIn("j_b_private", ad_c["adopted_jobs"])

        # Negative control (B1): orca-bind MUST be refused on a session that already has scoped am_bindings
        with self.assertRaises(ValueError):
          handoff.link(s_a, action="orca-bind", am_task_id=task_id, am_root=str(am))

  def test_install_hosts_orca_toml_merge_handles_inline_empty_mcp_servers(self) -> None:
    """Negative controls (NC7 + B5): quoted empty inline tables, Unicode paths, non-empty inline refusal, preflight."""
    raw = (
      'model_context_window = 1000000\n'
      '"mcp_servers" = {}\n'
      '\n[projects."/mnt/gpfs/home/ericx/code"]\n'
      'trust_level = "trusted"\n'
    )
    merged = INSTALL_HOSTS._render_codex_delegate_toml(
      raw, Path("/home/u/.local/bin/delegate-agent"), "/home/u/.claude/delegate", "/home/u/🦦-codex", "/home/u/.claude"
    )
    parsed = tomllib.loads(merged)
    self.assertEqual(parsed["model_context_window"], 1000000)
    self.assertEqual(parsed["projects"]["/mnt/gpfs/home/ericx/code"]["trust_level"], "trusted")
    self.assertEqual(parsed["mcp_servers"]["delegate"]["args"], ["host-mcp", "codex"])
    self.assertEqual(parsed["mcp_servers"]["delegate"]["env"]["CODEX_HOME"], "/home/u/🦦-codex")
    # Duplicate install must fail closed
    with self.assertRaises(ValueError):
      INSTALL_HOSTS._render_codex_delegate_toml(
        merged, Path("/home/u/.local/bin/delegate-agent"), "/home/u/.claude/delegate", "/home/u/codex-home", "/home/u/.claude"
      )
    # Non-empty inline mcp_servers table must fail closed
    with self.assertRaises(ValueError):
      INSTALL_HOSTS._render_codex_delegate_toml(
        'mcp_servers = { other = { command = "echo" } }\n',
        Path("/home/u/.local/bin/delegate-agent"), "/home/u/.claude/delegate", "/home/u/codex-home", "/home/u/.claude",
      )
    # R2 Advisory: escaped quoted key, multiline string containing `mcp_servers = {}`, and NaN float
    tricky = (
      'metric = nan\n'
      'instructions = """\n'
      'mcp_servers = {}\n'
      '"""\n'
      '"mcp_server\\u0073" = {}\n'
    )
    tricky_merged = INSTALL_HOSTS._render_codex_delegate_toml(
      tricky, Path("/home/u/.local/bin/delegate-agent"), "/home/u/.claude/delegate", "/home/u/codex-home", "/home/u/.claude"
    )
    tricky_parsed = tomllib.loads(tricky_merged)
    self.assertIn("mcp_servers = {}", tricky_parsed["instructions"])
    self.assertEqual(tricky_parsed["mcp_servers"]["delegate"]["args"], ["host-mcp", "codex"])

    # Preflight: foreign skills/delegate directory fails BEFORE touching config.toml; symlinked config.toml refused
    with tempfile.TemporaryDirectory() as td:
      fake_home = Path(td)
      codex_home = fake_home / ".codex"
      codex_home.mkdir()
      cfg_path = codex_home / "config.toml"
      original_toml = 'model_context_window = 1000000\n'
      cfg_path.write_text(original_toml, encoding="utf-8")
      managed_bin = fake_home / ".local" / "bin" / "delegate-agent"
      managed_bin.parent.mkdir(parents=True)
      managed_bin.write_text("#!/bin/sh\n# managed by delegate host installer\n", encoding="utf-8")
      foreign_skill = codex_home / "skills" / "delegate"
      foreign_skill.mkdir(parents=True)
      (foreign_skill / "marker.txt").write_text("do not overwrite", encoding="utf-8")
      with self.assertRaises(ValueError):
        INSTALL_HOSTS._install_orca_codex(
          REPO,
          fake_home,
          managed_bin,
          str(fake_home / ".claude/delegate"),
          str(codex_home),
          str(fake_home / ".claude"),
        )
      self.assertEqual(cfg_path.read_text(encoding="utf-8"), original_toml)
      # Symlinked config.toml MUST be refused without breaking the symlink
      (foreign_skill / "marker.txt").unlink()
      foreign_skill.rmdir()
      real_cfg = fake_home / "real-config.toml"
      real_cfg.write_text(original_toml, encoding="utf-8")
      cfg_path.unlink()
      cfg_path.symlink_to(real_cfg)
      with self.assertRaises(ValueError):
        INSTALL_HOSTS._install_orca_codex(
          REPO,
          fake_home,
          managed_bin,
          str(fake_home / ".claude/delegate"),
          str(codex_home),
          str(fake_home / ".claude"),
        )
      self.assertTrue(cfg_path.is_symlink())
      self.assertEqual(cfg_path.resolve(), real_cfg.resolve())


if __name__ == "__main__":
  unittest.main()
