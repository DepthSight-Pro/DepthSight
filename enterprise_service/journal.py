"""Private resource journal for one Enterprise deployment."""

import json
import sqlite3
import time
from contextlib import closing


class Conflict(ValueError):
    pass


class Journal:
    # Also bound retries to the provider idempotency window.
    retry_seconds = 30
    maximum_age = 240
    maximum_attempts = 3

    def __init__(self, path, deployment):
        self.path = path
        self.deployment = deployment
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute(
                "CREATE TABLE IF NOT EXISTS identity (slot INTEGER PRIMARY KEY, name TEXT NOT NULL)"
            )
            db.execute("INSERT OR IGNORE INTO identity VALUES (1, ?)", (deployment,))
            if db.execute("SELECT name FROM identity").fetchone()[0] != deployment:
                raise ValueError("Resource journal belongs to another deployment")
            db.execute(
                """CREATE TABLE IF NOT EXISTS resource (
                    kind TEXT NOT NULL, id TEXT NOT NULL, specification TEXT NOT NULL,
                    ref TEXT, state TEXT NOT NULL, evidence TEXT, attempts INTEGER NOT NULL,
                    created REAL NOT NULL, updated REAL NOT NULL, PRIMARY KEY(kind, id),
                    UNIQUE(kind, ref)
                )"""
            )
            db.execute(
                "CREATE TABLE IF NOT EXISTS worker_stop_permit (nonce TEXT PRIMARY KEY, expires INTEGER NOT NULL)"
            )

    def consume_worker_stop_permit(self, nonce, expires, at):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM worker_stop_permit WHERE expires < ?", (at,))
            return (
                db.execute(
                    "INSERT OR IGNORE INTO worker_stop_permit VALUES (?, ?)",
                    (nonce, expires),
                ).rowcount
                == 1
            )

    def record_reviewed_launch(self, kind, request_id, ref, checked, receipt):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM resource WHERE kind=? AND id=?", (kind, request_id)
            ).fetchone()
            if not row or (row["ref"] and row["ref"] != ref):
                raise Conflict("Evidence does not match the attempted launch")
            if row["state"] in {"terminal", "rejected"}:
                if json.loads(row["evidence"] or "{}").get("receipt") == receipt:
                    return
                raise Conflict("Launch already closed")
            if checked < row["updated"] + 600:
                raise Conflict("Recent launch requires more time for provider evidence")
            evidence = {
                "ref": ref,
                "state": "stopped" if kind == "compute" else "terminated",
                "billable_seconds": None,
                "request_id": request_id,
                "receipt": receipt,
            }
            db.execute(
                "UPDATE resource SET ref=?, state=?, evidence=?, updated=? WHERE kind=? AND id=?",
                (
                    ref,
                    "terminal" if ref else "rejected",
                    json.dumps(evidence),
                    time.time(),
                    kind,
                    request_id,
                ),
            )

    def connect(self):
        db = sqlite3.connect(self.path, timeout=3)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=FULL")
        return db

    def row(self, kind, *, request_id=None, ref=None):
        with closing(self.connect()) as db:
            if request_id is not None:
                return db.execute(
                    "SELECT * FROM resource WHERE kind=? AND id=?", (kind, request_id)
                ).fetchone()
            return db.execute(
                "SELECT * FROM resource WHERE kind=? AND ref=?", (kind, ref)
            ).fetchone()

    def active(self, kind):
        with closing(self.connect()) as db:
            return db.execute(
                "SELECT * FROM resource WHERE kind=? AND state IN ('pending', 'active')",
                (kind,),
            ).fetchall()

    def recent_termination(self, kind):
        with closing(self.connect()) as db:
            return db.execute(
                "SELECT * FROM resource WHERE kind=? AND state='terminal' AND updated>=?",
                (kind, time.time() - 86400),
            ).fetchall()

    def reserve(self, kind, request_id, specification, limit):
        encoded = json.dumps(specification, sort_keys=True, separators=(",", ":"))
        at = time.time()
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM resource WHERE kind=? AND id=?", (kind, request_id)
            ).fetchone()
            if row:
                if row["specification"] != encoded:
                    raise Conflict("Launch parameters differ from the recorded request")
                if row["ref"] or row["state"] == "rejected":
                    return row, False
                if (
                    at - row["updated"] < self.retry_seconds
                    or at - row["created"] >= self.maximum_age
                    or row["attempts"] >= self.maximum_attempts
                ):
                    raise Conflict("Launch outcome requires reconciliation")
                db.execute(
                    "UPDATE resource SET attempts=attempts+1, updated=? WHERE kind=? AND id=?",
                    (at, kind, request_id),
                )
                return row, True
            count = db.execute(
                "SELECT count(*) FROM resource WHERE kind=? AND state IN ('pending', 'active')",
                (kind,),
            ).fetchone()[0]
            if count >= limit:
                return None, False
            db.execute(
                "INSERT INTO resource VALUES (?, ?, ?, NULL, 'pending', NULL, 1, ?, ?)",
                (kind, request_id, encoded, at, at),
            )
            return None, True

    def record(self, kind, request_id, ref, state, evidence=None):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT ref, state FROM resource WHERE kind=? AND id=?",
                (kind, request_id),
            ).fetchone()
            if not row or (row["ref"] and row["ref"] != ref):
                raise Conflict("Provider resource differs from the journal")
            if row["state"] in {"terminal", "rejected"}:
                if row["state"] != state:
                    raise Conflict("Provider evidence would reopen a terminal resource")
                return
            db.execute(
                "UPDATE resource SET ref=?, state=?, evidence=?, updated=? WHERE kind=? AND id=?",
                (
                    ref,
                    state,
                    json.dumps(evidence) if evidence is not None else None,
                    time.time(),
                    kind,
                    request_id,
                ),
            )
