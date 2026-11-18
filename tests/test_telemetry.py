import os

from localrouter import sqlpg

from localrouter.telemetry import DAY, HOUR, ProjectResolver, UsageLedger, clean_label

USAGE = {"input_tokens": 5, "cache_read_input_tokens": 50, "output_tokens": 3}


def ledger(**kwargs):
    db = sqlpg.SharedConnection(os.environ["DATABASE_URL"])   # a new database per test (conftest)
    return db, UsageLedger(db, **kwargs)


def test_buckets_aggregate_instead_of_growing():
    db, usage = ledger()
    now = 1_800_000_000
    for i in range(100):
        usage.record("p", "m", "a", USAGE, now=now + i)
    assert db.execute("SELECT COUNT(*) FROM usage").fetchone()[0] == 1
    (row,) = usage.query(0)
    assert row["requests"] == 100 and row["cache_read"] == 5000 and row["output"] == 300


def test_old_hours_fold_into_days_and_expire():
    db, usage = ledger(hourly_days=2, retention_days=30)
    now = 1_800_000_000
    for hours_ago in range(0, 24 * 5):
        usage.record("p", "m", "a", USAGE, now=now - hours_ago * HOUR)
    usage.record("p", "m", "a", USAGE, now=now - 60 * DAY)
    usage.compact(now)
    spans = dict(db.execute("SELECT span, COUNT(*) FROM usage GROUP BY span").fetchall())
    assert spans[HOUR] <= 3 * 24 and spans[DAY] <= 4
    (row,) = usage.query(now - 40 * DAY)
    assert row["requests"] == 24 * 5  # folded totals are preserved; the 60-day-old row is gone


def test_labels_and_loopback():
    assert clean_label("  My App (prod) ") == "My-App-prod"
    assert clean_label("x" * 500) == "x" * 64
    assert clean_label("...") is None
    assert ProjectResolver._lookup("127.0.0.1") == "host"
    assert ProjectResolver._lookup("::ffff:127.0.0.1") == "host"
