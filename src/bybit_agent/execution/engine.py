"""Drive one Demo intent. Acknowledgements and empty positions never prove fills."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

from bybit_agent.domain.trading import Decision
from bybit_agent.execution.fills import Mismatch, attempts, collect, sum_qty
from bybit_agent.risk.engine import assess, readiness
from bybit_agent.risk.postfill import exposure
from bybit_agent.storage.control import entry_blocked, mode
from bybit_agent.storage.database import database
from bybit_agent.storage.intents import (
    Conflict,
    active,
    reserve,
    transition,
)
from bybit_agent.storage.operations import daily_remaining, encode

FINAL = {"Filled", "Cancelled", "PartiallyFilledCanceled", "Rejected", "Deactivated"}


def utcnow():
    return datetime.now(UTC)


def apply_daily_budget(settings, account, now, record):
    age = (now - account.observed_at).total_seconds()
    account.daily_remaining = daily_remaining(
        settings.storage.database_path,
        now,
        account.equity,
        settings.risk.daily_loss_equity_fraction,
        record=record and -1 <= age <= settings.analysis.max_quote_age_seconds,
    )
    account.daily_blocked = account.daily_remaining <= 0


def preflight(settings, venue, *, record=False):
    account, quote = venue.account_quote()
    now = utcnow()
    path = settings.storage.database_path
    apply_daily_budget(settings, account, now, record)
    reasons = readiness(settings, account, quote, now)
    if block := entry_blocked(path):
        reasons.append(block)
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
    apply_daily_budget(settings, account, now, record_daily)
    verdict = assess(settings, decision, venue.rules, account, quote, now)
    if block := entry_blocked(path):
        verdict.allowed = False
        verdict.reasons.append(block)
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
        "market": venue.rules.model_dump(mode="json"),
        "original": decision.model_dump(mode="json"),
    }
    reserve(path, item)
    if (
        entry_blocked(path)
        or not assess(settings, decision, venue.rules, account, quote, utcnow()).allowed
    ):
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
        costs={
            "fee": str(settings.risk.fee_bps),
            "min_rr": str(settings.risk.min_reward_risk),
            "slip": str(settings.risk.slippage_bps),
            "deviation": str(settings.analysis.max_entry_deviation_fraction),
            "gap": str(settings.risk.gap_stress_bps),
            "cap": str(settings.risk.max_notional_equity_fraction),
            "stress_budget": str(
                min(
                    account.daily_remaining,
                    account.equity * settings.risk.stress_equity_fraction,
                )
            ),
        },
    )
    if (
        entry_blocked(path)
        or not assess(settings, decision, venue.rules, account, quote, utcnow()).allowed
    ):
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
    trigger_type = exits[-1].get("stopOrderType")
    reason = (
        trigger_type
        if trigger_type
        in ("StopLoss", "TakeProfit", "PartialStopLoss", "PartialTakeProfit")
        else item.get("close_reason")
    )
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
    previous = attempts(item)
    link = "bac" + (uuid4().hex if previous else item["id"])
    stamp = utcnow().isoformat()
    new = {"link": link, "at": stamp, "quantity": str(quantity)}
    transition(
        path,
        item,
        "CLOSING",
        close_requested=True,
        close_reason=reason,
        close_started_at=stamp,
        close_attempts=previous + [new],
        close_order_id=None,
        reason=None,
    )
    try:
        order_id = venue.submit(
            link, "Sell" if item["side"] == "Buy" else "Buy", quantity, close=True
        )
    except Exception:  # noqa: BLE001 - ambiguous POST, never replay
        return transition(path, item, "UNKNOWN", reason="CLOSE_NOT_CONFIRMED")
    if (
        not order_id
        or order_id == item.get("order_id")
        or any(a.get("order_id") == order_id for a in previous)
    ):
        return recovery(path, item, "DUPLICATE_OR_MISSING_CLOSE_ID")
    return transition(
        path,
        item,
        "CLOSING",
        close_order_id=order_id,
        close_attempts=previous + [{**new, "order_id": order_id}],
    )


def reconcile(
    settings, venue, *, close_reason=None, expected_id=None, valid_until=None
):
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
        return inspect_order(settings, venue, item, close_reason, valid_until)
    except Conflict:
        raise
    except Mismatch as exc:
        return recovery(path, item, str(exc))
    except Exception:  # noqa: BLE001 - hold lock and keep supervising
        return recovery(path, item, "EXCHANGE_OR_DATA_UNAVAILABLE")


def recovery(path, item, reason):
    if item["state"] == "RECOVERY_REQUIRED" and item.get("reason") == reason:
        return item
    return transition(path, item, "RECOVERY_REQUIRED", reason=reason)


def safety_reason(path, item, protected, now):
    control = mode(path)
    if control == "EMERGENCY":
        return "EMERGENCY"
    if control == "CLOSE_ONLY":
        return "CLOSE_ONLY"
    if not protected and (
        item.get("was_protected") or now >= datetime.fromisoformat(item["deadline"])
    ):
        return "MISSING_PROTECTION"
    if now >= datetime.fromisoformat(item["holding"]):
        return "MAX_HOLDING"
    return None


def residual(settings, venue, item, filled, exits, final):
    path = settings.storage.database_path
    previous = attempts(item)
    last = previous[-1]
    close = venue.order(last["link"])
    if not close or (last.get("order_id") and close["orderId"] != last["order_id"]):
        return recovery(path, item, "CLOSE_UNRESOLVED")
    if close.get("orderLinkId", last["link"]) != last["link"] or any(
        close["orderId"] == p.get("order_id") for p in previous[:-1]
    ):
        return recovery(path, item, "CLOSE_ORDER_MISMATCH")
    if close["orderStatus"] not in FINAL:
        if utcnow() - datetime.fromisoformat(last["at"]) > timedelta(seconds=30):
            return recovery(path, item, "CLOSE_UNRESOLVED")
        return item
    executed = sum_qty(
        f
        for f in exits
        if f.get("orderLinkId") == last["link"] and f["orderId"] == close["orderId"]
    )
    if (
        not final
        or close.get("reduceOnly") is not True
        or close.get("side") != ("Sell" if item["side"] == "Buy" else "Buy")
        or executed != Decimal(close["cumExecQty"])
        or executed <= 0
        or filled + executed != Decimal(last.get("quantity", 0))
        or len(previous) >= settings.execution.max_close_attempts
    ):
        return recovery(path, item, "RESIDUAL_UNVERIFIED_OR_LIMIT")
    return close_position(path, venue, item, filled, item["close_reason"])


def inspect_order(settings, venue, item, close_reason, valid_until):
    path = settings.storage.database_path
    entry_link = "bae" + item["id"]
    pos = venue.position()
    filled = Decimal(pos["size"])
    risk = item["risk"]
    maximum = Decimal(risk["quantity"])
    if filled < 0 or filled > maximum or (filled and pos["side"] != item["side"]):
        raise Mismatch("FOREIGN_POSITION")
    protected = Decimal(pos.get("stopLoss") or 0) == Decimal(risk["stop"]) and Decimal(
        pos.get("takeProfit") or 0
    ) == Decimal(risk["target"])
    checked = utcnow()
    previous_owned = bool(
        filled
        and item.get("was_protected")
        and filled == Decimal(item["filled"])
        and not item.get("close_requested")
    )
    if (
        filled
        and item.get("position_created")
        and item["position_created"] != pos.get("createdTime")
    ):
        raise Mismatch("POSITION_REPLACED")
    if previous_owned and (
        item.get("position_seq") is not None and item["position_seq"] != pos.get("seq")
    ):
        raise Mismatch("POSITION_REPLACED")
    # Previously attributed size + same position. Do not wait for execution history in an emergency.
    reason = safety_reason(path, item, protected, checked)
    if close_reason in {"DAILY_LOSS_LIMIT", "CROSS_MARGIN_USAGE"}:
        reason = reason or close_reason
    if previous_owned and reason:
        return close_position(path, venue, item, filled, reason)
    order = venue.order(entry_link)
    related_id = item.get("order_id") or (order and order["orderId"])
    if order and (
        order["orderId"] != related_id
        or order["side"] != item["side"]
        or order.get("orderLinkId", entry_link) != entry_link
    ):
        raise Mismatch("ORDER_MISMATCH")
    final = bool(order and order["orderStatus"] in FINAL)
    reported = Decimal(order["cumExecQty"] or 0) if order else Decimal(0)
    if not 0 <= reported <= maximum:
        raise Mismatch("ORDER_QUANTITY_MISMATCH")
    overdue = utcnow() >= datetime.fromisoformat(item["deadline"])
    if (
        not final
        and order
        and (overdue or mode(path) == "EMERGENCY")
        and not item.get("cancel_requested")
    ):
        transition(path, item, "CANCEL_PENDING", cancel_requested=True)
        venue.cancel(entry_link)
        return item
    if (
        filled
        and protected
        and hasattr(venue, "protection")
        and not item.get("close_requested")
    ):
        protected = venue.protection(entry_link, pos)
    # No emergency close of an unaffiliated or ambiguous position.
    reason = safety_reason(path, item, protected, utcnow())
    if (
        filled
        and reason
        and not item.get("close_requested")
        and (previous_owned or (final and reported == filled))
    ):
        return close_position(path, venue, item, filled, reason)
    start = int(datetime.fromisoformat(item["created"]).timestamp() * 1000) - 1000
    # Preserve the first page of history locally, then overlap on long holds.
    if item.get("was_protected") and item.get("last_execution_ms"):
        start = max(start, int(utcnow().timestamp() * 1000) - 6 * 86_400_000)
    entries, exits, funding = collect(path, venue, item, related_id, start)
    bought, sold = sum_qty(entries), sum_qty(exits)
    now = utcnow()
    overdue = now >= datetime.fromisoformat(item["deadline"])
    if not filled:
        if final and reported == bought == sold and bought:
            last = max(int(f["execTime"]) for f in exits)
            funding = [f for f in funding if int(f["execTime"]) <= last]
            result = ledger(item, entries, exits, funding)
            return transition(path, item, "CLOSED", ledger=result, reason=None)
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
        if overdue:
            return recovery(path, item, "WAITING_FOR_FILL_SYNC")
        return transition(path, item, "UNKNOWN", reason="WAITING_FOR_FILL_SYNC")
    if filled != bought - sold or (order and reported != bought):
        if overdue:
            return recovery(path, item, "POSITION_MISMATCH")
        return transition(path, item, "UNKNOWN", reason="POSITION_MISMATCH")
    if item.get("close_requested"):
        return residual(settings, venue, item, filled, exits, final)
    actual = exposure(settings, venue.rules, item, entries, filled)
    reason = safety_reason(path, item, protected, now)
    if actual["breach"]:
        reason = reason or "POST_FILL_RISK"
    if close_reason and (not valid_until or now < valid_until):
        reason = reason or close_reason
    if reason:
        if actual != item.get("actual"):
            transition(path, item, item["state"], actual=actual)
        return close_position(path, venue, item, filled, reason)
    if not final:
        if overdue:
            return recovery(path, item, "CANCEL_UNRESOLVED")
        return transition(path, item, "PARTIALLY_FILLED", actual=actual)
    if not protected:
        return transition(path, item, "PROTECTION_PENDING", actual=actual)
    if pos.get("markPrice"):
        mark = Decimal(pos["markPrice"])
        if mark.is_finite() and mark > 0:
            with database(path) as con:
                con.execute(
                    "INSERT OR IGNORE INTO position_samples(intent_id,at,mark) VALUES(?,?,?)",
                    (item["id"], checked.isoformat(), str(mark)),
                )
    if (
        item["state"] == "PROTECTED"
        and item.get("actual") == actual
        and Decimal(item["filled"]) == filled
    ):
        return item
    return transition(
        path,
        item,
        "PROTECTED",
        was_protected=True,
        filled=str(filled),
        actual=actual,
        position_created=pos.get("createdTime"),
        position_seq=pos.get("seq"),
        last_execution_ms=max(int(f["execTime"]) for f in entries),
        order_id=related_id,
        reason=None,
    )
