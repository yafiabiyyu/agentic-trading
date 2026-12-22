"""Deterministic replay on the first full minute after publication."""

from datetime import UTC, timedelta
from decimal import Decimal

from bybit_agent.config import Settings
from bybit_agent.domain.models import Candle
from bybit_agent.domain.trading import Account, Decision, Instrument, Quote
from bybit_agent.risk.engine import BPS, assess, step

MINUTE = 60_000


def window(d: Decision, settings: Settings):
    start = d.created_at.astimezone(UTC).replace(second=0, microsecond=0) + timedelta(
        minutes=1
    )
    end = (
        d.max_holding_until.astimezone(UTC).replace(second=0, microsecond=0)
        if d.action != "WAIT"
        else start + timedelta(minutes=settings.paper.wait_minutes)
    )
    return start, end


def outcome(candles, long, stop, target, complete):
    """A known gap at open precedes intrabar extremes. Ambiguous bars use stop first."""
    for i, bar in enumerate(candles):
        if bar.open <= stop if long else bar.open >= stop:
            return "SL", i, bar.open, False
        if bar.open >= target if long else bar.open <= target:
            return "TP", i, target, False
        hit_stop = bar.low <= stop if long else bar.high >= stop
        hit_target = bar.high >= target if long else bar.low <= target
        if hit_stop:
            return "SL", i, stop, hit_target
        if hit_target:
            return "TP", i, target, False
    if complete:
        return "TIME", len(candles) - 1, candles[-1].close, False
    return None


def simulate(
    settings: Settings,
    d: Decision,
    market: Instrument,
    bars: list[Candle],
    equity: Decimal,
    occupied=False,
    blocked=False,
    daily_remaining=None,
):
    start, end = window(d, settings)
    start_ms = int(start.timestamp() * 1000)
    end_ms = int(end.timestamp() * 1000)
    data = [c for c in bars if start_ms <= c.timestamp_ms < end_ms]
    result = {
        "decision_id": d.decision_id,
        "symbol": d.symbol,
        "action": d.action,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "status": "PENDING",
    }
    if any(c.timestamp_ms != start_ms + i * MINUTE for i, c in enumerate(data)):
        return dict(result, status="GAP")
    if not data:
        return result
    complete = len(data) * MINUTE == end_ms - start_ms
    price = data[0].open
    if complete:
        result.update(
            change_pct=100 * (data[-1].close / price - 1),
            high_pct=100 * (max(c.high for c in data) / price - 1),
            low_pct=100 * (min(c.low for c in data) / price - 1),
        )
    if d.action == "WAIT":
        return dict(result, status="OBSERVED" if complete else "PENDING")
    long = d.action == "LONG"
    signal = outcome(data, long, d.stop_loss, d.take_profit, complete)
    result["signal_exit"] = signal[0] if signal else "PENDING"
    result["signal_ambiguous"] = bool(signal and signal[3])
    account = Account(
        equity=equity,
        available=equity,
        observed_at=start,
        cross=True,
        one_way=True,
        positions=int(occupied),
        orders=0,
        daily_blocked=blocked,
        daily_remaining=daily_remaining,
    )
    verdict = assess(
        settings,
        d,
        market,
        account,
        Quote(bid=price, ask=price, mark=price, observed_at=start),
        start,
    )
    result["risk"] = verdict.model_dump(mode="json")
    if not verdict.allowed:
        return dict(result, status="REJECTED")
    exit_data = outcome(data, long, verdict.stop, verdict.target, complete)
    if not exit_data:
        return dict(result, status="OPEN")
    reason, i, raw_exit, ambiguous = exit_data
    direction = 1 if long else -1
    entry = verdict.entry
    exit_price = step(
        raw_exit * (1 - direction * settings.risk.slippage_bps / BPS),
        market.tick,
        up=not long,
    )
    units = verdict.quantity * market.contract_size
    gross = direction * (exit_price - entry) * units
    fees = (entry + exit_price) * units * settings.risk.fee_bps / BPS
    funding = (
        direction
        * entry
        * units
        * settings.paper.funding_bps_per_8h
        * (i + 1)
        / (480 * BPS)
    )
    net = gross - fees - funding
    return dict(
        result,
        status="CLOSED",
        exit_reason=reason,
        ambiguous=ambiguous,
        exit_at=(start + timedelta(minutes=i + 1)).isoformat(),
        entry=entry,
        exit=exit_price,
        gross=gross,
        fees=fees,
        funding=funding,
        slippage=(abs(entry - price) + abs(exit_price - raw_exit)) * units,
        net=net,
        net_r=net / verdict.initial_risk,
    )
