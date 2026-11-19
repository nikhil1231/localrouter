"""Per-project token accounting.

Usage is aggregated into hourly buckets keyed by (project, model, account) as requests finish,
so storage grows with the number of distinct callers, not the number of requests. Hourly rows
older than `usage_hourly_days` are folded into daily rows, and daily rows older than
`usage_retention_days` are dropped. Nothing about prompts or responses is recorded.
"""

import asyncio
import re
import socket
import time
from ipaddress import ip_address

HOUR, DAY = 3600, 86400
LABEL = re.compile(r"[^A-Za-z0-9._:/-]+")


def clean_label(value, limit=64):
    """Bound caller-supplied labels so they cannot bloat or confuse the usage table."""
    value = LABEL.sub("-", (value or "").strip()).strip("-.")
    return value[:limit] or None


class ProjectResolver:
    """Name the caller: an explicit header, else the Docker container name of the peer.

    Docker's embedded DNS answers reverse lookups for containers on user-defined networks
    (172.22.0.15 -> atlas.edge). Loopback and bridge gateways (host processes) become "host".
    """

    def __init__(self, ttl=600):
        self.ttl = ttl
        self.cache = {}

    async def resolve(self, host, *explicit):
        for value in explicit:
            label = clean_label(value)
            if label:
                return label
        if not host:
            return "unknown"
        cached = self.cache.get(host)
        if cached and cached[1] > time.monotonic():
            return cached[0]
        name = await asyncio.to_thread(self._lookup, host)
        if len(self.cache) > 1024:
            self.cache.clear()
        self.cache[host] = (name, time.monotonic() + self.ttl)
        return name

    @staticmethod
    def _lookup(host):
        try:
            address = ip_address(host)
            if address.version == 6 and address.ipv4_mapped:
                address = address.ipv4_mapped
            if address.is_loopback:
                return "host"
        except ValueError:
            return clean_label(host) or "unknown"
        try:
            name = socket.gethostbyaddr(str(address))[0]
        except OSError:
            return str(address)
        # Containers resolve as "<container>.<network>"; anything else is the host itself.
        return clean_label(name.split(".")[0]) if "." in name else "host"


def usage_row(raw):
    raw = raw or {}

    def number(key):
        value = raw.get(key, 0)
        return int(value) if isinstance(value, (int, float)) and value > 0 else 0

    return {
        "input": number("input_tokens"),
        "cache_read": number("cache_read_input_tokens"),
        "cache_write": number("cache_creation_input_tokens"),
        "output": number("output_tokens"),
    }


SCHEMA = """
    CREATE TABLE IF NOT EXISTS usage (
        bucket BIGINT NOT NULL, span BIGINT NOT NULL,
        project TEXT NOT NULL, model TEXT NOT NULL, account TEXT NOT NULL,
        requests BIGINT NOT NULL DEFAULT 0, errors BIGINT NOT NULL DEFAULT 0,
        input BIGINT NOT NULL DEFAULT 0, cache_read BIGINT NOT NULL DEFAULT 0,
        cache_write BIGINT NOT NULL DEFAULT 0, output BIGINT NOT NULL DEFAULT 0,
        duration_ms BIGINT NOT NULL DEFAULT 0,
        PRIMARY KEY (bucket, span, project, model, account)
    );
"""

COUNTERS = ("requests", "errors", "input", "cache_read", "cache_write", "output", "duration_ms")
DIMENSIONS = ("project", "model", "account")


class UsageLedger:
    def __init__(self, db, hourly_days=14, retention_days=730):
        self.db = db
        self.hourly_days = hourly_days
        self.retention_days = retention_days
        self.compacted = 0.0
        db.executescript(SCHEMA)

    def record(self, project, model, account, usage=None, error=False, duration=0.0, now=None):
        now = time.time() if now is None else now
        tokens = usage_row(usage)
        values = {
            "requests": 1,
            "errors": int(bool(error)),
            **tokens,
            "duration_ms": max(0, int(duration * 1000)),
        }
        with self.db:
            self.db.execute(
                f"""INSERT INTO usage (bucket, span, project, model, account, {", ".join(COUNTERS)})
                VALUES (?,?,?,?,?,{",".join("?" * len(COUNTERS))})
                ON CONFLICT (bucket, span, project, model, account) DO UPDATE SET
                {", ".join(f"{c}=usage.{c}+excluded.{c}" for c in COUNTERS)}""",
                (
                    int(now // HOUR * HOUR),
                    HOUR,
                    project or "unknown",
                    model or "",
                    account or "",
                    *(values[c] for c in COUNTERS),
                ),
            )
        if now - self.compacted > HOUR:
            self.compact(now)

    def compact(self, now=None):
        now = time.time() if now is None else now
        self.compacted = now
        cutoff = int((now - self.hourly_days * DAY) // DAY * DAY)
        sums = ", ".join(f"SUM({c})" for c in COUNTERS)
        with self.db:
            self.db.execute(
                f"""INSERT INTO usage (bucket, span, project, model, account, {", ".join(COUNTERS)})
                SELECT bucket / {DAY} * {DAY}, {DAY}, project, model, account, {sums}
                FROM usage WHERE span = {HOUR} AND bucket < ?
                GROUP BY 1, 3, 4, 5
                ON CONFLICT (bucket, span, project, model, account) DO UPDATE SET
                {", ".join(f"{c}=usage.{c}+excluded.{c}" for c in COUNTERS)}""",
                (cutoff,),
            )
            self.db.execute("DELETE FROM usage WHERE span = ? AND bucket < ?", (HOUR, cutoff))
            if self.retention_days:
                self.db.execute(
                    "DELETE FROM usage WHERE bucket < ?", (now - self.retention_days * DAY,)
                )

    def query(self, since, by=("project",), granularity=None, project=None):
        """Sum counters since a Unix time, grouped by dimensions and optionally a time bucket."""
        columns = [d for d in DIMENSIONS if d in by]
        select = list(columns)
        if granularity in ("hour", "day"):
            size = HOUR if granularity == "hour" else DAY
            select.insert(0, f"bucket / {size} * {size} AS period")
        where, params = ["bucket + span > ?"], [since]
        if project:
            where.append("project = ?")
            params.append(project)
        group = f"GROUP BY {', '.join(str(i + 1) for i in range(len(select)))}" if select else ""
        rows = self.db.execute(
            f"""SELECT {", ".join(select + [f"SUM({c}) AS {c}" for c in COUNTERS])}
            FROM usage WHERE {" AND ".join(where)} {group}
            ORDER BY {"1, " if granularity in ("hour", "day") else ""}
            SUM(input) + SUM(cache_read) + SUM(cache_write) + SUM(output) DESC
            {"".join(f", {i + 1}" for i in range(len(select)))}""",
            params,
        ).fetchall()
        result = []
        for row in rows:
            row = dict(row)
            if row.get("requests") is None:
                continue
            row["prompt_tokens"] = row["input"] + row["cache_read"] + row["cache_write"]
            row["total_tokens"] = row["prompt_tokens"] + row["output"]
            result.append(row)
        return result


def table(rows, keys):
    """A fixed-width text table for reading usage with curl."""
    headers = list(keys) + [
        "requests",
        "errors",
        "input",
        "cache_read",
        "cache_write",
        "prompt_tokens",
        "output",
        "total_tokens",
    ]
    if "period" in headers:
        for row in rows:
            row["period"] = time.strftime("%Y-%m-%d %H:%M", time.gmtime(row["period"]))
    cells = [headers] + [
        [f"{r.get(h, ''):,}" if isinstance(r.get(h), int) else str(r.get(h, "")) for h in headers]
        for r in rows
    ]
    widths = [max(len(line[i]) for line in cells) for i in range(len(headers))]
    lines = [
        "  ".join(
            cell.ljust(width) if i < len(keys) else cell.rjust(width)
            for i, (cell, width) in enumerate(zip(line, widths))
        )
        for line in cells
    ]
    return "\n".join(lines) + "\n"
