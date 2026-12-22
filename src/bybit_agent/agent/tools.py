"""Bound, read-only Python callables ready for Agno Agent(tools=...).

No exchange handle, credentials, SQL, arbitrary code or mutable candle cache is
exposed. All responses come from one privately held snapshot and frozen history.
"""

import hashlib
import json
from copy import deepcopy
from functools import wraps
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, validate_call

from bybit_agent.agent.facts import MarketFacts
from bybit_agent.config import Model
from bybit_agent.domain.models import Candle, TrendContext
from bybit_agent.domain.trading import Quote
from bybit_agent.storage.database import load_snapshot, recent_decisions

Timeframe = Literal["15m", "1h", "4h"]
CandleLimit = Annotated[int, Field(strict=True, ge=1, le=100)]
HistoryLimit = Annotated[int, Field(strict=True, ge=1, le=20)]


class ToolResult[T](Model):
    evidence_id: str
    snapshot_id: str
    symbol: str
    cutoff: AwareDatetime
    collected_at: AwareDatetime
    data: T


class TrendPayload(MarketFacts):
    frames: dict[str, TrendContext]


class CandlePayload(Model):
    timeframe: Timeframe
    candles: list[Candle]
    order: Literal["oldest_first"] = "oldest_first"
    closed_only: Literal[True] = True


class IndicatorPayload(Model):
    timeframe: Timeframe
    values: dict[str, float]
    parameters: dict[str, int] = Field(
        default_factory=lambda: {
            "ema_20": 20,
            "ema_200": 200,
            "rsi_14": 14,
            "atr_14": 14,
        }
    )
    source_candles: int


class AccountPayload(Model):
    status: Literal["available", "not_collected"]
    state: dict | None


class HistoryPayload(Model):
    decisions: list[dict]


class SnapshotTools:
    def __init__(
        self, database_path: Path, snapshot_id: str, max_calls: int | None = None
    ):
        self._snapshot_id = snapshot_id
        self._snapshot = load_snapshot(database_path, snapshot_id).model_copy(deep=True)
        self._history = recent_decisions(
            database_path, self._snapshot.symbol, self._snapshot.cutoff, 20
        )
        self._max_calls = max_calls
        self._calls: list[dict] = []
        self.errors: list[dict] = []
        self.request_limit = (max_calls or 8) + 2

    @property
    def calls(self) -> list[dict]:
        return deepcopy(self._calls)

    @property
    def facts(self) -> MarketFacts:
        return MarketFacts.from_snapshot(self._snapshot)

    def _result(self, tool_name: str, data: Model) -> dict:
        if self._max_calls is not None and len(self._calls) >= self._max_calls:
            raise ValueError("Analysis tool budget exhausted")
        canonical = json.dumps(
            data.model_dump(mode="json"),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        digest = hashlib.sha256(
            f"{self._snapshot_id}:{tool_name}:{canonical}".encode()
        ).hexdigest()
        result = ToolResult(
            evidence_id=f"{tool_name}:{digest}",
            snapshot_id=self._snapshot_id,
            symbol=self._snapshot.symbol,
            cutoff=self._snapshot.cutoff,
            collected_at=self._snapshot.collected_at,
            data=data,
        ).model_dump(mode="json")
        self._calls.append({"tool": tool_name, "result": deepcopy(result)})
        return result

    def _frame(self, timeframe: str):
        if timeframe not in self._snapshot.frames:
            raise ValueError("Timeframe unavailable in this snapshot")
        return self._snapshot.frames[timeframe]

    @validate_call
    def get_trend_context(self) -> dict:
        """Call with {} and NO arguments. Returns ema_checks and measurements for ALL 15m/1h/4h
        timeframes together. Never pass timeframe to this tool. Not an entry signal.
        """
        return self._result(
            "get_trend_context",
            TrendPayload(
                **self.facts.model_dump(),
                frames={
                    name: frame.trend for name, frame in self._snapshot.frames.items()
                },
            ),
        )

    @validate_call
    def get_candles(self, timeframe: Timeframe, limit: CandleLimit = 50) -> dict:
        """Read the latest 1–100 closed OHLCV candles, ordered oldest first."""
        return self._result(
            "get_candles",
            CandlePayload(
                timeframe=timeframe, candles=self._frame(timeframe).candles[-limit:]
            ),
        )

    @validate_call
    def get_indicators(self, timeframe: Timeframe) -> dict:
        """Read EMA20/200, RSI14 and ATR14 computed using the frozen candle window."""
        frame = self._frame(timeframe)
        return self._result(
            "get_indicators",
            IndicatorPayload(
                timeframe=timeframe,
                values=frame.indicators,
                source_candles=len(frame.candles),
            ),
        )

    @validate_call
    def get_market_context(self) -> dict:
        """Read the frozen bid, ask, mark and funding context when collected."""
        if self._snapshot.market_context is None:
            raise ValueError("Market context unavailable")
        return self._result("get_market_context", self._snapshot.market_context)

    @validate_call
    def get_account_state(self) -> dict:
        """Read frozen demo account state; explicitly report when it was not collected."""
        state = self._snapshot.account_state
        return self._result(
            "get_account_state",
            AccountPayload(
                status="available" if state is not None else "not_collected",
                state=state,
            ),
        )

    @validate_call
    def get_recent_decisions(self, limit: HistoryLimit = 5) -> dict:
        """Read same-symbol decisions available by snapshot cutoff, at most 20."""
        return self._result(
            "get_recent_decisions", HistoryPayload(decisions=self._history[:limit])
        )

    def as_agno_tools(self) -> list:
        """Expose quote context only when this snapshot contains it."""

        def json_tool(function):
            @wraps(function)
            def call(*args, **kwargs):
                try:
                    return json.dumps(function(*args, **kwargs), allow_nan=False)
                except (TypeError, ValueError) as exc:
                    self.errors.append(
                        {"tool": function.__name__, "type": type(exc).__name__}
                    )
                    raise ValueError(
                        "Invalid tool arguments or exhausted budget"
                    ) from None

            return call

        return [
            json_tool(function)
            for function in [
                self.get_trend_context,
                self.get_candles,
                self.get_indicators,
                self.get_account_state,
                self.get_recent_decisions,
                *([self.get_market_context] if self._snapshot.market_context else []),
            ]
        ]


def tool_output_schemas(*, include_market=False) -> dict:
    """Export Pydantic response contracts without constructing an agent/provider."""
    return {
        name: ToolResult[payload].model_json_schema()
        for name, payload in {
            "get_trend_context": TrendPayload,
            "get_candles": CandlePayload,
            "get_indicators": IndicatorPayload,
            "get_account_state": AccountPayload,
            "get_recent_decisions": HistoryPayload,
            **({"get_market_context": Quote} if include_market else {}),
        }.items()
    }
