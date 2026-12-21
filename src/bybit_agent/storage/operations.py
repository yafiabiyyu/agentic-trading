"""Operational journal. Never hold a SQLite transaction over network I/O."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from bybit_agent.storage.database import database


def migrate(con):
    tables = [
        """CREATE TABLE events (
            kind TEXT, symbol TEXT, close_ms INTEGER, status TEXT, payload TEXT,
            PRIMARY KEY(kind,symbol,close_ms))""",
        """CREATE TABLE evaluations (
            decision_id TEXT, experiment TEXT, payload TEXT NOT NULL,
            PRIMARY KEY(decision_id,experiment))""",
        """CREATE TABLE evaluation_inputs (
            decision_id TEXT PRIMARY KEY, payload TEXT NOT NULL)""",
        """CREATE TABLE risk_checks (
            id INTEGER PRIMARY KEY, decision_id TEXT, checked_at TEXT, payload TEXT)""",
        """CREATE TABLE daily_limits (
            day TEXT PRIMARY KEY, equity TEXT NOT NULL, blocked INTEGER NOT NULL)""",
        """CREATE TABLE execution_intents (
            id TEXT PRIMARY KEY, decision_id TEXT UNIQUE, symbol TEXT, state TEXT,
            version INTEGER, payload TEXT NOT NULL)""",
        """CREATE UNIQUE INDEX one_active_position ON execution_intents ((1))
            WHERE state NOT IN ('CLOSED','CANCELLED','REJECTED','EXPIRED')""",
        """CREATE TABLE execution_events (
            id INTEGER PRIMARY KEY, intent_id TEXT, at TEXT, state TEXT, payload TEXT)""",
        """CREATE TABLE executions (
            id TEXT PRIMARY KEY, intent_id TEXT, payload TEXT NOT NULL)""",
        """CREATE TABLE position_reviews (
            id TEXT PRIMARY KEY, intent_id TEXT, snapshot_id TEXT, payload TEXT NOT NULL)""",
    ]
    for statement in tables:
        con.execute(statement)


def encode(data):
    return json.dumps(
        data, default=str, allow_nan=False, sort_keys=True, separators=(",", ":")
    )


def claim(path, kind, symbol, close_ms):
    with database(path) as con:
        return bool(
            con.execute(
                "INSERT OR IGNORE INTO events VALUES (?,?,?,'RUNNING','{}')",
                (kind, symbol, close_ms),
            ).rowcount
        )


def finish_event(path, kind, symbol, close_ms, data):
    with database(path) as con:
        con.execute(
            "UPDATE events SET status=?,payload=? WHERE kind=? AND symbol=? AND close_ms=?",
            (data["status"], encode(data), kind, symbol, close_ms),
        )


def recover(path, now=None):
    """Allow for a slow shutdown and use the run's original timeout, including debug overrides."""
    now = now or datetime.now(UTC)
    count = 0
    with database(path) as con:
        rows = con.execute(
            "SELECT id,payload FROM analysis_runs WHERE status='RUNNING'"
        ).fetchall()
        for run_id, raw in rows:
            data = json.loads(raw)
            start = datetime.fromisoformat(data["started_at"])
            timeout = data["config"]["analysis"]["timeout_seconds"]
            if now - start <= timedelta(seconds=timeout + 60):
                continue
            data.update(
                status="FAILED", error_code="INTERRUPTED", finished_at=now.isoformat()
            )
            con.execute(
                "UPDATE analysis_runs SET status='FAILED',payload=? WHERE id=? AND status='RUNNING'",
                (encode(data), run_id),
            )
            count += 1
        events = con.execute(
            """UPDATE events SET status='INTERRUPTED'
            WHERE status='RUNNING' AND close_ms<?""",
            (int(now.timestamp() * 1000) - 86400000,),
        ).rowcount
    return {"abandoned_runs": count, "abandoned_events": events}


def daily_limit(path, now, equity, fraction, *, record=True):
    day = now.astimezone(UTC).date().isoformat()
    with database(path) as con:
        row = con.execute(
            "SELECT equity,blocked FROM daily_limits WHERE day=?", (day,)
        ).fetchone()
        base = Decimal(row[0]) if row else equity
        blocked = bool(row and row[1]) or equity <= base * (1 - Decimal(str(fraction)))
        if record and equity > 0:
            con.execute(
                """INSERT INTO daily_limits VALUES(?,?,?) ON CONFLICT(day)
                DO UPDATE SET blocked=MAX(blocked,excluded.blocked)""",
                (day, str(base), int(blocked)),
            )
    return blocked
