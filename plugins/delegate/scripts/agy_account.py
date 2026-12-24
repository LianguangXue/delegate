"""Resolve an AGY launch through the local Switch Bridge without copying login material."""
from pathlib import Path
import hashlib
import json
import os
import re
import stat
import subprocess
import sys


def validate(selector: str) -> None:
  if not isinstance(selector, str) or not re.fullmatch(r"cli|extension|alias:[a-zA-Z0-9][a-zA-Z0-9_-]{0,39}", selector):
    raise ValueError("agy_account must be cli, extension or alias:NAME")


def bridge_profile(selector: str) -> dict:
  """Invoke the installed Bridge's identity checks in an isolated interpreter."""
  directory = Path.home() / "cc-switch"
  try:
    for path in (directory, directory / "cc_switch.py", directory / "antigravity_profiles.py"):
      info = path.lstat()
      if info.st_uid != os.getuid() or info.st_mode & 0o022 or stat.S_ISLNK(info.st_mode):
        raise ValueError("Untrusted Switch Bridge installation")
    result = subprocess.run([sys.executable, "-I", "-B", "-S", str(Path(__file__).resolve()), selector],
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
  except (OSError, subprocess.SubprocessError) as exc:
    raise ValueError("AGY account resolution requires the local Switch Bridge at ~/cc-switch") from exc
  if result.returncode:
    raise ValueError("AGY account unavailable or identity mismatch; verify the extension and CLI in claude-switch antigravity-list")
  return json.loads(result.stdout)


def resolve(provider: dict) -> dict:
  selector = provider.get("agy_account", "cli")
  validate(selector)
  if selector == "cli":
    return {}
  return bridge_profile(selector)


def check(job: dict, profile: dict) -> None:
  if (job.get("agy_account_id") or None) != profile.get("id"):
    raise ValueError("AGY account changed since submission; no automatic account switch. Replan explicitly.")


def environment(profile: dict) -> dict:
  if not profile:
    return {k: v for k, v in os.environ.items() if not k.startswith("ORCA_")}
  # Bridge selects which process variables may pass through. Do not serialize their values.
  env = {k: os.environ[k] for k in profile["inherit"] if k in os.environ and not k.startswith("ORCA_")}
  env.update(profile["paths"])
  return env


def history_root(profile: dict) -> Path:
  home = Path(profile["paths"]["GEMINI_HOME"]) if profile else Path.home() / ".gemini"
  return (home / "antigravity-cli").resolve()


def _bridge_main(selector: str) -> None:
  validate(selector)
  sys.path.insert(0, str(Path.home() / "cc-switch"))
  import antigravity_profiles as bridge
  from cc_switch import Manager

  manager = Manager()
  if selector == "extension":
    alias, who = bridge.extension_login(manager, bridge.state(manager))
    if not alias or not who:
      raise ValueError("No linked extension")
  else:
    alias, who = selector.removeprefix("alias:"), None
  name, profile = bridge.checked_cli_profile(manager, alias)
  if name != alias or (who and who["principal"] != profile["principal"]):
    raise ValueError("Extension identity mismatch")
  env = bridge.profile_env(profile)
  paths = {k: env[k] for k in ("HOME", "GEMINI_HOME", "BROWSER", "XDG_CONFIG_HOME", "XDG_DATA_HOME",
                               "XDG_CACHE_HOME", "XDG_STATE_HOME") if k in env}
  binary = bridge.binary(profile["binary"])
  binding = [name, profile["principal"], paths["HOME"], paths["GEMINI_HOME"], binary]
  print(json.dumps({"alias": name, "id": hashlib.sha256(json.dumps(binding).encode()).hexdigest(),
                    "paths": paths, "binary": binary, "inherit": sorted(set(env) - set(paths))}))


if __name__ == "__main__":
  _bridge_main(sys.argv[1])
