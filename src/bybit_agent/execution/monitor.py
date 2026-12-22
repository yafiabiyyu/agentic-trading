"""Poll independently of slow agent reviews. Only transition against the captured intent."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from bybit_agent.agent.review import review_position
from bybit_agent.exchange.demo import WalletReader
from bybit_agent.exchange.private_stream import notifications
from bybit_agent.execution.engine import reconcile
from bybit_agent.storage.control import alert, beat, private_pause
from bybit_agent.storage.database import database
from bybit_agent.storage.intents import active
from bybit_agent.storage.operations import claim, daily_limit, finish_event

TERMINAL = {"IDLE", "CLOSED", "CANCELLED", "REJECTED", "EXPIRED"}


def summary(item):
    public = {
        k: item[k]
        for k in (
            "id",
            "state",
            "symbol",
            "decision_id",
            "reason",
            "close_reason",
            "ledger",
            "actual",
            "reasons",
        )
        if k in item
    }
    if item.get("risk"):
        public["sizing"] = {
            k: item["risk"][k]
            for k in (
                "reference_notional",
                "quantity",
                "notional",
                "reference_leverage",
                "max_leverage",
                "exchange_leverage",
                "effective_leverage",
                "estimated_margin",
                "stress_loss",
                "funding_reserve",
                "initial_risk",
                "budget",
            )
            if k in item["risk"]
        }
    return public


def sample_equity(settings, reader, ident):
    """Use a separate HTTP client so wallet latency never delays protective checks."""
    path = settings.storage.database_path
    equity, observed = reader.equity_sample()
    if (
        not -1
        <= (datetime.now(UTC) - observed).total_seconds()
        <= settings.analysis.max_quote_age_seconds
    ):
        raise ValueError("Stale wallet sample")
    with database(path) as con:
        con.execute(
            "INSERT OR IGNORE INTO position_samples(intent_id,at,equity) VALUES(?,?,?)",
            (ident, observed.isoformat(), str(equity)),
        )
    beat(path, "wallet", intent=ident)
    return daily_limit(path, observed, equity, settings.risk.daily_loss_equity_fraction)


def monitor(settings, venue, item, emit):
    path = settings.storage.database_path
    if item["state"] in TERMINAL:
        return summary(item)
    ident = item["id"]
    pending = None
    review_ms = None
    failures = 0
    last = None
    sampling = None
    next_sample = 0
    wallet = None
    force = None
    with (
        ThreadPoolExecutor(max_workers=2) as pool,
        notifications(settings, venue, sleep=time.sleep) as wait,
    ):
        while True:
            if pause := private_pause(path):
                beat(
                    path,
                    "supervisor",
                    intent=ident,
                    state="BYBIT_PRIVATE_COOLDOWN",
                    resume_in_seconds=round(pause),
                )
                if last != "BYBIT_PRIVATE_COOLDOWN":
                    emit(
                        {
                            "intent": ident,
                            "status": "BYBIT_PRIVATE_COOLDOWN",
                            "resume_in_seconds": round(pause),
                        }
                    )
                    last = "BYBIT_PRIVATE_COOLDOWN"
                time.sleep(min(5, pause))
                continue
            reason = None
            expiry = None
            if pending and pending.done():
                try:
                    result = pending.result()
                except Exception:  # noqa: BLE001 - a failed review must not stop protection polling
                    result = {"status": "REVIEW_FAILED"}
                review = {"status": result["status"]}
                if result.get("review"):
                    review["action"] = result["review"]["action"]
                if result.get("error_type"):
                    review["error_type"] = result["error_type"]
                finish_event(path, "review", item["symbol"], review_ms, review)
                emit(
                    {
                        "intent": ident,
                        "review": result["status"],
                        "action": result.get("review", {}).get("action"),
                    }
                )
                if (
                    result["status"] == "SUCCEEDED"
                    and result["review"]["action"] == "CLOSE"
                    and datetime.now(UTC)
                    < datetime.fromisoformat(result["valid_until"])
                ):
                    reason = "AGENT_CLOSE"
                    expiry = datetime.fromisoformat(result["valid_until"])
                pending = None
            if sampling and sampling.done():
                try:
                    if sampling.result():
                        force = "DAILY_LOSS_LIMIT"
                        emit(alert(path, force, ident))
                    elif getattr(wallet, "margin_breach", False):
                        force = "CROSS_MARGIN_USAGE"
                        emit(alert(path, force, ident))
                except Exception as exc:  # noqa: BLE001 - independent sample
                    emit(alert(path, "SAMPLE_FAILED", ident, type(exc).__name__))
                sampling = None
            before = datetime.now(UTC)
            item = reconcile(
                settings,
                venue,
                close_reason=force or reason,
                expected_id=ident,
                valid_until=None if force else expiry,
            )
            state = item["state"]
            elapsed = (datetime.now(UTC) - before).total_seconds()
            beat(
                path,
                "supervisor",
                intent=ident,
                state=state,
                latency_seconds=round(elapsed, 3),
            )
            if state != last:
                emit(summary(item))
                if state == "CLOSING" and item.get("close_reason") in {
                    "MISSING_PROTECTION",
                    "POST_FILL_RISK",
                    "EMERGENCY",
                }:
                    emit(alert(path, item["close_reason"], ident))
                last = state
            failures = failures + 1 if state == "RECOVERY_REQUIRED" else 0
            if failures in (1, 3) or (failures and failures % 30 == 0):
                emit(alert(path, "RECOVERY_REQUIRED", ident, item.get("reason")))
            if state in TERMINAL:
                if pending:
                    finish_event(
                        path,
                        "review",
                        item["symbol"],
                        review_ms,
                        {"status": "SUPERSEDED"},
                    )
                if state == "CLOSED" and hasattr(venue, "transactions"):
                    from bybit_agent.execution.audit import check_ledger

                    try:
                        audit = check_ledger(path, venue, item)
                        emit(audit)
                    except Exception:  # noqa: BLE001 - pause on unverifiable ledger
                        audit = {"status": "UNAVAILABLE"}
                    if audit["status"] != "MATCHED":
                        emit(alert(path, "LEDGER_UNVERIFIED", ident, audit["status"]))
                return summary(item)
            if (
                state in {"PROTECTED", "PARTIALLY_FILLED", "RECOVERY_REQUIRED"}
                and not sampling
                and not force
                and not private_pause(path)
                and hasattr(venue, "equity_sample")
                and time.monotonic() >= next_sample
            ):
                next_sample = time.monotonic() + 30
                wallet = wallet or WalletReader(settings)
                sampling = pool.submit(sample_equity, settings, wallet, ident)
            if state == "PROTECTED" and not pending and not force:
                now = time.time()
                close_ms = int(now // 900) * 900000
                if (
                    now >= close_ms / 1000 + settings.schedule.close_buffer_seconds
                    and close_ms / 1000
                    > datetime.fromisoformat(item["created"]).timestamp()
                    and claim(path, "review", item["symbol"], close_ms)
                ):
                    review_ms = close_ms
                    pending = pool.submit(
                        review_position, settings, {**item, "review_close_ms": close_ms}
                    )
            delay = (
                settings.execution.position_poll_seconds
                if state == "PROTECTED"
                else settings.execution.pending_poll_seconds
            )
            if failures:
                time.sleep(min(10, delay * 2 ** min(failures, 3)))
            else:
                wait(max(0.2, delay - elapsed))


def resume(settings, venue, emit):
    return monitor(
        settings,
        venue,
        active(settings.storage.database_path) or {"state": "IDLE"},
        emit,
    )
