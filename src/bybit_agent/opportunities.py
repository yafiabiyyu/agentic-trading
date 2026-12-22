"""Compare proposals for one close without access to a write-capable broker."""

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime

from bybit_agent.agent.factory import RANKING_VERSION, prompt_text
from bybit_agent.agent.ranking import opportunity, rank_opportunities
from bybit_agent.config import Settings
from bybit_agent.diagnostics import error_details
from bybit_agent.domain.trading import Decision
from bybit_agent.exchange.bybit_ccxt import BybitReadLimit
from bybit_agent.exchange.demo import DemoReader
from bybit_agent.execution.engine import check_entry
from bybit_agent.storage.database import load_snapshot


@dataclass
class Candidate:
    settings: Settings
    row: dict
    event: dict
    reader: DemoReader | None = None
    decision: Decision | None = None


def fresh(decision, now):
    return (
        decision.created_at <= now < decision.valid_until
        and decision.max_holding_until is not None
        and now < decision.max_holding_until
    )


def screen(item, *, preview):
    decision = item.decision
    if not decision or decision.action == "WAIT":
        return None
    if not fresh(decision, datetime.now(UTC)):
        item.event.update(status="BLOCKED", reasons=["EXPIRED"])
        return None
    _, quote, verdict = check_entry(
        item.settings, item.reader, decision, record_daily=not preview
    )
    if not verdict.allowed:
        item.event.update(status="BLOCKED", reasons=verdict.reasons)
        return None
    snap = load_snapshot(item.settings.storage.database_path, decision.snapshot_id)
    option = opportunity(item.row, decision, snap, quote, verdict)
    item.event["sizing"] = verdict.model_dump(
        mode="json",
        include={
            "quantity",
            "notional",
            "entry",
            "stop",
            "target",
            "reference_leverage",
            "exchange_leverage",
            "max_leverage",
            "initial_risk",
            "estimated_cost",
            "effective_leverage",
            "estimated_margin",
            "stress_loss",
            "funding_reserve",
            "budget",
        },
    )
    item.event["metrics"] = option.model_dump(
        mode="json",
        exclude={
            "symbol",
            "action",
            "thesis",
            "invalidation",
            "ema_checks",
        },
    )
    return option


def choose(settings, candidates, batch, *, preview) -> Candidate | None:
    """Recheck all directional plans after parallel analysis, before asking Agno."""
    options = {}
    eligible = {}
    for item in candidates:
        try:
            option = screen(item, preview=preview)
        except BybitReadLimit as exc:
            item.event.update(status="FAILED", stage="risk", **exc.details())
            raise
        except Exception as exc:  # noqa: BLE001 - isolate malformed data for one pair
            item.event.update(status="FAILED", stage="risk", **error_details(exc))
            continue
        if option:
            options[option.symbol] = option
            eligible[option.symbol] = item
    now = datetime.now(UTC)
    for symbol in list(options):
        if not fresh(eligible[symbol].decision, now):
            eligible[symbol].event.update(status="BLOCKED", reasons=["EXPIRED"])
            del options[symbol]
    if not options:
        statuses = {item.event["status"] for item in candidates}
        if "FAILED" in statuses:
            batch.update(status="FAILED", reason="NO_ELIGIBLE_CANDIDATES")
        elif "BLOCKED" in statuses:
            batch.update(status="BLOCKED", reason="NO_ELIGIBLE_CANDIDATES")
        elif statuses == {"DUPLICATE"}:
            batch.update(status="DUPLICATE", reason="ALREADY_PROCESSED")
        else:
            batch.update(status="WAIT", reason="NO_ELIGIBLE_CANDIDATES")
        return None
    batch["stage"] = "ranking"
    if len(options) == 1:
        ordered = list(options)
        action = "SELECT"
        batch["reason"] = "ONLY_ELIGIBLE_CANDIDATE"
    else:
        batch.update(
            model_id=settings.llm_model_id,
            prompt_version=RANKING_VERSION,
            prompt_hash=hashlib.sha256(
                prompt_text(RANKING_VERSION).encode()
            ).hexdigest(),
        )
        result = asyncio.run(rank_opportunities(settings, list(options.values())))
        batch["usage"] = getattr(result, "_usage", {})
        ordered = result.ordered_symbols
        action = result.action
        batch["reason"] = result.reason_summary
    batch["ordered_symbols"] = ordered
    for rank, symbol in enumerate(ordered, 1):
        eligible[symbol].event["rank"] = rank
    if action == "WAIT":
        batch.update(status="WAIT")
        return None
    winner = eligible[ordered[0]]
    if not fresh(winner.decision, datetime.now(UTC)):
        winner.event.update(status="BLOCKED", reasons=["EXPIRED"])
        batch.update(status="WAIT", reason="WINNER_EXPIRED")
        return None
    winner.event["selected"] = True
    batch.update(
        status="SELECTED",
        selected_at=datetime.now(UTC).isoformat(),
        selected_symbol=winner.decision.symbol,
        decision_id=winner.decision.decision_id,
        action=winner.decision.action,
    )
    return winner
