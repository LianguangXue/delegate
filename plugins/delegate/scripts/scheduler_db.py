"""Transactional lifecycle metadata. Prompts, transcripts and credentials stay outside SQL."""

from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
import functools
import os
import re
import sqlite3
import subprocess
import time


@functools.lru_cache(maxsize=8)
def local_disk(directory: str) -> None:
  fs = subprocess.check_output(["findmnt", "-n", "-o", "FSTYPE", "-T", directory], text=True, timeout=5).strip()
  if fs not in {"ext4", "ext3", "xfs", "btrfs", "zfs", "f2fs", "overlay"}:
    raise ValueError("SQLite requires a local disk; use PostgreSQL for a shared/network filesystem")


class Ledger:
  def __init__(self, cfg: dict[str, Any], *, initialize: bool = False):
    self.pg = cfg["engine"] == "postgres"
    if self.pg:
      import psycopg
      from psycopg.rows import dict_row

      service = cfg["pg_service"]
      if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", service):
        raise ValueError("Use a libpq service name; keep credentials in the service file")
      self.conn = psycopg.connect(
        service=service,
        connect_timeout=5,
        options="-c client_encoding=UTF8 -c lock_timeout=3000 -c statement_timeout=8000",
        autocommit=True,
        row_factory=dict_row,
      )
    else:
      p = Path(cfg["database"])
      if (
        not p.is_absolute()
        or p.is_symlink()
        or p.parent.stat().st_uid != os.getuid()
        or p.parent.stat().st_mode & 0o077
      ):
        raise ValueError("SQLite requires an absolute file in a private, user-owned directory")
      local_disk(str(p.parent.resolve()))
      if initialize and not p.exists():
        os.close(os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
      if p.stat().st_uid != os.getuid() or p.stat().st_mode & 0o077:
        raise ValueError("SQLite database permissions must be private")
      self.conn = sqlite3.connect(p.as_uri() + "?mode=rw", uri=True, isolation_level=None, timeout=5)
      self.conn.row_factory = sqlite3.Row
    try:
      if initialize:
        if not self.pg:
          self.query("PRAGMA journal_mode=WAL")
        with self.transaction():
          self.query(
            "CREATE TABLE IF NOT EXISTS delegate_store (singleton INTEGER PRIMARY KEY, identity TEXT NOT NULL)"
          )
          self.query("INSERT INTO delegate_store VALUES (1,?) ON CONFLICT DO NOTHING", (cfg["identity"],))
          self.check(cfg)
          self.query("""CREATE TABLE IF NOT EXISTS delegate_shadow (
            node TEXT PRIMARY KEY, at DOUBLE PRECISION NOT NULL, slots TEXT NOT NULL)""")
          self.query("""CREATE TABLE IF NOT EXISTS delegate_attempt (
            id TEXT PRIMARY KEY, logical_id TEXT NOT NULL, seq INTEGER NOT NULL, sid TEXT NOT NULL, request_key TEXT,
            node TEXT NOT NULL, provider TEXT NOT NULL, state TEXT NOT NULL, fence INTEGER NOT NULL DEFAULT 0,
            created DOUBLE PRECISION NOT NULL, claimed DOUBLE PRECISION NOT NULL DEFAULT 0,
            lease_until DOUBLE PRECISION NOT NULL DEFAULT 0, finished DOUBLE PRECISION NOT NULL DEFAULT 0,
            UNIQUE(logical_id,seq), UNIQUE(sid,request_key))""")
          self.query("CREATE INDEX IF NOT EXISTS delegate_ready ON delegate_attempt(node,state,created)")
          self.query("CREATE INDEX IF NOT EXISTS delegate_sessions ON delegate_attempt(sid,claimed)")
          self.query("CREATE INDEX IF NOT EXISTS delegate_retention ON delegate_attempt(state,finished)")
          self.query("""CREATE TABLE IF NOT EXISTS delegate_event (
            id TEXT NOT NULL, fence INTEGER NOT NULL, state TEXT NOT NULL, at DOUBLE PRECISION NOT NULL,
            PRIMARY KEY(id,fence,state))""")
      self.check(cfg)
    except BaseException:
      self.close()
      raise

  def close(self) -> None:
    self.conn.close()

  def query(self, sql: str, args: tuple = ()):
    return self.conn.execute(sql.replace("?", "%s") if self.pg else sql, args)

  def check(self, cfg: dict) -> None:
    row = self.query("SELECT identity FROM delegate_store WHERE singleton=1").fetchone()
    if not row or row["identity"] != cfg["identity"]:
      raise ValueError("Scheduler database belongs to a different state store")

  @contextmanager
  def transaction(self) -> Iterator[None]:
    self.query("BEGIN" if self.pg else "BEGIN IMMEDIATE")
    try:
      yield
      self.query("COMMIT")
    except BaseException:
      self.query("ROLLBACK")
      raise

  def event(self, jid: str, fence: int, state: str) -> None:
    self.query(
      "INSERT INTO delegate_event VALUES (?,?,?,?) ON CONFLICT DO NOTHING", (jid, fence, state, time.time())
    )

  def register(self, job: dict) -> None:
    meta = job["schedule"]
    self.query(
      """INSERT INTO delegate_attempt(id,logical_id,seq,sid,request_key,node,provider,state,created)
      VALUES (?,?,?,?,?,?,?,'waiting',?) ON CONFLICT DO NOTHING""",
      (
        job["id"],
        meta["logical_id"],
        meta["attempt"],
        job["session_id"],
        job.get("request_id"),
        meta["node"],
        job["provider_name"],
        job["created_at"],
      ),
    )
    row = self.query("SELECT * FROM delegate_attempt WHERE id=?", (job["id"],)).fetchone()
    self.verify(row, job)
    self.event(job["id"], 0, "waiting")

  @staticmethod
  def verify(row, job: dict) -> None:
    meta = job["schedule"]
    actual = (
      job["id"],
      meta["logical_id"],
      meta["attempt"],
      job["session_id"],
      job.get("request_id"),
      meta["node"],
      job["provider_name"],
    )
    if row is None or actual != tuple(
      row[k] for k in ("id", "logical_id", "seq", "sid", "request_key", "node", "provider")
    ):
      raise ValueError("SQL and shared attempt identity disagree; stop before inference")

  def queue_sample(self, node: str) -> list[str]:
    rows = self.query(
      """SELECT a.id FROM delegate_attempt a WHERE a.node=? AND a.state='waiting'
      ORDER BY COALESCE((SELECT MAX(b.claimed) FROM delegate_attempt b WHERE b.sid=a.sid),0),a.created,a.id LIMIT 32""",
      (node,),
    )
    return [r["id"] for r in rows]

  def next(self, node: str, excluded: list[str]):
    skip = (" AND a.provider NOT IN (" + ",".join("?" for _ in excluded) + ")") if excluded else ""
    # Least recently served session first; FIFO within a session.
    sql = (
      """SELECT a.* FROM delegate_attempt a WHERE a.node=? AND a.state='waiting'"""
      + skip
      + """
      ORDER BY COALESCE((SELECT MAX(b.claimed) FROM delegate_attempt b WHERE b.sid=a.sid),0),a.created,a.id LIMIT 1"""
    )
    row = self.query(sql + (" FOR UPDATE OF a SKIP LOCKED" if self.pg else ""), (node, *excluded)).fetchone()
    return dict(row) if row else None

  def transition(self, row: dict, state: str, *, claim: bool = False, finished: float = 0) -> int:
    fence = row["fence"] + int(claim)
    now = time.time()
    changed = self.query(
      """UPDATE delegate_attempt SET state=?,fence=?,claimed=?,lease_until=?,finished=?
      WHERE id=? AND fence=? AND state=?""",
      (
        state,
        fence,
        now if claim else row["claimed"],
        now + 45 if state in {"launching", "running"} else 0,
        finished or row["finished"],
        row["id"],
        row["fence"],
        row["state"],
      ),
    )
    if changed.rowcount != 1:
      raise ValueError("Superseded dispatcher lease")
    self.event(row["id"], fence, state)
    return fence
