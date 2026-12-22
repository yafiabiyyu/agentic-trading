"""Revalue a fill with actual entry fees and adverse exit costs."""

from decimal import Decimal

from bybit_agent.risk.engine import BPS, step


def exposure(settings, market, item, entries, remaining):
    risk = item["risk"]
    total = sum(Decimal(f["execQty"]) for f in entries)
    vwap = sum(Decimal(f["execPrice"]) * Decimal(f["execQty"]) for f in entries) / total
    fees = sum(Decimal(f["execFee"]) for f in entries)
    side = 1 if item["side"] == "Buy" else -1
    terms = item.get("costs", {})
    slip = Decimal(terms.get("slip", settings.risk.slippage_bps)) / BPS
    fee = Decimal(terms.get("fee", settings.risk.fee_bps)) / BPS
    stop = step(Decimal(risk["stop"]) * (1 - side * slip), market.tick, up=side < 0)
    target = step(Decimal(risk["target"]) * (1 - side * slip), market.tick, up=side < 0)
    units = remaining * Decimal(item["contract_size"])
    cost = max(Decimal(0), fees) + Decimal(
        risk.get("funding_reserve", 0)
    ) * remaining / Decimal(risk["quantity"])
    loss = (side * (vwap - stop) + stop * fee) * units + cost
    reward = (side * (target - vwap) - target * fee) * units - cost
    notional = units * vwap
    stress = (
        loss + notional * Decimal(terms.get("gap", settings.risk.gap_stress_bps)) / BPS
    )
    budget = Decimal(risk["budget"])
    invalid = (
        side * (vwap - Decimal(risk["stop"])) <= 0
        or side * (Decimal(risk["target"]) - vwap) <= 0
        or loss > budget
        or reward < loss * Decimal(terms.get("min_rr", settings.risk.min_reward_risk))
        or notional
        > Decimal(risk["equity"])
        * Decimal(terms.get("cap", str(settings.risk.max_notional_equity_fraction)))
        or stress
        > Decimal(
            terms.get(
                "stress_budget",
                Decimal(risk["equity"]) * settings.risk.stress_equity_fraction,
            )
        )
        or abs(vwap / Decimal(item["original"]["entry_reference"]) - 1)
        > Decimal(
            terms.get("deviation", str(settings.analysis.max_entry_deviation_fraction))
        )
    )
    return {
        "vwap": str(vwap),
        "fees": str(fees),
        "loss": str(loss),
        "stress": str(stress),
        "reward_risk": str(reward / loss) if loss > 0 else None,
        "breach": invalid,
    }
