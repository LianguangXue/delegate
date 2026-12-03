"""Exercise real AM CLI with separate logical parent sessions in a private fixture."""
from pathlib import Path
from unittest.mock import patch
import json
import os
import unittest

import test_handoff as fixtures
import delegate
import exchange
import hosts
import storage as st


@unittest.skipUnless(fixtures.AM.is_file(),"AM integration needs a sibling AM checkout")
class PeerExchangeTests(unittest.TestCase):
  setUp = fixtures.HandoffTests.setUp
  tearDown = fixtures.HandoffTests.tearDown

  def test_existing_parent_reply_and_claude_hook_notify_once(self):
    def call(sid,action,payload):
      result=delegate.dispatch("delegate_exchange",dict(session_id=sid,action=action,payload=payload,am_root=str(self.root)))
      self.assertTrue(result["ok"],result)
      self.assertFalse(result["inference_started"])
      return result
    with patch.dict(os.environ,{"DELEGATE_CALLER_HOST":"codex","CODEX_THREAD_ID":"native-test"}):
      sid=hosts.connect()["session_id"]
      offered=call(sid,"offer",{"project":"fixture","subject":"replay review","host":"dsh","native_session_id":"wrong"})
      self.assertEqual(offered["result"]["host"],"codex")
      self.assertEqual(offered["result"]["native_session_id"],"native-test")
      foreign=hosts.connect("different")["session_id"]
      with self.assertRaisesRegex(ValueError,"own logical"):
        call(foreign,"withdraw",{})
    with patch.dict(os.environ,{"DELEGATE_CALLER_HOST":"claude","CLAUDE_SESSION_ID":"s"}):
      found=call("s","discover",{"project":"fixture","query":"replay"})
      self.assertEqual(found["result"]["peers"][0]["target_session"],sid)
      call("s","configure",{"task_id":"task","enabled":True})
      sent=call("s","consult",{"task_id":"task","project":"fixture","target_session":sid,"question":"Which result?"})
      rid=sent["result"]["id"]
      self.assertEqual(sent["wait_stdin"],{"session_id":"s"})
    with patch.dict(os.environ,{"DELEGATE_CALLER_HOST":"codex","CODEX_THREAD_ID":"native-test"}):
      event=exchange.pending_notice(sid,st.session(sid))
      self.assertEqual(event["kind"],"question")
      self.assertNotIn("Which result?",json.dumps(event))
      req=delegate.dispatch(event["next_call"]["name"],event["next_call"]["arguments"])
      self.assertEqual(req["result"]["question"],"Which result?")
      call(sid,"reply",{"id":rid,"reply":"See replay manifest"})
    st.save_session("s",{**st.session("fresh-fixture"),**st.session("s"),"jobs":[],"pending_jobs":[]})
    with patch.dict(os.environ,{"DELEGATE_CALLER_HOST":"claude","CLAUDE_SESSION_ID":"s"}):
      for event in ("SubagentStop","StopFailure"):
        delegate.hook({"session_id":"s","agent_id":"child","hook_event_name":event})
      note=delegate.hook({"session_id":"s","hook_event_name":"SessionStart"})
      self.assertIn(rid,json.dumps(note))
      self.assertNotIn("See replay manifest",json.dumps(note))
      self.assertIsNone(exchange.pending_notice("s",st.session("s")))
      reply=delegate.dispatch(sent["read_call"]["name"],sent["read_call"]["arguments"])
      self.assertEqual(reply["result"]["reply"],"See replay manifest")
    self.assertEqual(st.session(sid)["jobs"],[])

  def test_inactive_sessions_do_not_start_am_and_spaces_in_wait_paths_are_quoted(self):
    with patch("exchange.subprocess.run") as run:
      self.assertIsNone(exchange.pending_notice("empty",{}))
      run.assert_not_called()
    import shlex
    root=self.base/"other work"/".agents"
    root.mkdir(parents=True);(root/"config.json").write_text("{}")
    with patch.dict(os.environ,{"DELEGATE_CALLER_HOST":"claude","CLAUDE_SESSION_ID":"s","AM_ROOT":str(self.root)}):
      result=exchange.exchange("s","offer",{"project":"p","subject":"docs"},str(root))
      self.assertTrue(result["ok"],result)
      self.assertEqual(shlex.split(result["wait_command"])[1:3],["--root",str(root)])
      file=self.base/"evidence.txt";file.write_text("checked")
      self.assertTrue(exchange.exchange("s","publish",{"id":"doc","project":"p","task_id":"task",
        "summary":"docs","evidence":"fixture","files":[str(file)]})["ok"])
      self.assertEqual(exchange.exchange("s","get",{"project":"p","id":"doc"})["result"]["artifacts"][0]["id"],"doc")
