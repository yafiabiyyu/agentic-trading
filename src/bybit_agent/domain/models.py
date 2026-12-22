from decimal import Decimal
from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from bybit_agent.config import Model
from bybit_agent.domain.trading import Instrument, Quote


class Candle(Model):
    timestamp_ms: int = Field(ge=0)
    open: Decimal = Field(gt=0)
    high: Decimal = Field(gt=0)
    low: Decimal = Field(gt=0)
    close: Decimal = Field(gt=0)
    volume: Decimal = Field(ge=0)

    @model_validator(mode="after")
    def geometry(self):
        if (
            self.low > min(self.open, self.close)
            or self.high < max(self.open, self.close)
            or self.low > self.high
        ):
            raise ValueError("Invalid OHLC geometry")
        return self


class TrendContext(Model):
    price_vs_ema200: Literal["above", "below", "at"]
    distance_pct: float
    ema200_change_pct: float
    slope_lookback_bars: int = 10
    price_ema_crosses: int
    crosses_lookback_bars: int = 20


class Frame(Model):
    candles: list[Candle]
    indicators: dict[str, float]
    trend: TrendContext


class Snapshot(Model):
    schema_version: int = 3
    exchange: Literal["bybit"] = "bybit"
    symbol: str
    cutoff: AwareDatetime
    collected_at: AwareDatetime
    frames: dict[str, Frame]
    account_state: dict | None = None
    market_context: Quote | None = None
    instrument: Instrument | None = None

    @model_validator(mode="after")
    def times(self):
        if self.instrument and self.instrument.symbol != self.symbol:
            raise ValueError("Instrument does not match snapshot")
        if self.collected_at < self.cutoff:
            raise ValueError("Collection precedes cutoff")
        if self.market_context and self.market_context.observed_at > self.cutoff:
            raise ValueError("Market context after snapshot cutoff")
        return self
