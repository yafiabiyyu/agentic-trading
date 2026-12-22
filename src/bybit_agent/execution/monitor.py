"""Poll independently of slow agent reviews. Only transition against the captured intent."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from bybit_agent.agent.review import review_position
from bybit_agent.exchange.demo import DemoReader
from bybit_agent.execution.engine import reconcile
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
            )
        }
    return public


def sample_equity(settings, markets, ident):
    """Use a separate HTTP client so wallet latency never delays protective checks."""
    path = settings.storage.database_path
    reader = DemoReader(settings, markets_from=markets)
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
    with ThreadPoolExecutor(max_workers=2) as pool:
        while True:
            reason = None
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
                pending = None
            item = reconcile(settings, venue, close_reason=reason, expected_id=ident)
            state = item["state"]
            if state != last:
                emit(summary(item))
                last = state
            failures = failures + 1 if state == "RECOVERY_REQUIRED" else 0
            if state in TERMINAL or failures >= 3:
                if pending:
                    finish_event(
                        path,
                        "review",
                        item["symbol"],
                        review_ms,
                        {"status": "SUPERSEDED"},
                    )
                return summary(item)
            if sampling and sampling.done():
                try:
                    if sampling.result():
                        emit({"intent": ident, "status": "DAILY_LOSS_LIMIT"})
                except Exception as exc:  # noqa: BLE001 - keep protection polling active
                    emit(
                        {
                            "intent": ident,
                            "status": "SAMPLE_FAILED",
                            "error_type": type(exc).__name__,
                        }
                    )
                sampling = None
            if (
                state == "PROTECTED"
                and not sampling
                and hasattr(venue, "equity_sample")
                and time.monotonic() >= next_sample
            ):
                next_sample = time.monotonic() + 30
                sampling = pool.submit(sample_equity, settings, venue.client, ident)
            if state == "PROTECTED" and not pending:
                now = time.time()
                close_ms = int(now // 900) * 900000
                if (
                    now >= close_ms / 1000 + settings.schedule.close_buffer_seconds
                    and close_ms / 1000
                    > datetime.fromisoformat(item["created"]).timestamp()
                    and claim(path, "review", item["symbol"], close_ms)
                ):
                    review_ms = close_ms
                    pending = pool.submit(review_position, settings, item.copy())
            delay = (
                settings.execution.position_poll_seconds
                if state == "PROTECTED"
                else settings.execution.pending_poll_seconds
            )
            time.sleep(delay * 2**failures)


def resume(settings, venue, emit):
    return monitor(
        settings,
        venue,
        active(settings.storage.database_path) or {"state": "IDLE"},
        emit,
    )
