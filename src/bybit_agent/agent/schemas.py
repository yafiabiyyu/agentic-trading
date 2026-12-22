import re
from typing import Annotated, Literal
from unicodedata import normalize

from pydantic import AfterValidator, Field, PrivateAttr, model_validator

from bybit_agent.agent.facts import EmaChecks
from bybit_agent.config import Model
from bybit_agent.domain.trading import EntryDecision as EntryPlan

__all__ = ["EntryDecision", "OpportunityRanking", "PositionReview"]


def qualitative(value: str) -> str:
    """Measured quantities and EMA relationships belong in structured fields only."""
    text = normalize("NFKC", value).casefold().strip()
    if not text or re.search(
        r"\d|[%<>=≤≥]|\b(?:ema|sma|ma|rsi|atr|moving[ -]+average|rata[ -]*rata)\b",
        text,
    ):
        raise ValueError(
            "Use qualitative prose only. Omit numbers, timeframes and indicator names. Use ema_checks for comparisons."
        )
    return value.strip()


QualitativeText = Annotated[str, AfterValidator(qualitative)]


class EntryDecision(EntryPlan):
    ema_checks: EmaChecks = Field(
        description="Copy data.ema_checks from get_trend_context. Do not copy the tool envelope."
    )
    thesis_summary: QualitativeText = Field(
        min_length=1,
        max_length=1500,
        description="Indonesian words only. No digits, price levels or indicator names.",
    )
    invalidation_description: QualitativeText = Field(
        min_length=1,
        max_length=1000,
        description="Describe a change in price structure in Indonesian words. No digits, prices or indicator names.",
    )


class PositionReview(Model):
    action: Literal["HOLD", "CLOSE"]
    thesis_status: Literal["VALID", "INVALID", "UNCERTAIN"]
    ema_checks: EmaChecks
    reason_summary: QualitativeText = Field(min_length=1, max_length=1000)
    evidence_ids: list[str] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def consistent(self):
        if self.thesis_status == "INVALID" and self.action != "CLOSE":
            raise ValueError("Invalidated thesis requires CLOSE")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("Duplicate review evidence")
        return self


class OpportunityRanking(Model):
    _usage: dict = PrivateAttr(default_factory=dict)
    action: Literal["SELECT", "WAIT"]
    ordered_symbols: list[str] = Field(min_length=1, max_length=10)
    reason_summary: QualitativeText = Field(min_length=1, max_length=400)
