"""Deterministic observations for entry and review, computed before display rounding."""

from decimal import Decimal
from typing import Literal

from bybit_agent.config import Model
from bybit_agent.domain.models import Frame, Snapshot

Relation = Literal["above", "below", "at"]
LABELS = {"above": "di atas", "below": "di bawah", "at": "sama dengan"}


class EmaChecks(Model):
    m15_ema20: Relation
    m15_ema200: Relation
    h1_ema20: Relation
    h1_ema200: Relation
    h4_ema20: Relation
    h4_ema200: Relation


class Measurements(Model):
    close: Decimal
    ema20: Decimal
    ema200: Decimal
    rsi14: Decimal
    atr14: Decimal

    @classmethod
    def from_frame(cls, frame: Frame):
        values = frame.indicators
        return cls(
            close=frame.candles[-1].close,
            ema20=Decimal(str(values["ema_20"])),
            ema200=Decimal(str(values["ema_200"])),
            rsi14=Decimal(str(values["rsi_14"])),
            atr14=Decimal(str(values["atr_14"])),
        )

    def compare(self, value: Decimal) -> Relation:
        if self.close == value:
            return "at"
        return "above" if self.close > value else "below"

    def describe(self) -> str:
        parts = []
        for name, value in (("EMA20", self.ema20), ("EMA200", self.ema200)):
            relation = self.compare(value)
            # Rounding must preserve both price positivity and the comparison.
            shown = f"{value:.2f}"
            rounded = Decimal(shown)
            if rounded <= 0 or self.compare(rounded) != relation:
                shown = format(value, "f")
            parts.append(f"{LABELS[relation]} {name} ({shown})")
        return f"Close 15m {self.close:f} {parts[0]} dan {parts[1]}."


class MarketFacts(Model):
    measurements: dict[str, Measurements]
    ema_checks: EmaChecks

    @classmethod
    def from_snapshot(cls, snapshot: Snapshot):
        frames = {}
        checks = {}
        for tf, prefix in (("15m", "m15"), ("1h", "h1"), ("4h", "h4")):
            row = Measurements.from_frame(snapshot.frames[tf])
            frames[tf] = row
            checks[f"{prefix}_ema20"] = row.compare(row.ema20)
            checks[f"{prefix}_ema200"] = row.compare(row.ema200)
        return cls(measurements=frames, ema_checks=EmaChecks(**checks))
