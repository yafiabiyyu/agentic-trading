"""Provider output contains proposals only; application assigns audit metadata."""

from decimal import Decimal
from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from bybit_agent.config import Model


class EntryDecision(Model):
    action: Literal["LONG", "SHORT", "WAIT"]
    thesis_summary: str = Field(min_length=1, max_length=2000)
    evidence_ids: list[str] = Field(min_length=1, max_length=8)
    invalidation_description: str = Field(min_length=1, max_length=1000)
    entry_reference: Decimal | None = Field(default=None, gt=0)
    stop_loss: Decimal | None = Field(default=None, gt=0)
    take_profit: Decimal | None = Field(default=None, gt=0)
    max_holding_minutes: int | None = Field(default=None, ge=15, le=10080)

    @model_validator(mode="after")
    def plan(self):
        levels = (
            self.entry_reference,
            self.stop_loss,
            self.take_profit,
            self.max_holding_minutes,
        )
        if self.action == "WAIT":
            if any(value is not None for value in levels):
                raise ValueError("WAIT cannot contain an order plan")
        else:
            if any(value is None for value in levels):
                raise ValueError(
                    "Directional proposals require all price levels and holding time"
                )
            entry, stop, target = self.entry_reference, self.stop_loss, self.take_profit
            if self.action == "LONG" and not stop < entry < target:
                raise ValueError("Invalid LONG price geometry")
            if self.action == "SHORT" and not target < entry < stop:
                raise ValueError("Invalid SHORT price geometry")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("Duplicate evidence references")
        return self


class Decision(EntryDecision):
    decision_id: str
    snapshot_id: str
    symbol: str
    created_at: AwareDatetime
    valid_until: AwareDatetime
    max_holding_until: AwareDatetime | None
    prompt_version: str
    model_id: str
    schema_version: Literal[1]
    analysis_only: Literal[True]

    @model_validator(mode="after")
    def check_dates(self):
        if self.valid_until <= self.created_at:
            raise ValueError("Invalid decision lifetime")
        if self.action != "WAIT" and (
            not self.max_holding_until or self.max_holding_until <= self.created_at
        ):
            raise ValueError("Missing holding deadline")
        return self


class Instrument(Model):
    symbol: str
    contract_size: Decimal = Field(gt=0)
    tick: Decimal = Field(gt=0)
    step: Decimal = Field(gt=0)
    minimum: Decimal = Field(gt=0)
    maximum: Decimal = Field(gt=0)
    min_notional: Decimal = Field(ge=0)
    max_leverage: Decimal = Field(ge=1)
    min_leverage: Decimal = Field(ge=1)
    leverage_step: Decimal = Field(gt=0)
    funding_hours: int = Field(default=1, ge=1, le=24)
    tiers: list[tuple[Decimal, Decimal]] = Field(min_length=1)


class Quote(Model):
    bid: Decimal = Field(gt=0)
    ask: Decimal = Field(gt=0)
    mark: Decimal = Field(gt=0)
    observed_at: AwareDatetime
    funding_rate: Decimal | None = None
    next_funding_at: AwareDatetime | None = None


class Account(Model):
    equity: Decimal
    available: Decimal
    observed_at: AwareDatetime
    cross: bool
    one_way: bool
    leverage: Decimal | None = None
    positions: int = Field(ge=0)
    orders: int = Field(ge=0)
    daily_blocked: bool
    daily_remaining: Decimal | None = Field(default=None, ge=0)
    im_rate: Decimal = Field(default=Decimal(0), ge=0)
    mm_rate: Decimal = Field(default=Decimal(0), ge=0)
    collateral_ok: bool = True
    outstanding_margin: Decimal = Field(default=Decimal(0), ge=0)


class Verdict(Model):
    allowed: bool
    reasons: list[str]
    checked_at: AwareDatetime
    equity: Decimal
    quantity: Decimal = Decimal(0)
    entry: Decimal = Decimal(0)
    stop: Decimal = Decimal(0)
    target: Decimal = Decimal(0)
    notional: Decimal = Decimal(0)
    estimated_cost: Decimal = Decimal(0)
    budget: Decimal = Decimal(0)
    initial_risk: Decimal = Decimal(0)
    reward_risk: Decimal = Decimal(0)
    reference_notional: Decimal = Decimal(0)
    reference_risk: Decimal = Decimal(0)
    reference_stop_pct: Decimal = Decimal(0)
    max_leverage: Decimal = Decimal(0)
    stop_fraction: Decimal = Decimal(0)
    reference_leverage: Decimal = Decimal(0)
    effective_leverage: Decimal = Decimal(0)
    exchange_leverage: Decimal = Decimal(0)
    estimated_margin: Decimal = Decimal(0)
    funding_reserve: Decimal = Decimal(0)
    stress_loss: Decimal = Decimal(0)
