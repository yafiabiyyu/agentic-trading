"""Single active intent, optimistic transitions and immutable execution IDs."""

import json
import sqlite3
from datetime import UTC, datetime

from bybit_agent.storage.database import database
from bybit_agent.storage.operations import encode


def active(path):
    with database(path) as con:
        row = con.execute("""SELECT payload FROM execution_intents
            WHERE state NOT IN ('CLOSED','CANCELLED','REJECTED','EXPIRED')""").fetchone()
    return json.loads(row[0]) if row else None


class Conflict(RuntimeError):
    """Another worker owns this transition."""


def reserve(path, item):
    item["version"] = 1
    item["state"] = "PREPARING"
    with database(path) as con:
        try:
            con.execute(
                "INSERT INTO execution_intents VALUES(?,?,?,?,?,?)",
                (
                    item["id"],
                    item["decision_id"],
                    item["symbol"],
                    item["state"],
                    1,
                    encode(item),
                ),
            )
        except sqlite3.IntegrityError:
            raise Conflict("Decision consumed or another intent active") from None
        event(con, item, {})


def event(con, item, detail):
    con.execute(
        "INSERT INTO execution_events(intent_id,at,state,payload) VALUES(?,?,?,?)",
        (item["id"], datetime.now(UTC).isoformat(), item["state"], encode(detail)),
    )


def transition(path, item, state, **changes):
    updated = {**item, **changes, "state": state, "version": item["version"] + 1}
    with database(path) as con:
        if not con.execute(
            """UPDATE execution_intents SET state=?,version=?,payload=?
            WHERE id=? AND version=?""",
            (state, updated["version"], encode(updated), item["id"], item["version"]),
        ).rowcount:
            raise Conflict("Concurrent reconciliation")
        event(con, updated, changes)
    item.update(updated)
    return updated


def merge_fills(path, item, fills):
    with database(path) as con:
        for f in fills:
            if not f.get("execId"):
                raise ValueError("Missing execution ID")
            con.execute(
                "INSERT OR IGNORE INTO executions VALUES(?,?,?)",
                (f["execId"], item["id"], encode(f)),
            )
        return [
            json.loads(r[0])
            for r in con.execute(
                "SELECT payload FROM executions WHERE intent_id=?", (item["id"],)
            )
        ]
