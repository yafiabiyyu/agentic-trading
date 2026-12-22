"""Single active intent, optimistic transitions and immutable execution IDs."""

import json
import sqlite3
from datetime import UTC, datetime

from bybit_agent.storage.control import entry_block, update_pending
from bybit_agent.storage.database import database
from bybit_agent.storage.operations import encode


def active(path):
    with database(path) as con:
        row = con.execute("""SELECT payload FROM execution_intents
            WHERE state NOT IN ('CLOSED','CANCELLED','REJECTED','EXPIRED')""").fetchone()
    return json.loads(row[0]) if row else None


def recovery_input(path, item):
    """Use the last eligible, pre-submit risk check to resume an older v5 intent."""
    if item.get("market"):
        return item
    with database(path) as con:
        row = con.execute(
            """SELECT json_extract(payload,'$.market') FROM risk_checks
             WHERE decision_id=? AND checked_at<=? AND json_extract(payload,'$.verdict.allowed')=1
             AND json_extract(payload,'$.market.symbol')=? ORDER BY checked_at DESC,id DESC LIMIT 1""",
            (item["decision_id"], item["created"], item["symbol"]),
        ).fetchone()
    return {"market": json.loads(row[0])} if row else None


class Conflict(RuntimeError):
    """Another worker owns this transition."""


def reserve(path, item):
    item["version"] = 1
    item["state"] = "PREPARING"
    with database(path) as con:
        if entry_block(con):
            raise Conflict("Entry interlock changed")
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
        if state == "CLOSED":
            update_pending(con, item["id"], True)
        event(con, updated, changes)
    item.update(updated)
    return updated


def stored_fills(path, item):
    with database(path) as con:
        return [
            json.loads(row[0])
            for row in con.execute(
                "SELECT payload FROM executions WHERE intent_id=?", (item["id"],)
            )
        ]


def merge_fills(path, item, fills):
    with database(path) as con:
        for f in fills:
            if not f.get("execId"):
                raise ValueError("Missing execution ID")
            prior = con.execute(
                "SELECT intent_id,payload FROM executions WHERE id=?", (f["execId"],)
            ).fetchone()
            if prior:
                old = json.loads(prior[1])
                if prior[0] != item["id"] or any(
                    f.get(k) != value for k, value in old.items()
                ):
                    raise ValueError("Conflicting execution ID")
                continue
            con.execute(
                "INSERT INTO executions VALUES(?,?,?)",
                (f["execId"], item["id"], encode(f)),
            )
        return [
            json.loads(r[0])
            for r in con.execute(
                "SELECT payload FROM executions WHERE intent_id=?", (item["id"],)
            )
        ]
