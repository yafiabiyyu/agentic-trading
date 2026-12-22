"""Compare only already validated proposals. The ranker has no exchange access."""

import asyncio
import json
from decimal import Decimal
from typing import Literal

from pydantic import ValidationError

from bybit_agent.agent.analysis import (
    AnalysisError,
    provider_details,
    quiet_provider_logs,
    usage,
)
from bybit_agent.agent.factory import build_ranker
from bybit_agent.agent.facts import EmaChecks, MarketFacts
from bybit_agent.agent.schemas import OpportunityRanking
from bybit_agent.config import Model
from bybit_agent.domain.models import Snapshot
from bybit_agent.domain.trading import Decision, Quote, Verdict


class Opportunity(Model):
    symbol: str
    action: Literal["LONG", "SHORT"]
    thesis: str
    invalidation: str
    ema_checks: EmaChecks
    rsi_15m: Decimal
    stop_atr: Decimal
    target_atr: Decimal
    net_reward_risk: Decimal
    cost_fraction_of_risk: Decimal
    entry_deviation_bps: Decimal
    spread_bps: Decimal
    turnover_usdt: Decimal
    range_pct: Decimal


def opportunity(
    row, decision: Decision, snapshot: Snapshot, quote: Quote, verdict: Verdict
):
    if (
        not verdict.allowed
        or snapshot.symbol != decision.symbol
        or row["symbol"] != decision.symbol
    ):
        raise ValueError("Invalid ranking candidate")
    facts = MarketFacts.from_snapshot(snapshot)
    frame = facts.measurements["15m"]
    price = quote.ask if decision.action == "LONG" else quote.bid
    return Opportunity(
        symbol=decision.symbol,
        action=decision.action,
        thesis=decision.thesis_summary,
        invalidation=decision.invalidation_description,
        ema_checks=facts.ema_checks,
        rsi_15m=round(frame.rsi14, 2),
        stop_atr=round(abs(verdict.entry - verdict.stop) / frame.atr14, 4),
        target_atr=round(abs(verdict.entry - verdict.target) / frame.atr14, 4),
        net_reward_risk=round(verdict.reward_risk, 4),
        cost_fraction_of_risk=round(verdict.estimated_cost / verdict.initial_risk, 4),
        entry_deviation_bps=round(10000 * abs(price / decision.entry_reference - 1), 4),
        spread_bps=round(10000 * (quote.ask / quote.bid - 1), 4),
        turnover_usdt=round(row["turnover_usdt"], 2),
        range_pct=round(row["range_pct"], 4),
    )


async def rank_opportunities(
    settings, opportunities: list[Opportunity], *, agent_factory=build_ranker
):
    candidates = sorted(opportunities, key=lambda x: x.symbol)
    symbols = [item.symbol for item in candidates]
    if len(symbols) < 2 or len(set(symbols)) != len(symbols):
        raise ValueError("Ranking requires distinct proposals")
    message = json.dumps(
        {"candidates": [item.model_dump(mode="json") for item in candidates]}
    )
    agent = None
    try:
        with quiet_provider_logs():
            agent = agent_factory(settings)
            output = await asyncio.wait_for(
                agent.arun(message, stream=False),
                settings.schedule.ranking_timeout_seconds,
            )
    except TimeoutError:
        raise AnalysisError("RANKING_TIMEOUT", error_code="RANKING_TIMEOUT") from None
    except Exception:  # noqa: BLE001 - redact provider details
        raise AnalysisError(
            "RANKING_PROVIDER_ERROR",
            error_code="RANKING_PROVIDER_ERROR",
            provider_details=provider_details(agent),
        ) from None
    if getattr(output, "status", None) != "COMPLETED":
        raise AnalysisError(
            "RANKING_INCOMPLETE",
            error_code="RANKING_INCOMPLETE",
            provider_details=provider_details(agent, output),
        )
    try:
        data = output.content
        result = (
            OpportunityRanking.model_validate_json(data)
            if isinstance(data, str)
            else OpportunityRanking.model_validate(data)
        )
    except ValidationError:
        raise AnalysisError("INVALID_RANKING", error_code="INVALID_RANKING") from None
    if sorted(result.ordered_symbols) != symbols:
        raise AnalysisError("INVALID_RANKING", error_code="INVALID_RANKING")
    result._usage = usage(output)
    return result
