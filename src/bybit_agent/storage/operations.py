"""Operational journal. Never hold a SQLite transaction over network I/O."""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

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


def claim(path, kind, symbol, close_ms, *, initial=None):
    with database(path) as con:
        return bool(
            con.execute(
                "INSERT OR IGNORE INTO events VALUES (?,?,?,'RUNNING',?)",
                (kind, symbol, close_ms, encode(initial or {})),
            ).rowcount
        )


def finish_event(path, kind, symbol, close_ms, data):
    with database(path) as con:
        con.execute(
            "UPDATE events SET status=?,payload=? WHERE kind=? AND symbol=? AND close_ms=?",
            (data["status"], encode(data), kind, symbol, close_ms),
        )


def history(path, symbol=None, limit=10):
    """Inspect recent events without migrating, claiming or modifying the journal."""
    path = Path(path)
    if not path.exists():
        return {"events": []}
    if not 1 <= limit <= 100:
        raise ValueError("Expected 1 to 100 events")
    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as con:
        if con.execute("PRAGMA user_version").fetchone()[0] not in (4, 5):
            raise ValueError("History requires SQLite schema version 4 or 5")
        rows = con.execute(
            """SELECT kind, symbol, close_ms, status, payload FROM events
            WHERE (? IS NULL OR symbol=?) ORDER BY close_ms DESC, symbol, kind LIMIT ?""",
            (symbol, symbol, limit),
        ).fetchall()
    events = []
    for kind, pair, close_ms, status, raw in rows:
        data = json.loads(raw)
        event = {
            "kind": kind,
            "symbol": pair,
            "status": status,
            "close_at": datetime.fromtimestamp(close_ms / 1000, UTC).isoformat(),
        }
        for name in (
            "mode",
            "experiment",
            "selected_at",
            "execution_status",
            "stage",
            "error_type",
            "error_code",
            "run_id",
            "decision_id",
            "schema",
            "fields",
            "validation_types",
            "endpoint",
            "http_status",
            "ret_code",
            "read_retries",
            "clock_resyncs",
            "provider_http_codes",
            "provider_failure",
            "analysis_seconds",
            "provider_request_count",
            "retry_blocked",
            "retry_after",
            "action",
            "selected",
            "selected_symbol",
            "rank",
            "metrics",
            "sizing",
            "ordered_symbols",
            "candidates",
            "model_id",
            "prompt_version",
            "prompt_hash",
            "reason",
            "reasons",
        ):
            if name in data:
                event[name] = data[name]
        if execution := data.get("execution"):
            event["execution"] = {
                k: execution[k]
                for k in ("state", "reason", "reasons", "close_reason")
                if k in execution
            }
        events.append(event)
    return {"events": events}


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


def _usage_table(con):
    con.execute("""CREATE TABLE IF NOT EXISTS llm_usage (
        day TEXT PRIMARY KEY, tokens INTEGER NOT NULL)""")


def llm_usage(path, now=None):
    """Reported LLM tokens spent on the current UTC day; zero when unrecorded."""
    day = (now or datetime.now(UTC)).astimezone(UTC).date().isoformat()
    with database(path) as con:
        if not con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='llm_usage'"
        ).fetchone():
            return 0
        row = con.execute("SELECT tokens FROM llm_usage WHERE day=?", (day,)).fetchone()
    return int(row[0]) if row else 0


def add_llm_usage(path, tokens, now=None):
    """Add reported provider tokens to the current day's counter."""
    day = (now or datetime.now(UTC)).astimezone(UTC).date().isoformat()
    tokens = max(0, int(tokens))
    with database(path) as con:
        _usage_table(con)
        if tokens:
            con.execute(
                """INSERT INTO llm_usage VALUES(?,?) ON CONFLICT(day)
                DO UPDATE SET tokens=tokens+excluded.tokens""",
                (day, tokens),
            )
        row = con.execute("SELECT tokens FROM llm_usage WHERE day=?", (day,)).fetchone()
    return int(row[0]) if row else 0


def daily_limit(path, now, equity, fraction, *, record=True):
    return daily_remaining(path, now, equity, fraction, record=record) <= 0


def daily_remaining(path, now, equity, fraction, *, record=True):
    """First observed UTC equity is the baseline. Never unlatch on recovery."""
    day = now.astimezone(UTC).date().isoformat()
    with database(path) as con:
        row = con.execute(
            "SELECT equity,blocked FROM daily_limits WHERE day=?", (day,)
        ).fetchone()
        base = Decimal(row[0]) if row else equity
        remaining = equity - base * (1 - Decimal(str(fraction)))
        blocked = bool(row and row[1]) or remaining <= 0 or equity <= 0
        if record:
            con.execute(
                """INSERT INTO daily_limits VALUES(?,?,?) ON CONFLICT(day)
                DO UPDATE SET blocked=MAX(blocked,excluded.blocked)""",
                (day, str(base), int(blocked)),
            )
    return Decimal(0) if blocked else remaining
