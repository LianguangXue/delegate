"""Explicit lifecycle administration for the user's own scheduler."""

import argparse
import json
import time

import scheduler
from scheduler_db import Ledger
import storage as st


def main(argv: list[str]) -> int:
  parser = argparse.ArgumentParser(prog="delegate-agent scheduler")
  commands = parser.add_subparsers(dest="action", required=True)
  init = commands.add_parser("init", help="Create a dedicated database and enter shadow mode")
  db = init.add_mutually_exclusive_group(required=True)
  db.add_argument("--sqlite", metavar="LOCAL_DB")
  db.add_argument("--postgres-service", metavar="LIBPQ_SERVICE")
  init.add_argument("--node", action="append")
  init.add_argument("--host-limit", type=int, default=10)
  init.add_argument("--provider-limits", type=json.loads, default={})
  init.add_argument("--days", type=int, nargs=3, default=[7, 30, 90])
  init.add_argument("--am-root", action="append", default=[])
  commands.add_parser("serve")
  commands.add_parser("status")
  commands.add_parser("reconcile")
  limits = commands.add_parser("limits")
  limits.add_argument("--host-limit", type=int, required=True)
  limits.add_argument("--provider-limits", type=json.loads, required=True)
  mode = commands.add_parser("mode")
  mode.add_argument("mode", choices=["shadow", "active", "drain"])
  gc = commands.add_parser("gc")
  gc.add_argument("--apply", action="store_true")
  auto = commands.add_parser("automatic-gc")
  auto.add_argument("setting", choices=["on", "off"])
  opts = parser.parse_args(argv)
  if opts.action == "init":
    result = scheduler.initialize(
      "sqlite" if opts.sqlite else "postgres",
      opts.sqlite or opts.postgres_service,
      opts.node or [scheduler.local_node()],
      opts.host_limit,
      opts.provider_limits,
      opts.days,
      opts.am_root,
    )
  elif opts.action == "serve":
    scheduler.serve()
    return 0
  elif opts.action == "limits":
    if (
      opts.host_limit < 1
      or not isinstance(opts.provider_limits, dict)
      or any(
        k not in st.config()["providers"] or type(v) is not int or v < 1 for k, v in opts.provider_limits.items()
      )
    ):
      raise ValueError("Specify positive limits for configured providers")
    with st.locked():
      cfg = scheduler.config()
      if not cfg:
        raise ValueError("Scheduler not initialized")
      cfg.update(host_limit=opts.host_limit, provider_limits=opts.provider_limits)
      st.write("scheduler-config.json", cfg)
    result = cfg
  elif opts.action == "mode":
    result = scheduler.settings(mode=opts.mode)
  elif opts.action == "automatic-gc":
    result = scheduler.settings(automatic_gc=opts.setting == "on")
  else:
    cfg = scheduler.config()
    if not cfg:
      raise ValueError("Scheduler not initialized")
    if cfg["engine"] == "sqlite" and scheduler.local_node() not in cfg["nodes"]:
      raise ValueError("Run SQLite administration on its owner host")
    db = Ledger(cfg)
    try:
      if opts.action == "reconcile":
        import service

        scheduler.ingest(db, cfg)
        service.sweep_active()
        scheduler.reconcile_claims(db)
        result = scheduler.audit(db, cfg)
      elif opts.action == "gc":
        import retention

        result = retention.collect(db, cfg, apply=opts.apply)
      else:
        counts = {
          row["state"]: row["n"]
          for row in db.query("SELECT state, COUNT(*) AS n FROM delegate_attempt GROUP BY state")
        }
        result = {
          "settings": cfg,
          "audit": scheduler.audit(db, cfg),
          "shadow_samples": [dict(r) for r in db.query("SELECT node,at,slots FROM delegate_shadow ORDER BY node")],
          "attempts": counts,
          "last_gc": st.read("scheduler-gc-" + st.key(scheduler.local_node()) + ".json"),
          "shared_outbox": len(st.read("scheduler-inbox.json", [])),
          "expired_leases": [
            dict(r)
            for r in db.query(
              "SELECT id,node,state FROM delegate_attempt WHERE state IN ('launching','running','recovery') AND lease_until<=? ORDER BY claimed LIMIT 32",
              (time.time(),),
            )
          ],
          "quarantined": st.read("scheduler-quarantine.json", {}),
          "active_slots": len(st.read("active.json", [])),
          "executors": [st.read("scheduler-heartbeat-" + st.key(n) + ".json") for n in cfg["nodes"]],
        }
    finally:
      db.close()
  print(json.dumps(result, ensure_ascii=False))
  return 0
