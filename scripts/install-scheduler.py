#!/usr/bin/env python3
"""Install only Delegate's user service. Initialize its database and audit before enabling admission."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


def main() -> None:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--launcher", default=shutil.which("delegate-agent"))
  args = parser.parse_args()
  if not args.launcher:
    parser.error("Install the stable delegate-agent launcher first")
  binary = Path(args.launcher).resolve(strict=True)
  if not os.access(binary, os.X_OK):
    parser.error("Launcher must be executable")
  dest = (
    Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "systemd/user/delegate-scheduler.service"
  )
  marker = "# managed by Delegate durable scheduler"

  def quoted(value):
    if any(c in value for c in "\r\n\0"):
      raise ValueError("Invalid systemd path")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%") + '"'

  env = "".join(
    "Environment=" + quoted(k + "=" + os.environ[k]) + "\n"
    for k in ("HOME", "DELEGATE_STATE_DIR", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "PGSERVICEFILE", "ANTIGRAVITY_APP_DATA_DIR")
    if os.environ.get(k)
  )
  unit = (
    marker
    + "\n[Unit]\nDescription=Delegate durable task supervisor\n\n[Service]\nType=simple\n"
    + env
    + "ExecStart="
    + quoted(str(binary).replace("$", "$$"))
    + " scheduler serve\n"
    "Restart=on-failure\nRestartSec=10\nKillMode=process\nUMask=0077\n\n[Install]\nWantedBy=default.target\n"
  )
  dest.parent.mkdir(parents=True, exist_ok=True)
  if dest.is_symlink() or (dest.exists() and not dest.read_text().startswith(marker)):
    parser.error("An unmanaged service already uses this name")
  if not dest.exists() or dest.read_text() != unit:
    with tempfile.NamedTemporaryFile("w", dir=dest.parent, delete=False) as out:
      out.write(unit)
    os.replace(out.name, dest)
  subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
  subprocess.run(["systemctl", "--user", "enable", "--now", str(dest)], check=True)


if __name__ == "__main__":
  main()
