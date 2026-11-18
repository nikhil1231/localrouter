import json
import sqlite3
import time
from pathlib import Path

from .telemetry import UsageLedger


class Store:
    def __init__(self, path: Path, usage_hourly_days=14, usage_retention_days=730):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY, model TEXT NOT NULL, account TEXT NOT NULL,
                session TEXT, history TEXT NOT NULL, dirty INTEGER NOT NULL DEFAULT 0,
                updated REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, conversation TEXT NOT NULL, fingerprint TEXT NOT NULL,
                state TEXT NOT NULL, response TEXT, created REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS quota (
                account TEXT NOT NULL, window TEXT NOT NULL, used REAL NOT NULL,
                resets REAL NOT NULL, observed REAL NOT NULL, source TEXT NOT NULL,
                PRIMARY KEY (account, window)
            );
            CREATE TABLE IF NOT EXISTS account_state (
                account TEXT PRIMARY KEY, last_used REAL NOT NULL DEFAULT 0,
                cooldown REAL NOT NULL DEFAULT 0
            );
        """)
        # A killed worker cannot promise the upstream turn never happened.
        self.db.execute("UPDATE requests SET state='interrupted' WHERE state='running'")
        self.db.commit()
        self.usage = UsageLedger(self.db, usage_hourly_days, usage_retention_days)

    def conversation(self, cid):
        row = self.db.execute("SELECT * FROM conversations WHERE id=?", (cid,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["history"] = json.loads(result["history"])
        return result

    def request(self, rid):
        row = self.db.execute("SELECT * FROM requests WHERE id=?", (rid,)).fetchone()
        return dict(row) if row else None

    def begin(self, rid, cid, fingerprint, model, account, history):
        with self.db:
            self.db.execute(
                "INSERT INTO requests VALUES (?,?,?,?,?,?)",
                (rid, cid, fingerprint, "running", None, time.time()),
            )
            self.db.execute(
                """INSERT INTO conversations VALUES (?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET dirty=1, updated=excluded.updated""",
                (cid, model, account, None, json.dumps(history), 1, time.time()),
            )

    def complete(self, rid, cid, model, account, session, history, response):
        with self.db:
            self.db.execute(
                "UPDATE conversations SET model=?,account=?,session=?,history=?,dirty=0,updated=? WHERE id=?",
                (model, account, session, json.dumps(history), time.time(), cid),
            )
            self.db.execute(
                "UPDATE requests SET state='complete',response=? WHERE id=?",
                (json.dumps(response), rid),
            )

    def fail(self, rid):
        with self.db:
            self.db.execute(
                "UPDATE requests SET state='interrupted' WHERE id=? AND state='running'", (rid,)
            )

    def touch(self, account, cooldown=0):
        with self.db:
            self.db.execute(
                """INSERT INTO account_state VALUES (?,?,?) ON CONFLICT(account)
                DO UPDATE SET last_used=excluded.last_used,cooldown=excluded.cooldown""",
                (account, time.time(), cooldown),
            )

    def account_state(self, account):
        row = self.db.execute("SELECT * FROM account_state WHERE account=?", (account,)).fetchone()
        return dict(row) if row else {"last_used": 0, "cooldown": 0}

    def observe(self, account, window, used, resets, source):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO quota VALUES (?,?,?,?,?,?)",
                (account, window, used, resets, time.time(), source),
            )

    def quotas(self, account):
        return [
            dict(row) for row in self.db.execute("SELECT * FROM quota WHERE account=?", (account,))
        ]

    def close(self):
        self.db.close()
