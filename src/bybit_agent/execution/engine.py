"""Drive one Demo intent. Acknowledgements and empty positions never prove fills."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from bybit_agent.domain.trading import Decision
from bybit_agent.risk.engine import assess, readiness
from bybit_agent.storage.database import database
from bybit_agent.storage.intents import (
    Conflict,
    active,
    merge_fills,
    reserve,
    transition,
)
from bybit_agent.storage.operations import daily_limit, encode

FINAL = {"Filled", "Cancelled", "PartiallyFilledCanceled", "Rejected", "Deactivated"}


def utcnow():
    return datetime.now(UTC)


def preflight(settings, venue, *, record=False):
    account, quote = venue.account_quote()
    now = utcnow()
    path = settings.storage.database_path
    account.daily_blocked = daily_limit(
        path,
        now,
        account.equity,
        settings.risk.daily_loss_equity_fraction,
        record=record,
    )
    reasons = readiness(settings, account, quote, now)
    if active(path):
        reasons.append("ACTIVE_INTENT")
    return {
        "symbol": venue.rules.symbol,
        "ready": not reasons,
        "reasons": reasons,
        "demo_enabled": settings.execution.demo_enabled,
        "positions": account.positions,
        "orders": account.orders,
        "cross": account.cross,
        "one_way": account.one_way,
        "leverage": account.leverage,
    }


def check_entry(settings, venue, decision, *, record_daily=True):
    path = settings.storage.database_path
    account, quote = venue.account_quote()
    now = utcnow()
    account.daily_blocked = daily_limit(
        path,
        now,
        account.equity,
        settings.risk.daily_loss_equity_fraction,
        record=record_daily,
    )
    verdict = assess(settings, decision, venue.rules, account, quote, now)
    check = {
        "verdict": verdict.model_dump(mode="json"),
        "account": account.model_dump(mode="json"),
        "quote": quote.model_dump(mode="json"),
        "market": venue.rules.model_dump(mode="json"),
    }
    with database(path) as con:
        con.execute(
            "INSERT INTO risk_checks(decision_id,checked_at,payload) VALUES(?,?,?)",
            (decision.decision_id, now.isoformat(), encode(check)),
        )
    return account, quote, verdict


def submit_entry(settings, venue, decision: Decision):
    path = settings.storage.database_path
    account, quote, verdict = check_entry(settings, venue, decision)
    now = utcnow()
    if not verdict.allowed:
        return {"state": "REJECTED", "reasons": verdict.reasons}
    item = {
        "id": uuid4().hex,
        "symbol": decision.symbol,
        "decision_id": decision.decision_id,
        "side": "Buy" if decision.action == "LONG" else "Sell",
        "created": now.isoformat(),
        "deadline": (
            now + timedelta(seconds=settings.execution.protection_deadline_seconds)
        ).isoformat(),
        "holding": decision.max_holding_until.isoformat(),
        "risk": verdict.model_dump(mode="json"),
        "previous_leverage": str(account.leverage),
        "contract_size": str(venue.rules.contract_size),
        "original": decision.model_dump(mode="json"),
    }
    reserve(path, item)
    if not assess(settings, decision, venue.rules, account, quote, utcnow()).allowed:
        return transition(path, item, "EXPIRED")
    if account.leverage != verdict.exchange_leverage:
        try:
            venue.set_leverage(verdict.exchange_leverage)
            account, quote, verdict = check_entry(settings, venue, decision)
        except Exception:  # noqa: BLE001 - no entry was sent, never guess leverage
            return transition(path, item, "REJECTED", reason="LEVERAGE_NOT_VERIFIED")
    if not verdict.allowed or account.leverage != verdict.exchange_leverage:
        return transition(
            path, item, "REJECTED", reason="PRE_SUBMIT_RECHECK", reasons=verdict.reasons
        )
    now = utcnow()
    transition(
        path,
        item,
        "SUBMITTING",
        created=now.isoformat(),
        deadline=(
            now + timedelta(seconds=settings.execution.protection_deadline_seconds)
        ).isoformat(),
        risk=verdict.model_dump(mode="json"),
        quote=quote.model_dump(mode="json"),
    )
    if not assess(settings, decision, venue.rules, account, quote, utcnow()).allowed:
        return transition(path, item, "EXPIRED")
    try:
        order_id = venue.submit(
            "bae" + item["id"],
            item["side"],
            verdict.quantity,
            stop=verdict.stop,
            target=verdict.target,
        )
    except Exception:  # noqa: BLE001 - never retry an ambiguous entry
        return transition(path, item, "UNKNOWN", reason="ENTRY_NOT_CONFIRMED")
    return transition(path, item, "ACKNOWLEDGED", order_id=order_id)


def ledger(item, entries, exits, funding):
    size = Decimal(item["contract_size"])
    side = 1 if item["side"] == "Buy" else -1

    def value(rows):
        return sum(Decimal(f["execQty"]) * Decimal(f["execPrice"]) * size for f in rows)

    qty = sum(Decimal(f["execQty"]) for f in entries)
    if qty <= 0 or qty != sum(Decimal(f["execQty"]) for f in exits):
        raise ValueError("Unbalanced fill quantities")
    if any(
        f.get("feeCurrency") not in (None, "", "USDT")
        for f in entries + exits + funding
    ):
        raise ValueError("Unsupported fee currency")
    gross = side * (value(exits) - value(entries))
    fees = sum(Decimal(f["execFee"]) for f in entries + exits)
    funding_cost = sum((Decimal(f["execFee"]) for f in funding), Decimal(0))
    net = gross - fees - funding_cost
    risk = item["risk"]
    initial = Decimal(risk["initial_risk"]) * qty / Decimal(risk["quantity"])
    entry = value(entries) / (qty * size)
    exit_price = value(exits) / (qty * size)
    reference = item.get("quote", {}).get("ask" if side == 1 else "bid")
    reason = item.get("close_reason") or exits[-1].get("stopOrderType")
    trigger = {"StopLoss": "stop", "TakeProfit": "target"}.get(reason)
    start_ms = min(int(f["execTime"]) for f in entries)
    end_ms = max(int(f["execTime"]) for f in exits)
    if (
        end_ms < start_ms
        or not all(
            x.is_finite()
            for x in (gross, fees, funding_cost, net, entry, exit_price, initial)
        )
        or min(initial, entry, exit_price) <= 0
    ):
        raise ValueError("Invalid execution ledger")
    return {
        "quantity": str(qty),
        "gross": str(gross),
        "fees": str(fees),
        "funding": str(funding_cost),
        "net": str(net),
        "net_r": str(net / initial),
        "exit_reason": reason,
        "initial_risk": str(initial),
        "entry_vwap": str(entry),
        "exit_vwap": str(exit_price),
        "entry_slippage_bps": str(side * (entry / Decimal(reference) - 1) * 10000)
        if reference
        else None,
        "exit_slippage_bps": str(
            side * (1 - exit_price / Decimal(risk[trigger])) * 10000
        )
        if trigger
        else None,
        "entry_fills": len(entries),
        "exit_fills": len(exits),
        "turnover": str(value(entries) + value(exits)),
        "opened_at": datetime.fromtimestamp(start_ms / 1000, UTC).isoformat(),
        "exit_at": datetime.fromtimestamp(end_ms / 1000, UTC).isoformat(),
        "holding_seconds": (end_ms - start_ms) / 1000,
    }


def close_position(path, venue, item, quantity, reason):
    if item.get("close_requested"):
        return item
    transition(
        path,
        item,
        "CLOSING",
        close_requested=True,
        close_reason=reason,
        close_started_at=utcnow().isoformat(),
    )
    try:
        order_id = venue.submit(
            "bac" + item["id"],
            "Sell" if item["side"] == "Buy" else "Buy",
            quantity,
            close=True,
        )
    except Exception:  # noqa: BLE001 - recover by client ID, never repeat a close
        return transition(path, item, "UNKNOWN", reason="CLOSE_NOT_CONFIRMED")
    return transition(path, item, "CLOSING", close_order_id=order_id)


def reconcile(settings, venue, *, close_reason=None, expected_id=None):
    path = settings.storage.database_path
    item = active(path)
    if not item or (expected_id and item["id"] != expected_id):
        return {"state": "IDLE"}
    if venue.rules.symbol != item["symbol"]:
        raise ValueError("Reconcile the active symbol first")
    if item["state"] == "PREPARING":
        if utcnow() >= datetime.fromisoformat(item["original"]["valid_until"]):
            return transition(path, item, "EXPIRED", reason="INTERRUPTED_BEFORE_SUBMIT")
        return item
    try:
        return inspect_order(path, venue, item, close_reason)
    except Conflict:
        raise
    except Exception:  # noqa: BLE001 - preserve the position lock on all adapter failures
        return transition(
            path, item, "RECOVERY_REQUIRED", reason="EXCHANGE_OR_DATA_UNAVAILABLE"
        )


def inspect_order(path, venue, item, close_reason):
    entry_link = "bae" + item["id"]
    close_link = "bac" + item["id"]
    order = venue.order(entry_link)
    start = int(datetime.fromisoformat(item["created"]).timestamp() * 1000) - 1000
    fills = merge_fills(path, item, venue.fills(start))
    pos = venue.position()
    now = utcnow()
    overdue = now >= datetime.fromisoformat(item["deadline"])
    filled = Decimal(pos["size"])
    risk = item["risk"]
    maximum = Decimal(risk["quantity"])
    related_id = item.get("order_id") or (order and order["orderId"])
    if order and (order["orderId"] != related_id or order["side"] != item["side"]):
        return transition(path, item, "RECOVERY_REQUIRED", reason="ORDER_MISMATCH")
    entries = []
    exits = []
    funding = []
    for f in sorted(fills, key=lambda x: int(x["execTime"])):
        if f["execType"] == "Funding":
            funding.append(f)
        elif f["execType"] != "Trade":
            return transition(
                path, item, "RECOVERY_REQUIRED", reason="UNEXPECTED_EXECUTION"
            )
        elif f["orderLinkId"] == entry_link or (
            related_id and f["orderId"] == related_id
        ):
            if f["side"] != item["side"] or Decimal(f["execQty"]) <= 0:
                return transition(
                    path, item, "RECOVERY_REQUIRED", reason="ENTRY_FILL_MISMATCH"
                )
            entries.append(f)
        elif (
            f["side"] != item["side"]
            and (
                f["orderLinkId"] == close_link
                or f["stopOrderType"]
                in ("StopLoss", "TakeProfit", "PartialStopLoss", "PartialTakeProfit")
            )
            and Decimal(f["closedSize"] or 0) == Decimal(f["execQty"])
        ):
            exits.append(f)
        else:
            return transition(
                path, item, "RECOVERY_REQUIRED", reason="UNATTRIBUTED_FILL"
            )
    bought = sum((Decimal(f["execQty"]) for f in entries), Decimal(0))
    sold = sum((Decimal(f["execQty"]) for f in exits), Decimal(0))
    reported = Decimal(order["cumExecQty"] or 0) if order else Decimal(0)
    if max(bought, reported, filled) > maximum or (
        filled and pos["side"] != item["side"]
    ):
        return transition(path, item, "RECOVERY_REQUIRED", reason="FOREIGN_POSITION")
    final = order and order["orderStatus"] in FINAL
    if not final and overdue and order and not item.get("cancel_requested"):
        transition(path, item, "CANCEL_PENDING", cancel_requested=True)
        venue.cancel(entry_link)
        return item
    if not filled:
        if final and reported == bought == sold and bought:
            first = min(int(f["execTime"]) for f in entries)
            last = max(int(f["execTime"]) for f in exits)
            funding = [f for f in funding if first <= int(f["execTime"]) <= last]
            return transition(
                path, item, "CLOSED", ledger=ledger(item, entries, exits, funding)
            )
        if (
            final
            and reported == bought == sold == 0
            and order["orderStatus"] != "Filled"
        ):
            return transition(
                path,
                item,
                "REJECTED" if order["orderStatus"] == "Rejected" else "CANCELLED",
            )
        return transition(
            path,
            item,
            "RECOVERY_REQUIRED" if overdue else "UNKNOWN",
            reason="WAITING_FOR_FILL_SYNC",
        )
    if filled != max(bought, reported) - sold:
        return transition(
            path,
            item,
            "RECOVERY_REQUIRED" if overdue else "UNKNOWN",
            reason="POSITION_MISMATCH",
        )
    if item.get("close_requested"):
        close = venue.order(close_link)
        if (
            (close and close["orderStatus"] in FINAL)
            or not close
            or now - datetime.fromisoformat(item["close_started_at"])
            > timedelta(seconds=30)
        ):
            return transition(
                path, item, "RECOVERY_REQUIRED", reason="CLOSE_UNRESOLVED"
            )
        return item
    protected = Decimal(pos.get("stopLoss") or 0) == Decimal(risk["stop"]) and Decimal(
        pos.get("takeProfit") or 0
    ) == Decimal(risk["target"])
    if not protected and (overdue or item.get("was_protected")):
        close_reason = "MISSING_PROTECTION"
    if now >= datetime.fromisoformat(item["holding"]):
        close_reason = "MAX_HOLDING"
    if close_reason:
        return close_position(path, venue, item, filled, close_reason)
    if not final:
        if overdue and (item.get("cancel_requested") or not order):
            return transition(
                path, item, "RECOVERY_REQUIRED", reason="CANCEL_UNRESOLVED"
            )
        return transition(path, item, "PARTIALLY_FILLED")
    if not protected:
        return transition(path, item, "PROTECTION_PENDING")
    if pos.get("markPrice"):
        mark = Decimal(pos["markPrice"])
        if mark.is_finite() and mark > 0:
            with database(path) as con:
                con.execute(
                    "INSERT OR IGNORE INTO position_samples(intent_id,at,mark) VALUES(?,?,?)",
                    (item["id"], now.isoformat(), str(mark)),
                )
    if item["state"] == "PROTECTED" and Decimal(item["filled"]) == filled:
        return item
    return transition(
        path, item, "PROTECTED", was_protected=True, filled=str(filled), reason=None
    )
