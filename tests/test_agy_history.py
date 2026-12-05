"""Recoverable AGY history cleanup under the native presence lock."""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
import fcntl
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/delegate/scripts"))
import agy_history as history
import storage as st


class AgyHistoryTests(unittest.TestCase):
  def setUp(self):
    tmp = tempfile.TemporaryDirectory()
    self.addCleanup(tmp.cleanup)
    env = patch.dict(os.environ, {"HOME":tmp.name, "DELEGATE_STATE_DIR":tmp.name + "/state"})
    env.start()
    self.addCleanup(env.stop)
    self.root = history.default_root()
    for name in ["presence", "annotations", "conversations"]:
      (self.root / name).mkdir(mode=0o700, parents=True, exist_ok=True)
    self.tid = str(uuid.uuid4())
    self.disk = self.root / "conversations" / (self.tid + ".db")
    self.disk.write_bytes(b"original")
    self.wal = Path(str(self.disk) + "-wal")
    self.wal.write_bytes(b"wal")
    self.timestamp = time.time() - 30
    iso = datetime.fromtimestamp(self.timestamp, timezone.utc).isoformat(sep=" ")
    with closing(sqlite3.connect(self.root / "conversation_summaries.db")) as c:
      c.execute("create table conversation_summaries (conversation_id text, status text,not_fully_idle int,last_user_input_time text)")
      c.execute("insert into conversation_summaries values(?,?,?,?)", (self.tid, "CASCADE_RUN_STATUS_IDLE", 0, iso))
      c.commit()
    self.transcript = self.root / "brain" / self.tid / ".system_generated/logs/transcript.jsonl"
    self.transcript.parent.mkdir(parents=True)
    self.row = {"type":"user_input", "step_index":0, "created_at":iso, "content":"You are a delegated worker.\nTASK\nmy task"}
    self.transcript.write_text(json.dumps(self.row)+"\n")
    self.job = {"id":"jfixture","provider":{"kind":"antigravity"},"thread_id":self.tid,"session_id":"s",
                "status":"completed","task":"my task","execution_started_at":self.timestamp-1,"finished_at":self.timestamp+1}
    st.write("job-jfixture.json",self.job)
    (st.root() / "output-jfixture.json").write_text(json.dumps({"conversation_id":self.tid}))
    st.save_session("s",{"jobs":["jfixture"]})

  def test_archive_and_native_wake_preserve_exact_database(self):
    result=history.archive("jfixture")
    self.assertEqual(result["status"],"archived")
    self.assertFalse(self.disk.exists())
    self.assertFalse(self.wal.exists())
    self.assertTrue(self.transcript.is_file())
    self.assertEqual((self.root/"annotations"/(self.tid+".pbtxt")).read_bytes(),b"archived: true\n")
    self.assertFalse(history.needs_archive(st.job("jfixture")))
    self.assertEqual(history.archive("jfixture")["status"],"archived")
    with self.assertRaises(ValueError):
      history.restore({**self.job,"session_id":"foreign","resume_job":"jfixture"},self.tid)
    history.restore({**self.job,"id":"jnext","resume_job":"jfixture"},self.tid)
    self.assertEqual((self.disk.read_bytes(),self.wal.read_bytes()),(b"original",b"wal"))

  def test_crash_between_moves_restarts_and_provider_recreation_preserved(self):
    move=history._move
    def interrupt(source,target,expected):
      if source==self.wal:raise OSError("interrupted")
      return move(source,target,expected)
    with patch.object(history,"_move",side_effect=interrupt), self.assertRaises(OSError):
      history.archive("jfixture")
    self.assertFalse(self.disk.exists())
    self.assertTrue(self.wal.exists())
    self.assertEqual(history.archive("jfixture")["status"],"archived")
    self.disk.write_bytes(b"new native conversation")
    self.assertTrue(history.needs_archive(st.job("jfixture")))
    with self.assertRaisesRegex(ValueError,"source changed"):
      history.archive("jfixture")
    self.assertEqual(self.disk.read_bytes(),b"new native conversation")

  def test_native_presence_other_owners_and_foreign_transcripts_protected(self):
    with (self.root/"presence"/(self.tid+".lock")).open("wb") as lock:
      fcntl.flock(lock,fcntl.LOCK_EX)
      with self.assertRaises(BlockingIOError):
        history.archive("jfixture")
    self.transcript.write_text(json.dumps({**self.row,"content":"human main conversation"}))
    with self.assertRaisesRegex(ValueError,"prove"):
      history.archive("jfixture")
    self.assertTrue(self.disk.is_file())
    self.transcript.write_text(json.dumps(self.row))
    st.update_job("jfixture",resume_job="foreign")
    with self.assertRaisesRegex(ValueError,"prove"):
      history.archive("jfixture")
    st.update_job("jfixture",resume_job=None)
    with closing(sqlite3.connect(self.root/"conversation_summaries.db")) as c:
      c.execute("update conversation_summaries set last_user_input_time=?", (datetime.now(timezone.utc).isoformat(),))
      c.commit()
    with self.assertRaisesRegex(ValueError,"used after"):
      history.archive("jfixture")
    self.assertTrue(self.disk.is_file())

  def test_exact_launch_marker_recovers_missing_stdout_id_only(self):
    self.transcript.write_text(json.dumps({**self.row,"content":"<USER_REQUEST>\n[delegate-job jfixture]\npacket"}))
    st.update_job("jfixture",thread_id=None,agy_history_origin={"root":str(self.root),"started_at":self.timestamp-1})
    self.assertEqual(history.archive("jfixture")["thread_id"],self.tid)

  def test_truncated_projection_requires_full_first_native_packet_and_same_trajectory(self):
    job={**self.job,"acceptance":"exact acceptance","context":"exact context"}
    st.update_job("jfixture",acceptance=job["acceptance"],context=job["context"])
    self.row.update(content="<USER_REQUEST>\nRUNTIME: worker\n<truncated 123 bytes>\nend",truncated_fields=["content"])
    self.transcript.write_text(json.dumps(self.row))
    self.disk.unlink()
    self.wal.unlink()
    payload=b"You are a delegated worker.\n\nTASK\nmy task\n\nACCEPTANCE\nexact acceptance\n\nCONTEXT\nexact context"
    with closing(sqlite3.connect(self.disk)) as c:
      c.execute("create table trajectory_meta(cascade_id text)")
      c.execute("create table steps(idx integer primary key,step_type integer,step_format integer,step_payload blob)")
      c.execute("insert into trajectory_meta values(?)",(self.tid,))
      c.execute("insert into steps values(0,14,0,?)",(payload,))
      c.commit()
      self.assertTrue(history._matches(self.root,self.tid,job))
      for field in ("task","acceptance","context"):
        self.assertFalse(history._matches(self.root,self.tid,{**job,field:"another value"}))
      c.execute("update steps set idx=1")
      c.commit()
      self.assertFalse(history._matches(self.root,self.tid,job))
      c.execute("update steps set idx=0,step_type=0")
      c.commit()
      self.assertFalse(history._matches(self.root,self.tid,job))
      c.execute("update steps set step_type=14")
      c.execute("update trajectory_meta set cascade_id='foreign'")
      c.commit()
      self.assertFalse(history._matches(self.root,self.tid,job))
      c.execute("update trajectory_meta set cascade_id=?",(self.tid,))
      c.commit()
    self.assertEqual(history.archive("jfixture")["status"],"archived")

  def test_wrong_native_receipt_or_symlink_and_parent_ids_do_not_move(self):
    (st.root()/"output-jfixture.json").write_text(json.dumps({"conversation_id":str(uuid.uuid4())}))
    with self.assertRaisesRegex(ValueError,"prove"):
      history.archive("jfixture")
    (st.root()/"output-jfixture.json").write_text(json.dumps({"conversation_id":self.tid}))
    st.update_job("jfixture",session_id=self.tid)
    with self.assertRaisesRegex(ValueError,"parent AGY"):
      history.archive("jfixture")
    st.update_job("jfixture",session_id="s")
    self.disk.rename(self.root/"foreign.db")
    self.disk.symlink_to(self.root/"foreign.db")
    with self.assertRaisesRegex(ValueError,"Symlink"):
      history.archive("jfixture")
    self.assertTrue(self.disk.is_symlink())
    self.assertEqual((self.root/"foreign.db").read_bytes(),b"original")

  def test_retention_only_expires_verified_private_payload(self):
    import retention
    report = history.archive("jfixture")
    path = Path(report["archive_path"]) / self.disk.name
    held = retention.retire_history(st.job("jfixture"), {}, {str(path)}, True, time.time())
    self.assertTrue(held)
    self.assertTrue(path.exists())
    self.assertEqual(retention.retire_history(st.job("jfixture"), {}, set(), False, time.time()), "")
    self.assertTrue(path.exists())
    self.assertEqual(retention.retire_history(st.job("jfixture"), {}, set(), True, time.time()), "")
    self.assertFalse(path.exists())
    self.assertTrue(self.transcript.is_file())

  def test_keep_user_annotation(self):
    path=self.root/"annotations"/(self.tid+".pbtxt")
    path.write_text("pinned: true\n")
    with self.assertRaisesRegex(ValueError,"user annotations"):
      history.archive("jfixture")
    self.assertEqual(path.read_text(),"pinned: true\n")
    self.assertTrue(self.disk.exists())
