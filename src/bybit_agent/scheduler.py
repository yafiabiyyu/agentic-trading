"""15-minute close events with durable, at-most-once analysis per symbol."""

import asyncio
import time
from contextlib import contextmanager

from bybit_agent.agent.analysis import (
    AnalysisError,
    analyze_snapshot,
    quiet_provider_logs,
)
from bybit_agent.agent.factory import validate_llm_settings
from bybit_agent.diagnostics import error_details
from bybit_agent.domain.trading import Decision
from bybit_agent.evaluation.replay import replay
from bybit_agent.exchange.bybit_ccxt import BybitReader, BybitReadLimit
from bybit_agent.exchange.demo import DemoBroker, DemoReader
from bybit_agent.execution.engine import preflight, submit_entry
from bybit_agent.execution.monitor import monitor, resume, summary
from bybit_agent.market.snapshots import collect_snapshot
from bybit_agent.market.universe import scan
from bybit_agent.opportunities import Candidate, choose
from bybit_agent.storage.control import alert, beat, entry_blocked
from bybit_agent.storage.database import save_snapshot
from bybit_agent.storage.intents import active, recovery_input
from bybit_agent.storage.operations import claim, finish_event, recover

PERIOD = 900_000


def for_symbol(settings, symbol):
    return settings.model_copy(
        update={"exchange": settings.exchange.model_copy(update={"symbol": symbol})}
    )


@contextmanager
def entry_event(settings, close_ms, mode, *, kind="entry", experiment=None):
    """Keep the same durable symbol/close claim across polling and streaming."""
    path = settings.storage.database_path
    symbol = settings.exchange.symbol
    event = {"symbol": symbol, "close_ms": close_ms, "mode": mode}
    if experiment:
        event["experiment"] = experiment
    if not claim(path, kind, symbol, close_ms, initial=event):
        yield {**event, "status": "DUPLICATE"}
        return
    event.update(status="FAILED", stage="market")
    try:
        yield event
    except (KeyboardInterrupt, asyncio.CancelledError):
        event["status"] = "INTERRUPTED"
        raise
    except Exception as exc:  # noqa: BLE001 - isolate per-symbol failures without raw data
        event.update(status="FAILED", **error_details(exc))
        if isinstance(exc, AnalysisError) and exc.error_code:
            event["error_code"] = exc.error_code
            event.update(exc.provider_details)
            if exc.run_id:
                event["run_id"] = exc.run_id
        if mode == "demo" and active(path):
            event["status"] = "RECOVERY_REQUIRED"
    else:
        event.pop("stage", None)
    finally:
        finish_event(path, kind, symbol, close_ms, event)


def record_read_counts(event, reader):
    for key in ("read_retries", "clock_resyncs"):
        if count := getattr(reader.client, key, 0):
            event[key] = count


def check_preflight(settings, reader, event, *, record):
    event["stage"] = "preflight"
    try:
        return preflight(settings, reader, record=record)
    finally:
        record_read_counts(event, reader)


async def candle_snapshot(settings, event, reader):
    path = settings.storage.database_path
    event["stage"] = "snapshot"
    snap = await asyncio.to_thread(collect_snapshot, reader, path)
    record_read_counts(event, reader)
    if snap.frames["15m"].candles[-1].timestamp_ms + PERIOD != event["close_ms"]:
        event["status"] = "MISSED"
        return None
    if event.get("mode") in {"demo", "preview"} and hasattr(snap, "cutoff"):
        if (
            snap.cutoff.timestamp() - event["close_ms"] / 1000
            > settings.execution.max_signal_age_seconds
        ):
            event.update(status="BLOCKED", reasons=["STALE_EVENT"])
            return None
        event["entry_deadline_ms"] = (
            event["close_ms"] + settings.execution.max_signal_age_seconds * 1000
        )
    event["stage"] = "save_snapshot"
    return await asyncio.to_thread(save_snapshot, path, snap)


async def analyze_candle(
    settings, event, *, reader=None, markets_from=None, sid=None, prefetch=False
):
    """Keep all REST I/O off the WebSocket loop. Only closed bars reach Agno."""
    if sid is None:
        if reader is None:
            reader = BybitReader(settings, markets_from=markets_from)
            await asyncio.to_thread(reader.market)
        sid = await candle_snapshot(settings, event, reader)
        if sid is None:
            return None
    event["stage"] = "analysis"
    out = await analyze_snapshot(settings, sid, prefetch=prefetch)
    event["stage"] = "decision"
    decision = Decision.model_validate(out["decision"])
    if decision.symbol != settings.exchange.symbol or decision.snapshot_id != sid:
        raise ValueError("Decision source mismatch")
    event.update(
        status="SUCCEEDED", decision_id=decision.decision_id, action=decision.action
    )
    return decision


async def analyze_shortlist(
    settings, close_ms, rows, markets, preview, experiment=None
):
    # Serialize exchange requests but overlap independent LLM calls within the plan TTL.
    reads = asyncio.Lock()
    workers = asyncio.Semaphore(settings.schedule.analysis_concurrency)
    pause = asyncio.Event()

    async def analyze(row):
        scoped = for_symbol(settings, row["symbol"])
        async with workers:
            with entry_event(
                scoped,
                close_ms,
                "preview" if preview else "demo",
                kind="preview" if preview else "entry",
                experiment=experiment,
            ) as event:
                item = Candidate(scoped, row, event)
                if event["status"] == "DUPLICATE":
                    return item
                async with reads:
                    if pause.is_set():
                        event.update(status="BLOCKED", reasons=["SCAN_PAUSED"])
                        return item
                    try:
                        item.reader = await asyncio.to_thread(
                            DemoReader, scoped, markets_from=markets
                        )
                        check = await asyncio.to_thread(
                            check_preflight,
                            scoped,
                            item.reader,
                            event,
                            record=not preview,
                        )
                        if not check["ready"]:
                            event.update(status="BLOCKED", reasons=check["reasons"])
                            return item
                        sid = await candle_snapshot(scoped, event, item.reader)
                    except BybitReadLimit:
                        pause.set()
                        raise
                if sid is not None:
                    item.decision = await analyze_candle(
                        scoped,
                        event,
                        sid=sid,
                        prefetch=settings.schedule.prefetch_evidence,
                    )
            return item

    # Keep the shared loggers disabled until every overlapping analysis has finished.
    with quiet_provider_logs():
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(analyze(row)) for row in rows]
    return [task.result() for task in tasks]


def execute(settings, decision, markets, event, confirmed, emit):
    if cutoff := event.get("entry_deadline_ms"):
        from datetime import UTC, datetime

        deadline = datetime.fromtimestamp(cutoff / 1000, UTC)
        if datetime.now(UTC) >= deadline:
            event["execution"] = {"state": "REJECTED", "reasons": ["STALE_EVENT"]}
            return
        decision = decision.model_copy(
            update={"valid_until": min(deadline, decision.valid_until)}
        )
    event["stage"] = "entry"
    venue = DemoBroker(settings, confirmed=confirmed, markets_from=markets)
    intent = submit_entry(settings, venue, decision)
    emit(summary(intent))
    event["stage"] = "monitor"
    event["execution"] = monitor(settings, venue, intent, emit)
    event["execution_status"] = event["execution"]["state"]


def ranked_cycle(
    settings, close_ms, rows, markets, *, preview, confirmed, emit, experiment=None
):
    path = settings.storage.database_path
    mode = "preview" if preview else "demo"
    kind = "ranking_preview" if preview else "ranking"
    items = []
    # A second scan of the same close must not submit a different pair after a restart.
    with entry_event(
        for_symbol(settings, "*"), close_ms, mode, kind=kind, experiment=experiment
    ) as batch:
        if batch["status"] == "DUPLICATE":
            return [batch]
        if rows is None:
            batch["stage"] = "scan"
            rows = scan(settings, markets)
        batch.update(stage="shortlist", candidates=[row["symbol"] for row in rows])
        emit({"shortlist": batch["candidates"], "mode": mode})
        items = asyncio.run(
            analyze_shortlist(settings, close_ms, rows, markets, preview, experiment)
        )
        batch["stage"] = "risk"
        try:
            if any(
                item.event.get("error_type") == "RateLimitExceeded" for item in items
            ):
                batch.update(status="BLOCKED", reasons=["READ_LIMIT"])
                winner = None
            else:
                winner = choose(settings, items, batch, preview=preview)
        finally:
            for item in items:
                if item.event["status"] != "DUPLICATE":
                    if item.reader is not None:
                        record_read_counts(item.event, item.reader)
                    finish_event(
                        path,
                        "preview" if preview else "entry",
                        item.settings.exchange.symbol,
                        close_ms,
                        item.event,
                    )
        batch.pop("stage", None)
        finish_event(path, kind, "*", close_ms, batch)
        emit({"opportunity_ranking": dict(batch)})
        if winner and not preview:
            batch["stage"] = "close_check"
            batch["entry_deadline_ms"] = winner.event.get("entry_deadline_ms")
            now = markets.fetch_time()
            if now // PERIOD * PERIOD != close_ms:
                batch["execution"] = {"state": "REJECTED", "reasons": ["CANDLE_ROLLED"]}
            elif now - close_ms > settings.execution.max_signal_age_seconds * 1000:
                batch["execution"] = {"state": "REJECTED", "reasons": ["STALE_EVENT"]}
            else:
                execute(
                    winner.settings,
                    winner.decision,
                    winner.reader.client,
                    batch,
                    confirmed,
                    emit,
                )
            winner.event["execution"] = batch["execution"]
            winner.event["execution_status"] = batch["execution_status"] = batch[
                "execution"
            ]["state"]
            finish_event(path, "entry", winner.decision.symbol, close_ms, winner.event)
    return [item.event for item in items] + [batch]


def cycle(
    settings,
    close_ms,
    *,
    scanner=False,
    demo=False,
    confirmed=False,
    emit=print,
    preview_ranking=False,
    experiment=None,
):
    path = settings.storage.database_path
    if preview_ranking and (demo or confirmed or not scanner):
        raise ValueError("Ranking preview requires read-only scanning")
    if preview_ranking and active(path):
        return [{"status": "BLOCKED", "reasons": ["ACTIVE_INTENT"]}]
    if demo:
        if not (settings.execution.demo_enabled and confirmed):
            raise ValueError(
                "Set demo_enabled and pass --confirm-demo for Demo execution"
            )
        current = active(path)
        if current:
            scoped = for_symbol(settings, current["symbol"])
            return [
                resume(
                    scoped,
                    DemoBroker(
                        scoped,
                        confirmed=confirmed,
                        recovery=recovery_input(path, current),
                    ),
                    emit,
                )
            ]
        if block := entry_blocked(path):
            return [{"status": "BLOCKED", "reasons": [block]}]
    validate_llm_settings(settings)
    markets = BybitReader(settings).client if scanner else None
    if scanner and (demo or preview_ranking):
        return ranked_cycle(
            settings,
            close_ms,
            None,
            markets,
            preview=preview_ranking,
            confirmed=confirmed,
            emit=emit,
            experiment=experiment,
        )
    rows = scan(settings, markets) if scanner else []
    symbols = [c["symbol"] for c in rows] if scanner else [settings.exchange.symbol]
    results = []
    for symbol in symbols:
        scoped = for_symbol(settings, symbol)
        with entry_event(scoped, close_ms, "demo" if demo else "analysis") as event:
            results.append(event)
            if event["status"] == "DUPLICATE":
                continue
            reader = None
            if demo:
                reader = DemoReader(scoped, markets_from=markets)
                check = check_preflight(scoped, reader, event, record=True)
                if not check["ready"]:
                    event.update(status="BLOCKED", reasons=check["reasons"])
                    continue
            decision = asyncio.run(
                analyze_candle(scoped, event, reader=reader, markets_from=markets)
            )
            if demo and decision and decision.action != "WAIT":
                execute(scoped, decision, reader.client, event, confirmed, emit)
                break
        if (
            event["status"] == "RECOVERY_REQUIRED"
            or event.get("error_type") == "RateLimitExceeded"
        ):
            break
    return results


def schedule(
    settings,
    *,
    scanner=False,
    demo=False,
    confirmed=False,
    continuous=False,
    paper=False,
    preview_ranking=False,
    experiment=None,
    emit=print,
):
    if demo and not (settings.execution.demo_enabled and confirmed):
        raise ValueError("Set demo_enabled and pass --confirm-demo for Demo execution")
    path = settings.storage.database_path
    if preview_ranking and (demo or confirmed or not scanner):
        raise ValueError("Ranking preview requires read-only scanning")
    if experiment:
        from bybit_agent.evaluation.experiment import load, phase, validate_cycle

        if not scanner or not (demo or preview_ranking):
            raise ValueError("Experiments require run-demo --scan")
        manifest = load(settings, experiment)
        # A mismatched mode must never reach a write-capable resume path.
        if manifest["mode"] != ("preview" if preview_ranking else "demo"):
            raise ValueError("Experiment mode mismatch")
    if not preview_ranking:
        recover(path)
    client = BybitReader(settings).client
    buffer = settings.schedule.close_buffer_seconds * 1000
    failures = 0
    while True:
        try:
            if demo:
                beat(
                    path,
                    "controller",
                    state="CHECKING",
                    ttl=settings.execution.max_signal_age_seconds + 60,
                )
            if demo and active(path):
                # Resume monitoring even when LLM or public clock is unavailable.
                events = cycle(settings, 0, demo=True, confirmed=confirmed, emit=emit)
            else:
                now = client.fetch_time()
                close_ms = now // PERIOD * PERIOD
                if experiment:
                    window = phase(manifest, close_ms)
                    if window == "FINISHED":
                        emit({"status": "FINISHED", "experiment": experiment})
                        return []
                    validate_cycle(settings, manifest, preview_ranking)
                    if window == "PENDING":
                        emit({"status": "PENDING", "start_ms": manifest["start_ms"]})
                        if not continuous:
                            return []
                        time.sleep((manifest["start_ms"] - now + buffer) / 1000)
                        continue
                if now < close_ms + buffer:
                    time.sleep((close_ms + buffer - now) / 1000)
                if (
                    demo or experiment
                ) and now - close_ms > settings.execution.max_signal_age_seconds * 1000:
                    events = [{"status": "BLOCKED", "reasons": ["STALE_EVENT"]}]
                else:
                    events = cycle(
                        settings,
                        close_ms,
                        scanner=scanner,
                        demo=demo,
                        preview_ranking=preview_ranking,
                        confirmed=confirmed,
                        experiment=experiment,
                        emit=emit,
                    )
            emit({"events": events})
            if any(e.get("retry_blocked") for e in events):
                raise ValueError("Bybit read blocked. Check access before restarting")
            rate_limited = any(
                e.get("error_type") == "RateLimitExceeded" for e in events
            )
            if paper and not rate_limited:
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
            if rate_limited:
                time.sleep(
                    max(PERIOD / 1000, *(e.get("retry_after", 0) for e in events))
                )
                continue
            now = client.fetch_time()
            delay = ((now // PERIOD + 1) * PERIOD + buffer - now) / 1000
            if demo:
                beat(
                    path,
                    "controller",
                    state="WAITING_FOR_CLOSE",
                    ttl=delay + settings.execution.max_heartbeat_age_seconds,
                )
            time.sleep(delay)
        except BybitReadLimit as exc:
            # Clock, scanner and paper refresh are outside the per-symbol claim.
            if demo and active(path) and continuous and not exc.blocked:
                emit(alert(path, "RECOVERY_READ_LIMIT"))
                time.sleep(max(5, exc.retry_after))
                continue
            if demo and active(path):
                emit(exc.details())
                raise ValueError(
                    "RECOVERY_REQUIRED: verify the active Demo intent"
                ) from None
            if not continuous or exc.blocked:
                raise
            emit({"status": "DEFERRED", **exc.details()})
            time.sleep(max(PERIOD / 1000, exc.retry_after))
        except ValueError:
            if demo and continuous and active(path):
                emit(alert(path, "RECOVERY_RESTART"))
                time.sleep(5)
                continue
            raise
        except Exception as exc:  # noqa: BLE001 - bounded retry at the process boundary
            failures += 1
            if demo and continuous and active(path):
                emit(alert(path, "SUPERVISOR_FAILED", detail=type(exc).__name__))
                time.sleep(5)
                continue
            if not continuous or failures >= 3:
                raise ValueError(
                    "Scheduler interrupted: " + type(exc).__name__
                ) from None
            emit({"status": "RETRY", "type": type(exc).__name__})
            time.sleep(2**failures)
