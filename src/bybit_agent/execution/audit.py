"""Reconcile closed fills and settlement against Bybit's independent transaction log."""

import json
from datetime import UTC, datetime
from decimal import Decimal

from bybit_agent.storage.control import update_pending
from bybit_agent.storage.database import database
from bybit_agent.storage.intents import recovery_input, stored_fills
from bybit_agent.storage.operations import encode


def check_ledger(path, venue, item):
    if item["state"] != "CLOSED" or item["symbol"] != venue.rules.symbol:
        raise ValueError("Expected closed intent and matching symbol")
    ledger = item["ledger"]
    start, end = [
        int(datetime.fromisoformat(ledger[key]).timestamp() * 1000)
        for key in ("opened_at", "exit_at")
    ]
    expected = {
        f["execId"]: f for f in stored_fills(path, item) if f["execType"] == "Trade"
    }
    if not expected:
        raise ValueError("Missing recorded trades")
    rows = {}
    found = set()
    discrepancies = set()
    cursor = start - 1000
    while cursor <= end + 1000:
        until = min(end + 1000, cursor + 6 * 86400000 - 1)
        for row in venue.transactions(cursor, until):
            if row["type"] == "TRADE":
                if row.get("tradeId") not in expected:
                    if start <= int(row["transactionTime"]) <= end:
                        discrepancies.add("FOREIGN_TRADE")
                    continue
                trade = expected[row["tradeId"]]
                if row["orderId"] != trade["orderId"] or Decimal(row["fee"]) != Decimal(
                    trade["execFee"]
                ):
                    discrepancies.add("TRADE_MISMATCH")
                found.add(row["tradeId"])
            elif (
                row["type"] != "SETTLEMENT"
                or not start <= int(row["transactionTime"]) <= end
            ):
                continue
            if not row.get("id") or row.get("currency") != "USDT":
                raise ValueError("Unverified transaction identity")
            if rows.setdefault(row["id"], row) != row:
                discrepancies.add("CONFLICTING_TRANSACTION")
        cursor = until + 1
    if found != set(expected):
        discrepancies.add("MISSING_TRADES")

    def total(key):
        return sum((Decimal(r[key] or "0") for r in rows.values()), Decimal(0))

    for name, actual in (
        ("net", total("change")),
        ("funding", -total("funding")),
        ("fees", total("fee")),
        ("gross", total("cashFlow")),
    ):
        if abs(actual - Decimal(ledger[name])) > Decimal("0.000001"):
            discrepancies.add(name.upper() + "_MISMATCH")
    result = {
        "status": "MISMATCH" if discrepancies else "MATCHED",
        "intent": item["id"],
        "issues": sorted(discrepancies),
        "transactions": len(rows),
        "transaction_net": str(total("change")),
    }
    with database(path) as con:
        con.execute(
            "INSERT INTO execution_events(intent_id,at,state,payload) VALUES(?,?,?,?)",
            (item["id"], datetime.now(UTC).isoformat(), "LEDGER_AUDIT", encode(result)),
        )
        update_pending(con, item["id"], bool(discrepancies))
    return result


def audit_closed(settings, ident):
    from bybit_agent.exchange.demo import DemoReader
    from bybit_agent.scheduler import for_symbol

    path = settings.storage.database_path
    with database(path) as con:
        row = con.execute(
            "SELECT payload FROM execution_intents WHERE state='CLOSED' AND id=?",
            (ident,),
        ).fetchone()
    if not row:
        raise ValueError("Closed intent not found")
    item = json.loads(row[0])
    reader = DemoReader(
        for_symbol(settings, item["symbol"]),
        recovery=recovery_input(path, item),
    )
    return check_ledger(path, reader, item)
