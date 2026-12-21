"""15-minute close events with durable, at-most-once analysis per symbol."""

import asyncio
import time

from bybit_agent.agent.analysis import analyze_snapshot
from bybit_agent.agent.factory import validate_llm_settings
from bybit_agent.domain.trading import Decision
from bybit_agent.evaluation.replay import replay
from bybit_agent.exchange.bybit_ccxt import BybitReader
from bybit_agent.exchange.demo import DemoBroker
from bybit_agent.execution.engine import preflight, submit_entry
from bybit_agent.execution.monitor import monitor, resume, summary
from bybit_agent.market.snapshots import collect_snapshot
from bybit_agent.market.universe import scan
from bybit_agent.storage.database import save_snapshot
from bybit_agent.storage.intents import active
from bybit_agent.storage.operations import claim, finish_event, recover

PERIOD = 900_000


def for_symbol(settings, symbol):
    return settings.model_copy(
        update={"exchange": settings.exchange.model_copy(update={"symbol": symbol})}
    )


def cycle(
    settings, close_ms, *, scanner=False, demo=False, confirmed=False, emit=print
):
    path = settings.storage.database_path
    if demo:
        current = active(path)
        if current:
            scoped = for_symbol(settings, current["symbol"])
            return [resume(scoped, DemoBroker(scoped, confirmed=confirmed), emit)]
    validate_llm_settings(settings)
    symbols = (
        [c["symbol"] for c in scan(settings, BybitReader(settings).client)]
        if scanner
        else [settings.exchange.symbol]
    )
    results = []
    for symbol in symbols:
        scoped = for_symbol(settings, symbol)
        if not claim(path, "entry", symbol, close_ms):
            results.append({"symbol": symbol, "status": "DUPLICATE"})
            continue
        event = {"symbol": symbol, "close_ms": close_ms, "status": "FAILED"}
        try:
            if demo:
                venue = DemoBroker(scoped, confirmed=confirmed)
                check = preflight(scoped, venue, record=True)
                if not check["ready"]:
                    event.update(status="BLOCKED", reasons=check["reasons"])
                    continue
            reader = BybitReader(scoped)
            reader.market()
            snap = collect_snapshot(reader, path)
            if snap.frames["15m"].candles[-1].timestamp_ms + PERIOD != close_ms:
                event.update(status="MISSED")
                continue
            sid = save_snapshot(path, snap)
            out = asyncio.run(analyze_snapshot(scoped, sid))
            d = Decision.model_validate(out["decision"])
            event.update(status="SUCCEEDED", decision_id=d.decision_id, action=d.action)
            if demo and d.action != "WAIT":
                intent = submit_entry(scoped, venue, d)
                emit(summary(intent))
                event["execution"] = monitor(scoped, venue, intent, emit)
                break
        except Exception as exc:  # noqa: BLE001 - isolate per-symbol errors without logging raw responses
            event.update(status="FAILED", error_type=type(exc).__name__)
            if demo and active(path):
                event.update(status="RECOVERY_REQUIRED")
                break
        finally:
            finish_event(path, "entry", symbol, close_ms, event)
            results.append(event)
    return results


def schedule(
    settings,
    *,
    scanner=False,
    demo=False,
    confirmed=False,
    continuous=False,
    paper=False,
    emit=print,
):
    if demo and not (settings.execution.demo_enabled and confirmed):
        raise ValueError("Set demo_enabled and pass --confirm-demo for Demo execution")
    path = settings.storage.database_path
    recover(path)
    client = BybitReader(settings).client
    buffer = settings.schedule.close_buffer_seconds * 1000
    failures = 0
    while True:
        try:
            if demo and active(path):
                # Resume monitoring even when LLM or public clock is unavailable.
                events = cycle(settings, 0, demo=True, confirmed=confirmed, emit=emit)
            else:
                now = client.fetch_time()
                close_ms = now // PERIOD * PERIOD
                if now < close_ms + buffer:
                    time.sleep((close_ms + buffer - now) / 1000)
                events = cycle(
                    settings,
                    close_ms,
                    scanner=scanner,
                    demo=demo,
                    confirmed=confirmed,
                    emit=emit,
                )
            emit({"events": events})
            if paper:
                batch = replay(settings, None if scanner else settings.exchange.symbol)
                emit(
                    {
                        "paper_experiment": batch["experiment"],
                        "decisions": len(batch["results"]),
                    }
                )
            if any(
                e.get("state") == "RECOVERY_REQUIRED"
                or e.get("status") == "RECOVERY_REQUIRED"
                or e.get("execution", {}).get("state") == "RECOVERY_REQUIRED"
                for e in events
            ):
                raise ValueError(
                    "RECOVERY_REQUIRED: inspect and reconcile the active intent"
                )
            if not continuous:
                return events
            failures = 0
            now = client.fetch_time()
            time.sleep(((now // PERIOD + 1) * PERIOD + buffer - now) / 1000)
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001 - bounded retry at the process boundary
            failures += 1
            if not continuous or failures >= 3:
                raise ValueError(
                    "Scheduler interrupted: " + type(exc).__name__
                ) from None
            emit({"status": "RETRY", "type": type(exc).__name__})
            time.sleep(2**failures)
