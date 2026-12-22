import itertools
import time
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pandas_ta as ta

from bybit_agent.domain.models import Candle, Frame, Snapshot, TrendContext
from bybit_agent.exchange.port import ReadOnlyExchange

INTERVALS = {"15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}
CLOSED_CANDLES = 500


def collection_time(cutoff: datetime) -> datetime:
    """Wait out small server clock offsets without publishing future timestamps."""
    now = datetime.now(UTC)
    delay = (cutoff - now).total_seconds()
    if 0 < delay <= 2:
        time.sleep(delay)
        now = datetime.now(UTC)
    if now < cutoff:
        raise ValueError(
            "Bybit time is ahead of the local clock. Check clock synchronization."
        )
    return now


def closed_frame(rows, timeframe: str, cutoff_ms: int) -> Frame:
    interval = INTERVALS[timeframe]
    candles = [
        Candle.model_validate(
            dict(
                zip(
                    ("timestamp_ms", "open", "high", "low", "close", "volume"),
                    row,
                    strict=True,
                )
            )
        )
        for row in rows
        if row[0] + interval <= cutoff_ms
    ]
    if len(candles) < CLOSED_CANDLES:
        raise ValueError("Insufficient closed candles for warm-up")
    times = [c.timestamp_ms for c in candles]
    if any(t % interval for t in times) or any(
        b - a != interval for a, b in itertools.pairwise(times)
    ):
        raise ValueError("Candle gap, duplicate, unordered or misaligned timestamp")
    expected = (cutoff_ms // interval) * interval - interval
    if times[-1] != expected:
        raise ValueError("Latest closed candle missing or stale")
    candles = candles[-CLOSED_CANDLES:]
    close = pd.Series([float(c.close) for c in candles])
    high = pd.Series([float(c.high) for c in candles])
    low = pd.Series([float(c.low) for c in candles])
    ema200 = ta.ema(close, length=200)
    indicators = {
        "ema_20": ta.ema(close, length=20).iloc[-1],
        "ema_200": ema200.iloc[-1],
        "rsi_14": ta.rsi(close, length=14).iloc[-1],
        "atr_14": ta.atr(high, low, close, length=14).iloc[-1],
    }
    distance = close.iloc[-1] - ema200.iloc[-1]
    # Count side changes across 20 transitions; exact touches are not crossings.
    differences = (close - ema200).iloc[-21:]
    sides = [1 if value > 0 else -1 for value in differences if value != 0]
    trend = TrendContext(
        price_vs_ema200="above" if distance > 0 else "below" if distance < 0 else "at",
        distance_pct=100 * distance / ema200.iloc[-1],
        ema200_change_pct=100 * (ema200.iloc[-1] / ema200.iloc[-11] - 1),
        price_ema_crosses=sum(a != b for a, b in itertools.pairwise(sides)),
    )
    return Frame(candles=candles, indicators=indicators, trend=trend)


def collect_snapshot(
    reader: ReadOnlyExchange,
    database_path: Path | None = None,
    include_account: bool = False,
) -> Snapshot:
    account_state = reader.account() if include_account else None
    cutoff_ms = reader.client.fetch_time()
    cutoff = datetime.fromtimestamp(cutoff_ms / 1000, UTC)
    if account_state is not None:
        # Server time sampled after the last account response bounds its availability.
        account_state = {**account_state, "observed_at": cutoff.isoformat()}
    frames = {}
    for timeframe, interval in INTERVALS.items():
        since = (cutoff_ms // interval - CLOSED_CANDLES) * interval
        cached = []
        if database_path is not None:
            from bybit_agent.storage.database import load_candles

            cached = load_candles(
                database_path, "bybit", reader.symbol, timeframe, cutoff_ms
            )
        # A two-candle overlap refreshes recent data while keeping a fixed 500-bar window.
        fetch_since = (
            max(since, cached[-1].timestamp_ms - 2 * interval)
            if len(cached) == CLOSED_CANDLES
            else since
        )
        fetched = reader.client.fetch_ohlcv(
            reader.symbol, timeframe, since=fetch_since, limit=CLOSED_CANDLES + 1
        )
        rows_by_time = {
            c.timestamp_ms: [c.timestamp_ms, c.open, c.high, c.low, c.close, c.volume]
            for c in cached
            if c.timestamp_ms >= since
        }
        if len({row[0] for row in fetched}) != len(fetched):
            raise ValueError("Duplicate candles returned by exchange")
        rows_by_time.update({row[0]: row for row in fetched})
        rows = [rows_by_time[t] for t in sorted(rows_by_time)]
        frames[timeframe] = closed_frame(rows, timeframe, cutoff_ms)
    quote = getattr(reader, "last_quote", None)
    return Snapshot(
        symbol=reader.symbol,
        cutoff=cutoff,
        collected_at=collection_time(cutoff),
        frames=frames,
        account_state=account_state,
        market_context=quote,
        instrument=getattr(reader, "rules", None),
    )
