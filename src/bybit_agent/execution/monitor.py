"""Poll independently of slow agent reviews. Only transition against the captured intent."""

import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from bybit_agent.agent.review import review_position
from bybit_agent.execution.engine import reconcile
from bybit_agent.storage.intents import active
from bybit_agent.storage.operations import claim, finish_event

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


def monitor(settings, venue, item, emit):
    path = settings.storage.database_path
    if item["state"] in TERMINAL:
        return summary(item)
    ident = item["id"]
    pending = None
    review_ms = None
    failures = 0
    last = None
    with ThreadPoolExecutor(max_workers=1) as pool:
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
            if state in TERMINAL:
                return summary(item)
            failures = failures + 1 if state == "RECOVERY_REQUIRED" else 0
            if failures >= 3:
                return summary(item)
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
