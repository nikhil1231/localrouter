import json
import time

from . import sqlpg
from .telemetry import UsageLedger


class Store:
    """State in Postgres (DATABASE_URL; moved from state.sqlite3 on 2026-11-18): one connection with
    sqlite3's transaction behaviour (sqlpg.SharedConnection)."""

    def __init__(self, url: str, usage_hourly_days=14, usage_retention_days=730):
        self.db = sqlpg.SharedConnection(url)
        self.db.executescript("""
            BEGIN;
            SELECT pg_advisory_xact_lock(8787001);
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY, model TEXT NOT NULL, account TEXT NOT NULL,
                session TEXT, history TEXT NOT NULL, dirty BIGINT NOT NULL DEFAULT 0,
                updated DOUBLE PRECISION NOT NULL
            );
            CREATE TABLE IF NOT EXISTS requests (
                id TEXT PRIMARY KEY, conversation TEXT NOT NULL, fingerprint TEXT NOT NULL,
                state TEXT NOT NULL, response TEXT, created DOUBLE PRECISION NOT NULL
            );
            CREATE TABLE IF NOT EXISTS quota (
                account TEXT NOT NULL, "window" TEXT NOT NULL, used DOUBLE PRECISION NOT NULL,
                resets DOUBLE PRECISION NOT NULL, observed DOUBLE PRECISION NOT NULL, source TEXT NOT NULL,
                PRIMARY KEY (account, "window")
            );
            CREATE TABLE IF NOT EXISTS account_state (
                account TEXT PRIMARY KEY, last_used DOUBLE PRECISION NOT NULL DEFAULT 0,
                cooldown DOUBLE PRECISION NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS routing_policy (
                id BIGINT PRIMARY KEY CHECK (id = 1), policy TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cli_sessions (
                id TEXT PRIMARY KEY, account TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS cli_runs (
                id TEXT PRIMARY KEY, project TEXT NOT NULL, model TEXT NOT NULL,
                account TEXT NOT NULL, created DOUBLE PRECISION NOT NULL,
                sequence BIGINT NOT NULL DEFAULT 0, closed BIGINT NOT NULL DEFAULT 0
            );
            COMMIT;
        """)
        # A killed worker cannot promise the upstream turn never happened.
        self.db.execute("UPDATE requests SET state='interrupted' WHERE state='running'")
        self.db.commit()
        self.usage = UsageLedger(self.db, usage_hourly_days, usage_retention_days)

    def routing_policy(self, default):
        from .config import RoutingPolicy

        row = self.db.execute("SELECT policy FROM routing_policy WHERE id=1").fetchone()
        return RoutingPolicy.model_validate_json(row["policy"]) if row else default

    def save_routing_policy(self, policy):
        with self.db:
            self.db.execute(
                "INSERT INTO routing_policy VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET policy=excluded.policy",
                (policy.model_dump_json(),),
            )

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
