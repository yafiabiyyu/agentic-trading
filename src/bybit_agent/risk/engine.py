"""Pure USDT linear risk checks shared by the simulator and Demo."""

from datetime import datetime
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from bybit_agent.config import Settings
from bybit_agent.domain.trading import Account, Decision, Instrument, Quote, Verdict
from bybit_agent.risk.calculator import calculate

BPS = Decimal(10000)


def step(value: Decimal, increment: Decimal, up=False) -> Decimal:
    mode = ROUND_CEILING if up else ROUND_FLOOR
    return (value / increment).to_integral_value(rounding=mode) * increment


def readiness(
    settings: Settings, account: Account, quote: Quote, now: datetime
) -> list[str]:
    reasons = []
    for name, observed in (
        ("ACCOUNT", account.observed_at),
        ("QUOTE", quote.observed_at),
    ):
        age = (now - observed).total_seconds()
        if not -1 <= age <= settings.analysis.max_quote_age_seconds:
            reasons.append("STALE_" + name)
    if not account.cross:
        reasons.append("MARGIN_NOT_CROSS")
    if not account.one_way:
        reasons.append("ONE_WAY_UNVERIFIED")
    if account.positions or account.orders:
        reasons.append("EXISTING_EXPOSURE")
    if account.equity <= 0 or account.available <= 0:
        reasons.append("NO_MARGIN")
    if not account.collateral_ok or account.outstanding_margin > 0:
        reasons.append("CROSS_COLLATERAL_OR_EXPOSURE")
    if (
        account.im_rate >= settings.risk.max_im_rate
        or account.mm_rate >= settings.risk.max_mm_rate
    ):
        reasons.append("CROSS_MARGIN_USAGE")
    if (
        abs(2 * quote.mark / (quote.bid + quote.ask) - 1) * BPS
        > settings.risk.max_mark_deviation_bps
    ):
        reasons.append("MARK_DEVIATION")
    if account.daily_blocked or account.daily_remaining == 0:
        reasons.append("DAILY_LOSS_LIMIT")
    if (
        quote.ask < quote.bid
        or (quote.ask - quote.bid) * BPS / quote.bid > settings.risk.max_spread_bps
    ):
        reasons.append("INVALID_SPREAD")
    return reasons


def assess(
    settings: Settings,
    d: Decision,
    market: Instrument,
    account: Account,
    quote: Quote,
    now: datetime,
) -> Verdict:
    reasons = readiness(settings, account, quote, now)
    if d.action == "WAIT":
        reasons.append("WAIT")
    if d.symbol != market.symbol:
        reasons.append("SYMBOL_MISMATCH")
    if not d.created_at <= now < d.valid_until or (
        d.max_holding_until and now >= d.max_holding_until
    ):
        reasons.append("EXPIRED")
    result = Verdict(
        allowed=False, reasons=reasons, checked_at=now, equity=account.equity
    )
    if reasons:
        return result
    return size(
        settings,
        market,
        account,
        quote,
        now,
        d.action == "LONG",
        d.entry_reference,
        d.stop_loss,
        d.take_profit,
        holding_until=d.max_holding_until,
    )


def size(
    settings,
    market,
    account,
    quote,
    now,
    long,
    reference,
    stop_price,
    target_price,
    *,
    holding_until=None,
):
    result = Verdict(
        allowed=False,
        reasons=readiness(settings, account, quote, now),
        checked_at=now,
        equity=account.equity,
    )
    if result.reasons:
        return result
    risk = settings.risk
    price = quote.ask if long else quote.bid
    if abs(price / reference - 1) > Decimal(
        str(settings.analysis.max_entry_deviation_fraction)
    ):
        result.reasons.append("ENTRY_DEVIATION")
        return result
    slip = risk.slippage_bps / BPS
    fee = risk.fee_bps / BPS
    sign = 1 if long else -1
    entry = step(price * (1 + sign * slip), market.tick, up=long)
    stop = step(stop_price, market.tick, up=long)
    target = step(target_price, market.tick, up=not long)
    result.entry, result.stop, result.target = entry, stop, target
    if (
        min(stop, target) <= 0
        or (price - stop) * sign <= 0
        or (target - entry) * sign <= 0
    ):
        result.reasons.append("INVALID_LEVELS")
        return result
    size = market.contract_size
    stop_fill = step(stop * (1 - sign * slip), market.tick, up=not long)
    target_fill = step(target * (1 - sign * slip), market.tick, up=not long)
    loss = (abs(entry - stop_fill) + (entry + stop_fill) * fee) * size
    reward = ((target_fill - entry) * sign - (entry + target_fill) * fee) * size
    funding = Decimal(0)
    if (
        holding_until
        and quote.next_funding_at
        and quote.next_funding_at <= holding_until
    ):
        if quote.next_funding_at <= now or quote.funding_rate is None:
            result.reasons.append("FUNDING_UNVERIFIED")
            return result
        # Reserve adverse funding at the current rate, never credit expected receipts.
        hours = int((holding_until - quote.next_funding_at).total_seconds() // 3600)
        funding = (
            max(Decimal(0), sign * quote.funding_rate)
            * (1 + hours // market.funding_hours)
            * size
            * max(quote.mark, entry)
        )
        loss += funding
        reward -= funding
    result.reward_risk = reward / loss
    if result.reward_risk < risk.min_reward_risk:
        result.reasons.append("LOW_REWARD_RISK")
    result.budget = account.equity * Decimal(str(risk.per_trade_equity_fraction))
    if account.daily_remaining is not None:
        result.budget = min(result.budget, account.daily_remaining)
    result.stop_fraction = abs(price - stop) / price
    if result.stop_fraction * BPS < risk.min_stop_bps or stop_fill <= 0:
        result.reasons.append("STOP_TOO_TIGHT")
        return result
    try:
        calc = calculate(
            account.equity,
            Decimal(str(risk.per_trade_equity_fraction)),
            reference,
            stop_price,
        )
    except ValueError:
        result.reasons.append("CALCULATOR_UNDEFINED")
        return result
    result.reference_risk = calc.risk
    result.reference_stop_pct = calc.stop_pct
    result.reference_notional = calc.notional
    result.reference_leverage = calc.leverage
    cap = account.equity * Decimal(str(risk.max_notional_equity_fraction))
    margin_unit = max(quote.mark, price, entry) * size
    stressed = loss + margin_unit * risk.gap_stress_bps / BPS
    stress_budget = account.equity * risk.stress_equity_fraction
    if account.daily_remaining is not None:
        stress_budget = min(stress_budget, account.daily_remaining)
    # Never round the risk budget up to match the widget's whole-dollar display.
    qty = step(
        min(
            calc.notional / (reference * size),
            result.budget / loss,
            cap / margin_unit,
            stress_budget / stressed,
            market.maximum,
        ),
        market.step,
    )
    for _ in range(len(market.tiers) + 1):
        tier = next(
            (limit for value, limit in market.tiers if value >= qty * margin_unit), None
        )
        if not tier or tier < market.min_leverage:
            result.reasons.append("NO_RISK_TIER")
            return result
        result.max_leverage = min(tier, market.max_leverage)
        leverage = step(min(calc.leverage, result.max_leverage), market.leverage_step)
        if leverage < market.min_leverage:
            result.reasons.append("LEVERAGE_BELOW_MINIMUM")
            return result
        result.exchange_leverage = leverage
        margin_per_contract = (
            margin_unit / leverage
            + (entry + max(stop_fill, target_fill, entry * (1 + 1 / leverage)))
            * fee
            * size
        )
        headroom = min(
            account.available, account.equity * (risk.max_im_rate - account.im_rate)
        )
        affordable = step(headroom / margin_per_contract, market.step)
        if affordable >= qty:
            break
        qty = affordable
    result.quantity = qty
    result.notional = qty * entry * size
    result.estimated_margin = qty * margin_per_contract
    result.effective_leverage = result.notional / account.equity
    result.initial_risk = qty * loss
    result.funding_reserve = qty * funding
    result.stress_loss = qty * stressed
    result.estimated_cost = qty * (loss - abs(price - stop) * size)
    if (
        qty <= 0
        or qty < market.minimum
        or min(entry, price) * size * qty < market.min_notional
    ):
        result.reasons.append("BELOW_MINIMUM")
    if (
        result.initial_risk > result.budget
        or result.notional > cap
        or qty * margin_per_contract > account.available
    ):
        result.reasons.append("LIMIT_EXCEEDED")
    result.allowed = not result.reasons
    return result
