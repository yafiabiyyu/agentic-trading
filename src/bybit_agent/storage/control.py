"""Additive operational journal for v5. No secrets, raw HTTP data or prompt text."""

import hashlib
import json
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from bybit_agent.storage.database import database
from bybit_agent.storage.operations import encode

MODES = ("RUNNING", "PAUSE_ENTRY", "CLOSE_ONLY", "EMERGENCY")


def init(con):
    con.execute("""CREATE TABLE IF NOT EXISTS runtime (
        name TEXT PRIMARY KEY, at TEXT NOT NULL, payload TEXT NOT NULL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS alerts (
        id INTEGER PRIMARY KEY, at TEXT NOT NULL, code TEXT, intent_id TEXT, detail TEXT)""")


def put(con, name, value):
    con.execute(
        "INSERT OR REPLACE INTO runtime VALUES(?,?,?)",
        (name, datetime.now(UTC).isoformat(), encode(value)),
    )


def read(con, name, default=None):
    if not con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='runtime'"
    ).fetchone():
        return default
    row = con.execute("SELECT payload FROM runtime WHERE name=?", (name,)).fetchone()
    return json.loads(row[0]) if row else default


def private_pause(path):
    """Check a shared Demo HTTP cooldown without creating or migrating a journal."""
    if path is None or not path.is_file():
        return 0.0
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    ) as con:
        until = read(con, "private_resume_at")
    if until is None:
        return 0.0
    return max(0.0, (datetime.fromisoformat(until) - datetime.now(UTC)).total_seconds())


def pause_private(path, seconds=610):
    """No HTTP retries for at least ten minutes after an access refusal."""
    until = datetime.now(UTC) + timedelta(seconds=max(610, seconds))
    with database(path) as con:
        init(con)
        previous = read(con, "private_resume_at")
        if not previous or datetime.fromisoformat(previous) < until:
            put(con, "private_resume_at", until.isoformat())
            con.execute(
                "INSERT INTO alerts(at,code,detail) VALUES(?,?,?)",
                (datetime.now(UTC).isoformat(), "BYBIT_PRIVATE_403", until.isoformat()),
            )
    return until


def mode(path):
    with database(path) as con:
        return read(con, "mode", "RUNNING")


def entry_block(con):
    if read(con, "ledger_pending", []):
        return "LEDGER_UNVERIFIED"
    if read(con, "mode", "RUNNING") != "RUNNING":
        return "ENTRY_DISABLED"
    return None


def entry_blocked(path):
    with database(path) as con:
        return entry_block(con)


def update_pending(con, ident, pending):
    init(con)
    ids = set(read(con, "ledger_pending", []))
    if pending:
        ids.add(ident)
    else:
        ids.discard(ident)
    put(con, "ledger_pending", sorted(ids))


def set_mode(path, value):
    if value not in MODES:
        raise ValueError("Unknown control mode")
    with database(path) as con:
        init(con)
        if value == "RUNNING" and read(con, "ledger_pending", []):
            raise ValueError("Audit pending ledger before enabling entries")
        put(con, "mode", value)
        con.execute(
            "INSERT INTO alerts(at,code,detail) VALUES(?,?,?)",
            (datetime.now(UTC).isoformat(), "CONTROL", value),
        )
    return {"mode": value, "local_only": True}


def alert(path, code, ident=None, detail=None):
    with database(path) as con:
        init(con)
        con.execute(
            "INSERT INTO alerts(at,code,intent_id,detail) VALUES(?,?,?,?)",
            (datetime.now(UTC).isoformat(), code, ident, detail),
        )
    return {"severity": "CRITICAL", "code": code, "intent": ident, "detail": detail}


def beat(path, component, **info):
    with database(path) as con:
        init(con)
        put(con, component, info)


def health(settings):
    path = settings.storage.database_path
    if not path.is_file():
        return {"status": "CRITICAL", "reasons": ["DATABASE_MISSING"]}
    now = datetime.now(UTC)
    with closing(
        sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
    ) as con:
        con.execute("BEGIN")
        row = con.execute("""SELECT id,state,symbol FROM execution_intents
            WHERE state NOT IN ('CLOSED','CANCELLED','REJECTED','EXPIRED')""").fetchone()
        data = {
            "mode": read(con, "mode", "RUNNING"),
            "active": row,
            "ledger_pending": read(con, "ledger_pending", []),
            "reasons": [],
            "components": {},
            "alerts": [],
            "warnings": [],
        }
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='runtime'").fetchone():
            for name, at, payload in con.execute(
                "SELECT name,at,payload FROM runtime WHERE name IN ('controller','supervisor','wallet','stream')"
            ):
                data["components"][name] = {
                    **json.loads(payload),
                    "age_seconds": round(
                        (now - datetime.fromisoformat(at)).total_seconds(), 2
                    ),
                }
            data["alerts"] = [
                dict(zip(("id", "at", "code", "intent_id", "detail"), r, strict=True))
                for r in con.execute(
                    "SELECT id,at,code,intent_id,detail FROM alerts ORDER BY id DESC LIMIT 10"
                )
            ]
        until = read(con, "private_resume_at")
        if until and now < datetime.fromisoformat(until):
            data["private_resume_at"] = until
            data["reasons"].append("BYBIT_PRIVATE_COOLDOWN")
        if data["ledger_pending"]:
            data["reasons"].append("LEDGER_UNVERIFIED")
        needed = "supervisor" if row else "controller"
        pulse = data["components"].get(needed, {})
        limit = settings.execution.max_heartbeat_age_seconds
        if not -1 <= pulse.get("age_seconds", limit + 1) <= pulse.get("ttl", limit) or (
            row and pulse.get("intent") != row[0]
        ):
            data["reasons"].append("STALE_" + needed.upper())
        if row and row[1] in ("UNKNOWN", "RECOVERY_REQUIRED"):
            data["reasons"].append(row[1])
        if row and settings.execution.private_stream:
            stream = data["components"].get("stream", {})
            if stream.get("state") != "CONNECTED" or stream.get("age_seconds", 61) > 60:
                data["warnings"].append("REST_FALLBACK")
        if row and row[1] == "PROTECTED":
            wallet = data["components"].get("wallet", {})
            if wallet.get("intent") != row[0] or wallet.get("age_seconds", 91) > 90:
                data["reasons"].append("STALE_WALLET")
        if data["mode"] == "EMERGENCY":
            data["reasons"].append("EMERGENCY")
        data["status"] = "CRITICAL" if data["reasons"] else "HEALTHY"
        return data


def prometheus(report):
    """Never expose account values, user-supplied text or order identifiers as labels."""
    fields = {
        "healthy": int(report["status"] == "HEALTHY"),
        "active_intent": int(bool(report.get("active"))),
        "ledger_pending": len(report.get("ledger_pending", [])),
        "entry_enabled": int(
            report.get("mode") == "RUNNING"
            and report["status"] == "HEALTHY"
            and not report.get("ledger_pending")
            and not report.get("active")
        ),
        "rest_fallback": int("REST_FALLBACK" in report.get("warnings", [])),
    }
    for component, stats in report.get("components", {}).items():
        fields[component + "_age_seconds"] = stats["age_seconds"]
        if "latency_seconds" in stats:
            fields[component + "_latency_seconds"] = float(stats["latency_seconds"])
    return "\n".join(f"bybit_demo_{key} {value}" for key, value in fields.items())


@contextmanager
def exclusive_writer(settings, *, root=None):
    """OS-released writer lock across CLI processes, keys and DBs of this OS user."""
    root = root or Path.home() / ".bybit-demo-agent"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "writer.lock").open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("Another Demo writer is active") from None
        path = settings.storage.database_path
        if settings.api_key:
            digest = hashlib.sha256(
                settings.api_key.get_secret_value().encode()
            ).hexdigest()
            with database(path) as con:
                init(con)
                if read(con, "credential", digest) != digest:
                    raise ValueError("Different Demo credential bound to this journal")
                put(con, "credential", digest)
        yield
