"""Compare only already validated proposals. The ranker has no exchange access."""

import json
import time
from decimal import Decimal
from typing import Literal

from bybit_agent.agent.analysis import (
    AnalysisError,
    provider_details,
    quiet_provider_logs,
    usage,
)
from bybit_agent.agent.budget import BudgetExceeded, ensure_budget, record_usage
from bybit_agent.agent.factory import build_ranker
from bybit_agent.agent.facts import EmaChecks, MarketFacts
from bybit_agent.agent.retry import complete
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
    try:
        ensure_budget(settings)
    except BudgetExceeded:
        raise AnalysisError(
            "LLM_BUDGET_EXHAUSTED", error_code="LLM_BUDGET_EXHAUSTED"
        ) from None
    payload = {"candidates": [item.model_dump(mode="json") for item in candidates]}
    message = json.dumps(payload)
    deadline = time.monotonic() + settings.schedule.ranking_timeout_seconds
    agent = None
    with quiet_provider_logs():
        try:
            agent = agent_factory(settings)
        except Exception:  # noqa: BLE001 - redact provider details
            raise AnalysisError(
                "RANKING_PROVIDER_ERROR",
                error_code="RANKING_PROVIDER_ERROR",
                provider_details=provider_details(agent),
            ) from None
        # One correction with the same candidates, still inside the ranking timeout.
        for attempt in range(2):
            try:
                output, _ = await complete(
                    agent,
                    message,
                    remaining=lambda: deadline - time.monotonic(),
                    retries=settings.analysis.max_provider_retries,
                    delay=settings.analysis.provider_retry_delay_seconds,
                )
            except TimeoutError:
                raise AnalysisError(
                    "RANKING_TIMEOUT", error_code="RANKING_TIMEOUT"
                ) from None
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
            measured = usage(output)
            record_usage(settings, measured)
            try:
                data = output.content
                result = (
                    OpportunityRanking.model_validate_json(data)
                    if isinstance(data, str)
                    else OpportunityRanking.model_validate(data)
                )
                if sorted(result.ordered_symbols) != symbols:
                    raise ValueError(
                        "ordered_symbols must list every supplied symbol exactly once"
                    )
            except ValueError:
                if attempt == 1:
                    raise AnalysisError(
                        "INVALID_RANKING", error_code="INVALID_RANKING"
                    ) from None
                message = json.dumps(
                    {
                        **payload,
                        "correction": (
                            "Return the complete OpportunityRanking JSON object now. "
                            "ordered_symbols must list every supplied symbol exactly "
                            "once, best first, copied literally with its suffix. "
                            "Do not change a direction or propose prices."
                        ),
                        "output_schema": OpportunityRanking.model_json_schema(),
                    }
                )
                continue
            result._usage = measured
            return result
    raise AnalysisError("INVALID_RANKING", error_code="INVALID_RANKING")
