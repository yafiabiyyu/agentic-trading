"""Minimal read-only interface; no order mutation is exposed."""

from typing import Any, Protocol


class MarketDataClient(Protocol):
    def fetch_time(self) -> int: ...
    def fetch_ohlcv(
        self, symbol: str, timeframe: str, since: int, limit: int
    ) -> list[list[Any]]: ...


class ReadOnlyExchange(Protocol):
    symbol: str
    client: MarketDataClient

    def market(self) -> dict[str, Any]: ...
    def account(self) -> dict[str, Any]: ...
