"""Scan a bounded shortlist and monitor it independently of optional Agno analysis."""

import asyncio
import time
from datetime import UTC, datetime

import ccxt

from bybit_agent.agent.factory import validate_llm_settings
from bybit_agent.diagnostics import error_details
from bybit_agent.exchange.bybit_ccxt import BybitReader, BybitReadLimit
from bybit_agent.exchange.public_stream import PERIOD_MS, stream
from bybit_agent.market.universe import scan
from bybit_agent.scheduler import analyze_candle, entry_event, for_symbol


class Watchlist:
    def __init__(self, settings, analyze, emit):
        self.settings = settings
        self.analyze = analyze
        self.emit = emit
        self.topics = {}
        self.latest = {}
        self.confirmed = {}
        self.pending = {}
        self.markets = None

    def select(self, candidates, client):
        self.topics = {
            "kline.15." + client.market(row["symbol"])["id"]: row["symbol"]
            for row in candidates
        }
        self.markets = client
        symbols = set(self.topics.values())
        for cache in (self.latest, self.pending):
            for symbol in cache.keys() - symbols:
                del cache[symbol]
        self.emit(
            {
                "status": "WATCHLIST",
                "symbols": list(self.topics.values()),
                "analyze": self.analyze,
            }
        )

    def update(self, topic, candle, ts):
        symbol = self.topics.get(topic)
        if not symbol or not isinstance(ts, int) or ts < candle.start:
            return
        close_ms = candle.end + 1
        if close_ms <= self.confirmed.get(symbol, 0) or ts > 253402300799999:
            return
        if candle.confirm:
            if not close_ms <= ts < close_ms + PERIOD_MS:
                return
            self.confirmed[symbol] = close_ms
            self.emit(
                {
                    "status": "CANDLE_CLOSED",
                    "symbol": symbol,
                    "close_ms": close_ms,
                    "close": candle.close,
                }
            )
            if self.analyze:
                self.pending[symbol] = (
                    close_ms,
                    time.monotonic() + self.settings.schedule.close_buffer_seconds,
                )
        previous = self.latest.get(symbol)
        if previous is None or (
            ts >= previous[0] and candle.start >= previous[1].start
        ):
            self.latest[symbol] = (ts, candle, time.monotonic())

    def prices(self):
        rows = []
        for symbol in self.topics.values():
            row = {"symbol": symbol, "status": "PENDING"}
            if symbol in self.latest:
                ts, candle, seen = self.latest[symbol]
                row.update(
                    status="STALE" if time.monotonic() - seen > 90 else "LIVE",
                    last=candle.close,
                    change_15m_pct=round(100 * (candle.close / candle.open - 1), 4),
                    confirmed=candle.confirm,
                    updated_at=datetime.fromtimestamp(ts / 1000, UTC).isoformat(),
                )
            rows.append(row)
        return rows


async def refresh(book):
    while True:
        delay = book.settings.schedule.rescan_seconds
        try:
            client = BybitReader(book.settings).client
            candidates = await asyncio.to_thread(scan, book.settings, client)
            book.select(candidates, client)
        except (ccxt.BaseError, ValueError, KeyError) as exc:
            if isinstance(exc, BybitReadLimit):
                if exc.blocked:
                    raise
                delay = max(delay, exc.retry_after)
            book.emit(
                {"status": "SCAN_FAILED", **error_details(exc), "retry_seconds": delay}
            )
        await asyncio.sleep(delay)


async def display(book):
    while True:
        await asyncio.sleep(book.settings.schedule.display_seconds)
        if book.topics:
            book.emit({"status": "WATCHING", "pairs": book.prices()})


async def analyze_closes(book):
    # Serialize Agno calls. The socket, price display and scanner stay responsive.
    while True:
        now = time.monotonic()
        symbol = next(
            (
                s
                for s in book.topics.values()
                if s in book.pending and book.pending[s][1] <= now
            ),
            None,
        )
        if symbol is None:
            await asyncio.sleep(0.25)
            continue
        close_ms, _ = book.pending.pop(symbol)
        scoped = for_symbol(book.settings, symbol)
        with entry_event(scoped, close_ms, "watch") as event:
            if event["status"] != "DUPLICATE":
                await analyze_candle(scoped, event, markets_from=book.markets)
        book.emit({"events": [event]})
        if event.get("retry_blocked"):
            raise ValueError("Bybit read blocked. Check access before restarting")
        if event.get("error_type") == "RateLimitExceeded":
            await asyncio.sleep(max(5, event.get("retry_after", 0)))


async def watch(settings, *, analyze=False, seconds=None, emit=print):
    if analyze:
        validate_llm_settings(settings)
    public = settings.model_copy(update={"api_key": None, "api_secret": None})
    book = Watchlist(public, analyze, emit)
    tasks = [
        asyncio.create_task(refresh(book)),
        asyncio.create_task(stream(book, emit)),
        asyncio.create_task(display(book)),
    ]
    if analyze:
        tasks.append(asyncio.create_task(analyze_closes(book)))
    try:
        done, _ = await asyncio.wait(
            tasks, timeout=seconds, return_when=asyncio.FIRST_COMPLETED
        )
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return {"status": "STOPPED", "reason": "DURATION", "command": "watch"}
