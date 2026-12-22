"""Freeze forward candles separately from the entry snapshots and replay chronologically."""

import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal

from bybit_agent.domain.models import Candle
from bybit_agent.domain.trading import Decision, Instrument
from bybit_agent.evaluation.quality import demo_performance, quality_report
from bybit_agent.evaluation.simulator import MINUTE, simulate, window
from bybit_agent.exchange.bybit_ccxt import BybitReader
from bybit_agent.market.universe import instrument
from bybit_agent.storage.database import database, load_snapshot
from bybit_agent.storage.operations import encode


def experiment(settings, symbol):
    params = {
        "version": "minute-v2",
        "paper": settings.paper.model_dump(mode="json"),
        "risk": settings.risk.model_dump(mode="json"),
        "symbol": symbol,
        "sizing": "xbtusd-v1",
        "deviation": settings.analysis.max_entry_deviation_fraction,
    }
    return hashlib.sha256(encode(params).encode()).hexdigest(), params


def fetch_minutes(client, symbol, start_ms, until_ms):
    bars = []
    while start_ms < until_ms:
        end = min(until_ms, start_ms + 1000 * MINUTE)
        rows = client.fetch_ohlcv(
            symbol,
            "1m",
            since=start_ms,
            limit=(end - start_ms) // MINUTE,
            params={"end": end - 1},
        )
        if [r[0] for r in rows] != list(range(start_ms, end, MINUTE)):
            raise ValueError("Incomplete historical minute data")
        for t, o, h, l, c, v in rows:
            bars.append(
                Candle(timestamp_ms=t, open=o, high=h, low=l, close=c, volume=v)
            )
        start_ms = end
    return bars


def inputs(
    path,
    settings,
    d,
    client,
    now_ms,
    *,
    cache_key=None,
    end_at=None,
    frozen_market=None,
):
    start, end = window(d, settings)
    key = cache_key or d.decision_id
    if end_at is not None:
        end = end_at
    since = int(start.timestamp() * 1000)
    until = int(end.timestamp() * 1000)
    with database(path) as con:
        row = con.execute(
            "SELECT payload FROM evaluation_inputs WHERE decision_id=?",
            (key,),
        ).fetchone()
    cached = json.loads(row[0]) if row else None
    bars = [Candle.model_validate(b) for b in cached["bars"]] if cached else []
    market = Instrument.model_validate(cached["instrument"]) if cached else None
    if market and frozen_market and market != frozen_market:
        raise ValueError("Instrument differs from frozen metadata")
    if cache_key and not frozen_market:
        raise ValueError("Registered replay requires frozen instrument metadata")
    market = frozen_market or market
    if client:
        market = market or instrument(client.market(d.symbol), client)
        stop = min(now_ms // MINUTE * MINUTE, until)
        next_ms = since + len(bars) * MINUTE
        if next_ms < stop or not cached:
            if next_ms < stop:
                bars += fetch_minutes(client, d.symbol, next_ms, stop)
            payload = {
                "instrument": market.model_dump(mode="json"),
                "bars": [b.model_dump(mode="json") for b in bars],
            }
            with database(path) as con:
                con.execute(
                    """INSERT INTO evaluation_inputs VALUES(?,?) ON CONFLICT(decision_id)
                DO UPDATE SET payload=excluded.payload WHERE
                json_array_length(excluded.payload,'$.bars')>json_array_length(payload,'$.bars')""",
                    (key, encode(payload)),
                )
    return market, bars


class Portfolio:
    """Carry realized PnL and occupancy forward without looking past each entry."""

    def __init__(self, settings):
        self.settings = settings
        self.equity = settings.paper.initial_equity
        self.day = None
        self.active_until = None
        self.pending_pnl = Decimal(0)

    def advance(self, day):
        if self.day != day:
            self.day = day
            self.opening = self.equity
            self.blocked = False

    def apply(self, d, market, bars):
        start, _ = window(d, self.settings)
        if self.active_until and self.active_until <= start:
            self.advance(self.active_until.date())
            self.equity += self.pending_pnl
            self.active_until = None
            self.blocked |= self.equity <= self.opening * (
                1 - Decimal(str(self.settings.risk.daily_loss_equity_fraction))
            )
        self.advance(start.date())
        result = simulate(
            self.settings,
            d,
            market,
            bars,
            self.equity,
            bool(self.active_until),
            self.blocked,
            daily_remaining=max(
                Decimal(0),
                self.equity
                - self.opening
                * (1 - Decimal(str(self.settings.risk.daily_loss_equity_fraction))),
            ),
        )
        if result["status"] == "GAP":
            raise ValueError("Gap in evaluation data")
        if result["status"] in ("OPEN", "CLOSED"):
            self.active_until = datetime.fromisoformat(
                result.get("exit_at", result["end"])
            )
            self.pending_pnl = result.get("net", Decimal(0))
        return result


def replay(settings, symbol=None, offline=False, client=None):
    path = settings.storage.database_path
    key, params = experiment(settings, symbol)
    with database(path) as con:
        rows = con.execute(
            """SELECT d.payload,a.payload FROM decisions d JOIN analysis_runs a ON a.id=d.id
         WHERE a.status='SUCCEEDED' AND (? IS NULL OR d.symbol=?) ORDER BY d.available_at,d.id""",
            (symbol, symbol),
        ).fetchall()
    if not rows:
        return {"experiment": key, "results": []}
    if offline:
        client = None
    else:
        client = client or BybitReader(settings).client
        client.load_markets()
    now_ms = client.fetch_time() if client else None
    portfolio = Portfolio(settings)
    results = []
    for raw, audit in rows:
        d = Decision.model_validate_json(raw)
        meta = json.loads(audit)
        snap = load_snapshot(path, d.snapshot_id)
        if snap.symbol != d.symbol or snap.collected_at > d.created_at:
            raise ValueError("Decision and source snapshot disagree")
        market, bars = inputs(
            path, settings, d, client, now_ms, frozen_market=snap.instrument
        )
        if not market:
            raise ValueError("No cached evaluation inputs. Run evaluate online first")
        result = portfolio.apply(d, market, bars)
        frame = snap.frames["15m"]
        bias = frame.trend.price_vs_ema200
        result.update(
            metadata_source="snapshot" if snap.instrument else "refresh_time",
            model=d.model_id,
            prompt=d.prompt_version,
            prompt_hash=meta["prompt_hash"],
            config_hash=meta["config_hash"],
            snapshot_id=d.snapshot_id,
            parameters=params,
            baseline=bias,
        )
        if "change_pct" in result:
            result["baseline_pct"] = (
                result["change_pct"] * {"above": 1, "below": -1, "at": 0}[bias]
            )
            result["direction_pct"] = (
                result["change_pct"] * {"LONG": 1, "SHORT": -1, "WAIT": 0}[d.action]
            )
        results.append(result)
    with database(path) as con:
        con.executemany(
            """INSERT OR REPLACE INTO evaluations VALUES(?,?,?)""",
            [(x["decision_id"], key, encode(x)) for x in results],
        )
    return {"experiment": key, "results": results}


def metrics(items, initial):
    trades = sorted(
        [r for r in items if r["status"] == "CLOSED"], key=lambda r: r["exit_at"]
    )
    pnl = [Decimal(r["net"]) for r in trades]
    equity = peak = initial
    drawdown = Decimal(0)
    curve = []
    for r, value in zip(trades, pnl, strict=True):
        equity += value
        peak = max(peak, equity)
        drawdown = max(drawdown, (peak - equity) / peak)
        curve.append({"at": r["exit_at"], "equity": equity})
    gain = sum(p for p in pnl if p > 0)
    loss = -sum(p for p in pnl if p < 0)
    waits = [abs(Decimal(r["change_pct"])) for r in items if r["status"] == "OBSERVED"]
    paired = [r for r in items if "baseline_pct" in r]
    return {
        "statuses": dict(Counter(r["status"] for r in items)),
        "trades": len(trades),
        "signals": dict(Counter(r["signal_exit"] for r in items if "signal_exit" in r)),
        "wait_mean_abs_pct": sum(waits) / len(waits) if waits else None,
        "paired_count": len(paired),
        "mean_direction_pct": sum(Decimal(r["direction_pct"]) for r in paired)
        / len(paired)
        if paired
        else None,
        "mean_ema200_pct": sum(Decimal(r["baseline_pct"]) for r in paired) / len(paired)
        if paired
        else None,
        "net": sum(pnl),
        "fees": sum(Decimal(r["fees"]) for r in trades),
        "funding": sum(Decimal(r["funding"]) for r in trades),
        "win_rate": sum(v > 0 for v in pnl) / len(pnl) if pnl else None,
        "profit_factor": gain / loss if loss else None,
        "expectancy_r": sum(Decimal(r["net_r"]) for r in trades) / len(trades)
        if trades
        else None,
        "closed_drawdown_fraction": drawdown if trades else None,
        "curve": curve,
    }


def report(settings, symbol=None):
    key, params = experiment(settings, symbol)
    with database(settings.storage.database_path) as con:
        rows = [
            json.loads(r[0])
            for r in con.execute(
                "SELECT payload FROM evaluations WHERE experiment=?", (key,)
            )
        ]
        counts = dict(
            con.execute("SELECT status,count(*) FROM analysis_runs GROUP BY status")
        )
        telemetry = con.execute("""SELECT
            coalesce(sum(json_extract(payload,'$.usage.total_tokens')),0),
            coalesce(sum(json_array_length(payload,'$.tool_errors')),0),
            coalesce(sum(json_array_length(payload,'$.attempts')>1),0),
            avg(json_extract(payload,'$.duration_seconds'))
            FROM analysis_runs""").fetchone()
        demo = [
            json.loads(r[0])
            for r in con.execute(
                "SELECT payload FROM execution_intents WHERE (? IS NULL OR symbol=?)",
                (symbol, symbol),
            )
        ]
        actual = demo_performance(con, demo)
    groups = defaultdict(list)
    for r in rows:
        groups[(r["model"], r["prompt"], r["prompt_hash"], r["config_hash"])].append(r)
    return {
        "experiment": key,
        "parameters": params,
        "decision_quality": quality_report(settings, symbol),
        "demo_performance": actual,
        "all_analysis_runs": counts,
        "all_run_metrics": dict(
            zip(
                (
                    "reported_tokens",
                    "tool_errors",
                    "corrected_runs",
                    "mean_duration_seconds",
                ),
                telemetry,
                strict=True,
            )
        ),
        "paper": metrics(rows, settings.paper.initial_equity),
        "by_version": [
            {
                "model": k[0],
                "prompt": k[1],
                "prompt_hash": k[2],
                "config_hash": k[3],
                **metrics(g, settings.paper.initial_equity),
            }
            for k, g in groups.items()
        ],
        "demo": [
            {
                "id": x["id"],
                "symbol": x["symbol"],
                "state": x["state"],
                "ledger": x.get("ledger"),
            }
            for x in demo
        ],
    }
