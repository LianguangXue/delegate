"""No-inference access to AM artifacts, consultation addresses, and durable mail."""
from pathlib import Path
from typing import Any
import hashlib
import json
import shlex
import shutil
import subprocess
import sys
import time

import hosts
import storage as st


ACTIONS = ("publish", "search", "get", "configure", "ask", "inbox", "reply", "watch", "poll", "ack", "stage",
           "stage-check", "offer", "withdraw", "discover", "consult", "read", "notice-ack", "notices")
PEER_ACTIONS = {"offer", "withdraw", "discover", "consult", "read", "notice-ack", "notices"}


def check_sender(sid: str, host: str, state: dict[str, Any]) -> str | None:
  """Catch accidental use of a peer's address when a native conversation ID is available."""
  hosts.check({"session_id":sid})
  known = hosts.current_native_id(host)
  if known:
    hashed = host + "-" + hashlib.sha256(known.encode()).hexdigest()[:32]
    if sid != hashed and not (host == "claude" and sid == known):
      raise ValueError("Use your own logical session_id; put the other parent's address in target_session")
  return known or state.get("consult_native_id")


def _call(root: str, action: str, data: dict[str, Any], timeout: float = 15) -> dict[str, Any]:
  raw = json.dumps(data, ensure_ascii=False)
  if len(raw.encode()) > 64000:
    raise ValueError("Exchange packet too large")
  proc = subprocess.run(["am", "--root", root, "work", action], input=raw, text=True, capture_output=True, timeout=timeout)
  if proc.returncode:
    raise ValueError(proc.stderr[-2000:] or "am work failed")
  return json.loads(proc.stdout)


def _hook_notice(root: str, sid: str, deadline: float) -> dict[str, Any]:
  """Use the installed AM work helper without starting its full dashboard/CLI interpreter."""
  binary = shutil.which("am")
  if binary:
    helper = Path(binary).resolve().with_name("am_work.py")
    if helper.is_file():
      remaining = deadline - time.monotonic()
      if remaining <= 0:
        return {"status":"waiting"}
      try:
        claimed = subprocess.run([sys.executable, "-I", "-S", str(helper), "--parent-notice", root, sid],
                                 capture_output=True, text=True, timeout=remaining)
        if not claimed.returncode and claimed.stdout.strip():
          event = json.loads(claimed.stdout)
          if isinstance(event, dict) and event.get("status") in {"ready", "waiting"}:
            return event
      except (ValueError, OSError, subprocess.SubprocessError):
        pass
  remaining = deadline - time.monotonic()
  if remaining <= 0:
    return {"status":"waiting"}
  return _call(root, "notices", {"session_id":sid}, timeout=remaining)


def pending_notice(sid: str, state: dict[str, Any]) -> dict[str, Any] | None:
  """Claim one coordinate-only event at a parent safe point, without scanning session history."""
  roots = state.get("consult_roots")
  if not roots:
    return None
  deadline = time.monotonic() + 4
  try:
    check_sender(sid, hosts.caller_host(), state)
  except ValueError:
    return None
  for index, root in enumerate(roots):
    if time.monotonic() >= deadline:
      break
    try:
      if (Path(root) / "work" / ("mail-" + st.key(sid) + ".json")).is_file():
        now = time.monotonic()
        if now >= deadline:
          break
        # Share the remaining budget; a stalled earlier store cannot exhaust later stores' turns.
        event = _hook_notice(root, sid, now + (deadline - now) / (len(roots) - index))
        if event.get("status") == "ready":
          return event
    except (KeyError, ValueError, OSError, subprocess.SubprocessError):
      continue  # Consultation availability cannot interrupt the parent's foreground work.
  return None


def exchange(session_id: str, action: str, payload: dict[str, Any], am_root: str = "") -> dict[str, Any]:
  """Queue or read bounded data. Only the addressed parent decides whether to answer."""
  st.key(session_id)
  if action not in ACTIONS:
    raise ValueError("Unsupported exchange action")
  state = st.session(session_id)
  data = {**payload, "session_id":session_id}
  if action == "read":
    data["explicit_ack"] = True
  host = hosts.caller_host()
  if action in PEER_ACTIONS or action in {"reply", "inbox"}:
    native = check_sender(session_id, host, state)
    if action == "offer":
      data.update(host=host, native_session_id=native or payload.get("native_session_id"))
  if not am_root:
    am_root = subprocess.run(["am","where"], capture_output=True,text=True,check=True,timeout=5).stdout.strip()
  directory = Path(am_root).expanduser()
  directory = (directory if directory.name == ".agents" else directory / ".agents").resolve()
  if not (directory / "config.json").is_file():
    raise ValueError("No AM store at the specified root")
  root = str(directory)
  # A sender may disconnect after AM commits but before the CLI delivers its receipt.
  if action in {"offer", "consult"}:
    with st.locked():
      current = st.session(session_id)
      prior = current.get("consult_roots", [])
      if not prior or prior[-1] != root:
        current["consult_roots"] = [r for r in prior if r != root] + [root]
        st.save_session(session_id, current)
  try:
    if action in {"publish","stage"} and st.read("scheduler-config.json") and isinstance(data.get("files"),list):
      import retention
      retention.register_am_source(root,data["files"])
    result = _call(root, action, data)
  except (OSError, ValueError, subprocess.SubprocessError) as exc:
    return {"ok":False,"error":str(exc)[:2000],"inference_started":False}
  response = {"ok":True,"result":result,"inference_started":False,
              "note":"Queueing spends no model quota. A model answer uses the recipient's configured account."}
  if action in PEER_ACTIONS:
    response["am_root"] = root
  if action == "discover":
    for card in result["artifacts"]:
      card["get_call"] = {"name":"delegate_exchange", "arguments":{
        "session_id":session_id, "am_root":root, "action":"get", "payload":{"project":card["project"], "id":card["id"]}}}
  if action in {"consult", "read", "reply"}:
    response["read_call"] = {"name":"delegate_exchange", "arguments":{
      "session_id":session_id, "am_root":root, "action":"read", "payload":{"id":result["id"]}}}
  if action == "read" and result.get("ack_kind"):
    response["ack_call"] = {"name":"delegate_exchange", "arguments":{
      "session_id":session_id, "am_root":root, "action":"notice-ack",
      "payload":{"id":result["id"], "kind":result["ack_kind"]}}}
    response["receipt"] = "After receiving this content, use ack_call. Replying also settles a question."
  if action == "read" and result["target_session"] == session_id and result["status"] == "queued":
    response["reply_template"] = {"name":"delegate_exchange", "required_payload_fields":["reply"],
      "arguments":{"session_id":session_id, "am_root":root, "action":"reply", "payload":{"id":result["id"]}}}
  if action in {"offer", "consult"}:
    response["wait_command"] = shlex.join(["am","--root",root,"work","notices","--wait","86400"])
    response["wait_stdin"] = {"session_id":session_id}
    response["wait_scope"] = "Optional host background command; returns one event or waiting on timeout. Re-arm as needed."
  return response
