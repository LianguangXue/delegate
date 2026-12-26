"""Shared subscription preferences. All decisions use already observed provider windows."""
from datetime import datetime
import math
import os
import time

import storage as st

FILE = "quota-preference.json"
POOLS = ("codex", "claude", "agy-gemini", "agy-third-party")
BASES = ("balanced", "shadow", "surplus")


def current(now: float | None = None) -> dict:
  """Return the effective preference without rewriting expired overrides."""
  now = time.time() if now is None else now
  fallback = {"mode":"balanced", "base":"balanced", "revision":0, "error":"invalid preference metadata"}
  try:
    doc = st.read(FILE, {})
  except (OSError, ValueError):
    return fallback
  if not isinstance(doc, dict) or doc.get("base","shadow") not in BASES or type(doc.get("revision",0)) is not int:
    return fallback
  base = doc.get("base","shadow")
  result = {"base":base, "mode":base, "revision":doc.get("revision",0)}
  override = doc.get("override")
  if override is None:
    return result
  if (not isinstance(override, dict) or override.get("mode") not in ("prefer","preserve")
      or override.get("pool") not in POOLS or not _number(override.get("expires_at"))
      or not _number(override.get("floor")) or not 0 <= override["floor"] < 100):
    return fallback
  if override["expires_at"] > now:
    result.update({k:override[k] for k in ("mode","pool","expires_at","floor")})
    if override.get("expiry_source") in ("expected_reset","provider_reset","duration"):
      result["expiry_source"] = override["expiry_source"]
  return result


def configure(mode: str, pool: str | None, hours: float | None, floor: float | None, *,
              until_reset: bool = False, expected_reset: str | None = None) -> dict:
  """Replace one global override atomically. Workers cannot write routing policy."""
  if expected_reset is not None and (mode != "prefer" or hours is not None or until_reset):
    raise ValueError("--expected-reset requires prefer without --hours or --until-reset")
  if until_reset and (mode not in ("prefer", "preserve") or hours is not None):
    raise ValueError("--until-reset requires a temporary preference without --hours")
  if mode == "status" and not pool and hours is None and floor is None:
    return current()
  if os.environ.get("DELEGATE_WORKER"):
    raise ValueError("Workers cannot change quota preferences")
  if mode in ("prefer", "preserve"):
    hours = 48 if hours is None else hours
    floor = 20 if floor is None else floor
    if pool not in POOLS or not 0 < hours <= 720 or not 0 <= floor < 100:
      raise ValueError("Choose a subscription pool, 0 < hours <= 720, and 0 <= floor < 100")
  elif mode not in (*BASES, "clear") or pool or hours is not None or floor is not None:
    raise ValueError("Only prefer/preserve accept a pool, hours and floor")
  reset_at = None
  if expected_reset is not None:
    moment = datetime.fromisoformat(expected_reset)
    if moment.tzinfo is None:
      raise ValueError("Expected reset requires an explicit time zone, e.g. 2027-01-02T09:00:00+08:00")
    reset_at = moment.timestamp()
  if until_reset:
    import service
    provider = "antigravity" if pool.startswith("agy-") else pool
    model = "gemini-" if pool == "agy-gemini" else "claude-"
    sample = service.quota(provider, refresh=True)
    reset_at = signal(provider, model, sample, time.time()).get("reset_at")
    if not reset_at:
      raise ValueError("No fresh long-window reset available. Specify --hours instead.")
  with st.locked():
    doc = st.read(FILE, {})
    if current().get("error") or not isinstance(doc.get("history", []), list):
      raise ValueError("Invalid quota preference file; inspect before replacing")
    stamp = time.time()
    doc["revision"] = doc.get("revision", 0) + 1
    doc["base"] = mode if mode in BASES else doc.get("base", "shadow")
    doc.pop("override", None)
    if mode in ("prefer", "preserve"):
      expiry = reset_at if reset_at is not None else stamp + hours * 3600
      if not stamp < expiry <= stamp + 720 * 3600:
        raise ValueError("Expiry must be in the next 720 hours")
      source = "expected_reset" if expected_reset is not None else "provider_reset" if until_reset else "duration"
      doc["override"] = {"mode":mode, "pool":pool, "expires_at":expiry, "floor":floor, "expiry_source":source}
    event = {"revision": doc["revision"], "at": stamp, "mode": mode, **doc.get("override", {})}
    doc["history"] = (doc.get("history", []) + [event])[-32:]
    st.write(FILE, doc)
    return current(stamp)


def _number(value: object) -> bool:
  return type(value) in (int, float) and math.isfinite(value)


def signal(kind: str, model: str, sample: dict, now: float) -> dict:
  """Use the tightest headroom for eligibility and only long windows for surplus."""
  if not isinstance(sample, dict) or not isinstance(sample.get("data"), dict):
    return {}
  data = sample["data"]
  pool = kind
  windows = []
  if kind == "antigravity":
    if model.startswith("gemini-"):
      pool, prefix = "agy-gemini", "gemini-"
    elif model.startswith(("claude-", "gpt-")):
      pool, prefix = "agy-third-party", "3p-"
    else:
      return {}
    if not isinstance(data.get("windows"), dict):
      return {"pool":pool}
    for key, row in data["windows"].items():
      if not isinstance(key, str) or not isinstance(row, dict):
        return {"pool":pool}
      if key.startswith(prefix):
        windows.append((row.get("remaining_percent"), row.get("reset_time"), 10080 if key.endswith("weekly") else 300))
  elif kind in ("codex", "claude"):
    codex = kind == "codex"
    source = (data.get("rateLimits") or {}) if codex else data
    if not isinstance(source, dict) or source.get("rateLimitReachedType") or source.get("spendControlReached"):
      return {"pool":pool}
    for key in (("primary", "secondary") if codex else ("five_hour", "seven_day", "spend_limit")):
      row = source.get(key)
      if row is None:
        continue
      if not isinstance(row, dict):
        return {"pool":pool}
      used = row.get("usedPercent" if codex else "used_percentage")
      minutes = row.get("windowDurationMins") if codex else {"five_hour":300, "seven_day":10080}.get(key)
      windows.append((100 - used if _number(used) else None, row.get("resetsAt" if codex else "resets_at"), minutes))
  else:
    return {}
  result = {"pool":pool}
  observed = sample.get("observed_at")
  ttl = sample.get("ttl_seconds", 300)
  if (sample.get("status") != "known" or not _number(observed) or not _number(ttl)
      or not 0 <= now - observed <= min(300, ttl)
      or not windows or data.get("ordinaryUsageAllowed") is False):
    return result
  remaining = []
  scores = []
  for left, reset, minutes in windows:
    if not _number(left) or not 0 <= left <= 100:
      return result
    remaining.append(left)
    if isinstance(reset, str):
      try:
        stamp = datetime.fromisoformat(reset.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
          return result
        reset = stamp.timestamp()
      except (ValueError, OverflowError, OSError):
        return result
    if reset is None:
      continue
    if not _number(reset) or reset <= now:
      return result
    if _number(minutes) and minutes >= 10080:
      if reset - now > minutes * 60:
        return result
      scores.append((left - 100 * (reset - now) / (minutes * 60), reset))
  result.update(headroom=min(remaining), observed_at=observed)
  if scores:
    delta, reset = min(scores)
    result.update(surplus=round(delta, 2), reset_at=reset)
  return result


def prefer(candidates: list[dict], winner: dict, settings: dict, rank) -> tuple[dict, dict]:
  """Rerank comparable workers only. Keep the normal inline decision and capability tier."""
  mode = settings["mode"]
  note = {**settings, "baseline":winner.get("provider","main"), "applied":False}
  if mode == "balanced" or winner["action"] != "delegate":
    return winner, note
  peers = [c for c in candidates if c["action"] == "delegate" and c["capability_tier"] == winner["capability_tier"]]
  target = settings.get("pool")
  def metric(c):
    return c["quota"].get("subscription", {})
  if mode == "preserve":
    if metric(winner).get("pool") != target:
      return winner, note
    pool = [c for c in peers if metric(c).get("pool") != target and c.get("funding") == "subscription"]
  elif mode == "prefer":
    pool = [c for c in peers if metric(c).get("pool") == target
            and metric(c).get("headroom", 0) > settings["floor"]]
  else:
    # Ten-point bands damp small fluctuations. Five-hour windows only constrain eligibility.
    pool = [c for c in peers if metric(c).get("headroom", 0) > 20 and metric(c).get("surplus", 0) >= 10]
    if pool:
      best = max(metric(c)["surplus"] // 10 for c in pool)
      pool = [c for c in pool if metric(c)["surplus"] // 10 == best]
  if not pool:
    note["reason"] = "no eligible preference within cost and quota limits"
    return winner, note
  suggested = min(pool, key=rank)
  note.update(suggested=suggested["provider"], evidence=metric(suggested),
              applied=mode != "shadow" and suggested is not winner)
  return (winner if mode == "shadow" else suggested), note
