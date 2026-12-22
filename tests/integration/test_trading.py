import json
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from bybit_agent.config import Settings
from bybit_agent.domain.models import Candle
from bybit_agent.domain.trading import Account, Decision, Instrument, Quote
from bybit_agent.evaluation.replay import fetch_minutes, metrics
from bybit_agent.evaluation.simulator import simulate, window
from bybit_agent.exchange.demo import DemoBroker, DemoTransport
from bybit_agent.execution.engine import reconcile, submit_entry
from bybit_agent.market.universe import rank
from bybit_agent.risk.calculator import calculate
from bybit_agent.risk.engine import assess
from bybit_agent.storage.database import database
from bybit_agent.storage.intents import Conflict, active
from bybit_agent.storage.operations import claim, daily_limit, recover

SYMBOL = "ZEC/USDT:USDT"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        storage={"database_path": tmp_path / "data.db"},
        llm_api_key="local-test",
        llm_model_id="test",
        llm_provider="openai",
        exchange={"symbol": SYMBOL},
        risk={"fee_bps": 0, "slippage_bps": 0},
    )


def plan(action="LONG", entry="100", stop="98", target="104"):
    now = datetime.now(UTC) - timedelta(seconds=2)
    return Decision(
        decision_id="d",
        snapshot_id="s",
        symbol=SYMBOL,
        created_at=now,
        valid_until=now + timedelta(seconds=90),
        max_holding_until=now + timedelta(minutes=60) if action != "WAIT" else None,
        action=action,
        entry_reference=entry,
        stop_loss=stop,
        take_profit=target,
        max_holding_minutes=60 if action != "WAIT" else None,
        thesis_summary="test",
        evidence_ids=["e"],
        invalidation_description="test",
        model_id="test",
        prompt_version="entry_v1",
        analysis_only=True,
        schema_version=1,
    )


class Venue:
    def __init__(self):
        self.rules = Instrument(
            symbol=SYMBOL,
            contract_size=1,
            tick=".01",
            step=".01",
            minimum=".01",
            min_notional=5,
            maximum=500,
            max_leverage=75,
            min_leverage=1,
            leverage_step=".01",
            tiers=[(10000, 75), (50000, 25)],
        )
        now = datetime.now(UTC)
        self.account = Account(
            equity=1000,
            available=1000,
            cross=True,
            one_way=True,
            positions=0,
            orders=0,
            daily_blocked=False,
            leverage=3,
            observed_at=now,
        )
        self.quote = Quote(ask=100, bid=100, mark=100, observed_at=now)
        self.sent = []
        self.leverages = []
        self.cancelled = []
        self.trades = []
        self.order_data = None
        self.pos = {"size": "0", "side": "Buy", "stopLoss": "98", "takeProfit": "104"}
        self.timeout = False

    def account_quote(self):
        return self.account, self.quote

    def set_leverage(self, leverage):
        self.leverages.append(leverage)
        self.account.leverage = leverage

    def submit(self, link, side, qty, **kwargs):
        self.sent.append((link, side, qty, kwargs))
        if self.timeout:
            raise TimeoutError("secret")
        return "other" if kwargs.get("close") else "order"

    def cancel(self, link):
        self.cancelled.append(link)

    def fills(self, start):
        return self.trades

    def order(self, link):
        return self.order_data if link.startswith("bae") else None

    def position(self):
        return self.pos

    def fill(self, qty="1.25", status="Filled"):
        self.order_data = {
            "orderId": "order",
            "orderStatus": status,
            "cumExecQty": qty,
            "side": "Buy",
        }
        self.pos["size"] = qty
        self.trades = [
            {
                "execId": "a",
                "side": "Buy",
                "execPrice": "100",
                "execType": "Trade",
                "execQty": qty,
                "execFee": "0",
                "execTime": "100",
                "orderLinkId": self.sent[0][0],
                "orderId": "order",
            }
        ]


def test_calculator_rounds_like_widget_and_caps_at_exchange(settings):
    c = calculate(D(1000), D(".0025"), D(100), D(97))
    assert (c.risk, c.notional, c.leverage) == (3, 100, 33)
    c = calculate(D(10000), D(".01"), D(100), D("98.7656"))
    assert (c.stop_pct, c.notional, c.leverage) == (D("1.23"), 8130, 81)
    v = Venue()
    d = plan(stop="99")
    result = submit_entry(settings, v, d)
    assert v.leverages == [75]
    assert D(result["risk"]["reference_leverage"]) == 100
    assert D(result["risk"]["exchange_leverage"]) == 75
    assert v.sent[0][2] == D("2.5")
    assert "leverage" not in settings.exchange.model_dump()
    assert not settings.execution.demo_enabled
    with pytest.raises(ValidationError):
        Settings(_env_file=None, exchange={"leverage": 10})


def test_risk_tiers_contract_size_and_costs(settings):
    v = Venue()
    v.rules.contract_size = D(".1")
    v.rules.tiers = [(100, 75), (500, 25)]
    settings.risk.fee_bps = D(6)
    settings.risk.slippage_bps = D(3)
    verdict = assess(settings, plan(), v.rules, v.account, v.quote, datetime.now(UTC))
    assert verdict.allowed and verdict.exchange_leverage == 25
    assert verdict.quantity < D("12.5") and verdict.initial_risk <= D("2.50")
    assert verdict.quantity % v.rules.step == 0
    v.rules.minimum = D(13)
    assert not assess(
        settings, plan(), v.rules, v.account, v.quote, datetime.now(UTC)
    ).allowed


@pytest.mark.parametrize(
    "attribute,value,reason",
    [
        ("positions", 1, "EXISTING_EXPOSURE"),
        ("cross", False, "MARGIN_NOT_CROSS"),
        ("one_way", False, "ONE_WAY_UNVERIFIED"),
        ("observed_at", datetime(2000, 1, 1, tzinfo=UTC), "STALE_ACCOUNT"),
    ],
)
def test_rejections_never_write(settings, attribute, value, reason):
    v = Venue()
    setattr(v.account, attribute, value)
    assert reason in submit_entry(settings, v, plan())["reasons"]
    assert not v.sent and not v.leverages


def test_leverage_verification_and_refresh(settings):
    v = Venue()
    v.set_leverage = lambda leverage: None
    assert submit_entry(settings, v, plan())["state"] == "REJECTED"
    assert not v.sent
    v = Venue()
    d = plan()
    d.decision_id = "next"

    def change(leverage):
        v.account.leverage = leverage
        v.quote.ask = v.quote.bid = v.quote.mark = D(102)

    v.set_leverage = change
    assert "ENTRY_DEVIATION" in submit_entry(settings, v, d)["reasons"]
    assert not v.sent


def test_timeout_restart_protection_close_and_ledger(settings):
    v = Venue()
    v.timeout = True
    assert submit_entry(settings, v, plan())["state"] == "UNKNOWN"
    with pytest.raises(Conflict):
        submit_entry(settings, v, plan())
    assert len(v.sent) == 1
    v.timeout = False
    v.fill()
    v.trades *= 2
    assert reconcile(settings, v)["state"] == "PROTECTED"
    v.pos["stopLoss"] = ""
    assert reconcile(settings, v)["state"] == "CLOSING"
    assert v.sent[-1][1:] == ("Sell", D("1.25"), {"close": True})
    assert reconcile(settings, v)["state"] == "RECOVERY_REQUIRED"
    assert len(v.sent) == 2
    v.trades.append(
        dict(
            v.trades[0],
            execId="b",
            orderId="other",
            orderLinkId=v.sent[-1][0],
            side="Sell",
            execPrice="104",
            execFee="0.2",
            execTime="102",
            closedSize="1.25",
        )
    )
    v.trades.append(
        {"execId": "c", "execTime": "101", "execType": "Funding", "execFee": "0.2"}
    )
    v.pos["size"] = "0"
    done = reconcile(settings, v)
    assert done["state"] == "CLOSED" and D(done["ledger"]["net"]) == D("4.6")
    assert active(settings.storage.database_path) is None
    assert reconcile(settings, v)["state"] == "IDLE"


def test_partial_cancel_fill_race(settings, monkeypatch):
    v = Venue()
    submit_entry(settings, v, plan())
    v.fill(".5", "PartiallyFilled")
    assert reconcile(settings, v)["state"] == "PARTIALLY_FILLED"
    monkeypatch.setattr(
        "bybit_agent.execution.engine.utcnow",
        lambda: datetime.now(UTC) + timedelta(seconds=15),
    )
    assert reconcile(settings, v)["state"] == "CANCEL_PENDING"
    assert v.cancelled == [v.sent[0][0]]
    v.fill("1.25", "Filled")
    v.trades[0]["execQty"] = ".5"
    v.trades.append(dict(v.trades[0], execId="d", execQty=".75"))
    v.pos["stopLoss"] = "0"
    assert reconcile(settings, v)["state"] == "CLOSING"
    assert v.sent[-1][2] == D("1.25")


def test_short_partial_fills_funding_and_slippage():
    from bybit_agent.execution.engine import ledger

    item = {
        "contract_size": "0.5",
        "side": "Sell",
        "quote": {"bid": "100"},
        "risk": {"quantity": "4", "initial_risk": "8", "target": "95", "stop": "104"},
    }

    def fill(price, qty, time):
        return {"execQty": qty, "execPrice": price, "execFee": "0.10", "execTime": time}

    entries = [fill("98", "1", 1000), fill("100", "1", 1200)]
    exits = [{**fill("95", "2", 3000), "stopOrderType": "TakeProfit"}]
    result = ledger(item, entries, exits, [{"execFee": "-0.3"}])
    assert D(result["gross"]) == 4 and D(result["net"]) == 4
    assert D(result["initial_risk"]) == 4 and D(result["net_r"]) == 1
    assert D(result["entry_vwap"]) == 99 and D(result["entry_slippage_bps"]) == 100
    assert result["holding_seconds"] == 2 and D(result["turnover"]) == 194
    with pytest.raises(ValueError, match="Unbalanced"):
        ledger(item, entries[:1], exits, [])
    with pytest.raises(ValueError, match="fee currency"):
        ledger(item, entries, [{**exits[0], "feeCurrency": "EUR"}], [])
    flat = ledger(item, entries, [fill("99", "2", 5000)], [{"execFee": "-0.30"}])
    assert D(flat["net"]) == D(flat["net_r"]) == 0


def test_report_and_reflection_do_not_reenter_market(settings, monkeypatch):
    from bybit_agent.evaluation.quality import post_trade
    from bybit_agent.evaluation.replay import report

    v = Venue()
    item = submit_entry(settings, v, plan())
    with pytest.raises(ValueError, match="closed"):
        post_trade(settings, item["id"], ask_agent=True)
    v.fill()
    now = int(datetime.now(UTC).timestamp() * 1000)
    v.trades[0]["execTime"] = str(now)
    for mark in ("99", "102"):
        v.pos["markPrice"] = mark
        assert reconcile(settings, v)["state"] == "PROTECTED"
    v.trades.extend(
        [
            {
                "execId": "old",
                "execTime": str(now - 500),
                "execType": "Funding",
                "execFee": "777",
            },
            dict(
                v.trades[0],
                execId="exit",
                execTime=str(now + 1000),
                orderId="tp",
                orderLinkId="",
                side="Sell",
                execPrice="104",
                execFee="0.2",
                closedSize="1.25",
                stopOrderType="TakeProfit",
                parentOrderLinkId=v.sent[0][0],
            ),
        ]
    )
    v.pos["size"] = "0"
    assert reconcile(settings, v)["state"] == "CLOSED"
    data = report(settings)["demo_performance"]
    assert (
        data["closed_trades"] == 1 and data["net"] == D("4.8") and data["funding"] == 0
    )
    assert data["closed_equity_curve"][0]["equity"] == D("1004.8")
    assert (
        data["trades"][0]["sampled_mae_pct"] == -1
        and data["trades"][0]["sampled_mfe_pct"] == 2
    )
    calls = []

    async def reflect(cfg, evidence):
        assert "equity" not in str(evidence) and "quantity" not in str(evidence)
        calls.append(evidence)
        return {"opinion": {"assessment": "Pengujian selesai."}}

    monkeypatch.setattr("bybit_agent.agent.reflection.reflect", reflect)
    assert post_trade(settings, item["id"])["opinion"] is None
    stored = post_trade(settings, item["id"], ask_agent=True)
    assert stored == post_trade(settings, item["id"], ask_agent=True)
    assert len(calls) == len(v.sent) == 1


def test_frozen_sample_latches_loss_without_stopping_monitor(settings, monkeypatch):
    from bybit_agent.execution import monitor

    now = datetime.now(UTC)
    path = settings.storage.database_path
    assert not daily_limit(path, now, D(1000), 0.01)
    reader = SimpleNamespace(equity_sample=lambda: (D(980), now))
    assert monitor.sample_equity(settings, reader, "intent")
    assert daily_limit(path, now, D(1000), 0.01)
    reader.equity_sample = lambda: (D(900), now - timedelta(minutes=1))
    with pytest.raises(ValueError, match="Stale"):
        monitor.sample_equity(settings, reader, "intent")


def test_demo_transport_signs_only_expected_demo_writes(settings):
    with pytest.raises(ValueError, match="disabled"):
        DemoBroker(settings, confirmed=True)
    c = DemoTransport({"apiKey": "fixture", "secret": "fixture"})
    c.urls["api"]["private"] = "https://api-demo.bybit.com"
    p = {
        "category": "linear",
        "symbol": "ZECUSDT",
        "buyLeverage": "75",
        "sellLeverage": "75",
    }
    request = c.sign("v5/position/set-leverage", ["private"], "POST", p)
    assert json.loads(request["body"]) == p
    with pytest.raises(ValueError):
        c.sign(
            "v5/position/set-leverage", ["private"], "POST", dict(p, sellLeverage="5")
        )
    order = {
        "category": "linear",
        "symbol": "ZECUSDT",
        "orderLinkId": "bae" + "a" * 32,
        "orderType": "Market",
        "qty": "1",
        "side": "Buy",
        "positionIdx": 0,
        "reduceOnly": False,
    }
    with pytest.raises(ValueError):
        c.sign("v5/order/create", ["private"], "POST", order)
    order.update(
        stopLoss="95",
        takeProfit="110",
        tpslMode="Full",
        slTriggerBy="LastPrice",
        tpTriggerBy="LastPrice",
    )
    assert (
        c.sign("v5/order/create", ["private"], "POST", order)["url"]
        == "https://api-demo.bybit.com/v5/order/create"
    )
    c.urls["api"]["private"] = "https://api.bybit.com"
    with pytest.raises(ValueError):
        c.sign("v5/order/create", ["private"], "POST", order)
    with pytest.raises(ValueError):
        c.sign("v5/position/set-leverage", ["private"], "POST", p)


def bar(d, s, i=0, o=100, h=101, low=99, c=100):
    t = window(d, s)[0] + timedelta(minutes=i)
    return Candle(
        timestamp_ms=int(t.timestamp() * 1000),
        open=o,
        high=h,
        low=low,
        close=c,
        volume=1,
    )


def test_simulation_ignores_past_and_resolves_sl_tp(settings):
    d = plan()
    v = Venue()
    candles = [bar(d, settings, -1, h=111), bar(d, settings, h=106, low=96)]
    result = simulate(settings, d, v.rules, candles, D(1000))
    assert result["ambiguous"] and result["exit_reason"] == "SL"
    assert result["net"] == D("-2.5") and result["net_r"] == -1
    assert (
        simulate(settings, d, v.rules, [bar(d, settings, 1)], D(1000))["status"]
        == "GAP"
    )
    gap = simulate(
        settings,
        d,
        v.rules,
        [bar(d, settings), bar(d, settings, 1, o=95, low=94)],
        D(1000),
    )
    assert gap["exit"] == 95 and gap["net_r"] < -1
    short = plan("SHORT", stop="102", target="96")
    settings.risk.fee_bps = D(6)
    settings.paper.funding_bps_per_8h = D(1)
    won = simulate(settings, short, v.rules, [bar(short, settings, low=95)], D(1000))
    assert (
        won["exit_reason"] == "TP"
        and 0 < won["net"] < won["gross"]
        and won["funding"] < 0
    )
    waiting = plan("WAIT", None, None, None)
    observations = [bar(waiting, settings, i, c=101) for i in range(60)]
    result = simulate(settings, waiting, v.rules, observations, D(1000))
    assert result["change_pct"] == 1 and "net" not in result
    assert metrics([result], D(1000))["win_rate"] is None


def test_schedule_claim_recovery_and_daily_loss(settings):
    path = settings.storage.database_path
    assert claim(path, "entry", SYMBOL, 900000)
    assert not claim(path, "entry", SYMBOL, 900000)
    assert claim(path, "entry", SYMBOL, 1800000)
    now = datetime.now(UTC)
    assert not daily_limit(path, now, D(1000), 0.01)
    assert daily_limit(path, now, D(990), 0.01)
    assert daily_limit(path, now, D(1010), 0.01)
    assert not daily_limit(path, now + timedelta(days=1), D(1010), 0.01)
    with database(path) as con:
        for name, age in [("expired", 121), ("valid", 10)]:
            data = {
                "config": {"analysis": {"timeout_seconds": 60}},
                "started_at": (now - timedelta(seconds=age)).isoformat(),
            }
            con.execute(
                "INSERT INTO analysis_runs VALUES(?,?,'RUNNING',?)",
                (name, "s", json.dumps(data)),
            )
    assert recover(path, now)["abandoned_runs"] == 1
    assert recover(path, now)["abandoned_runs"] == 0


def test_fetch_minutes_limits_end_and_rejects_gaps():
    class Client:
        def fetch_ohlcv(self, symbol, timeframe, since, limit, params):
            assert params["end"] == since + limit * 60000 - 1
            return [[since + i * 60000, 1, 1, 1, 1, 0] for i in range(limit)]

    client = Client()
    assert len(fetch_minutes(client, SYMBOL, 0, 1001 * 60000)) == 1001
    client.fetch_ohlcv = lambda *a, **kw: []
    with pytest.raises(ValueError):
        fetch_minutes(client, SYMBOL, 0, 60000)


def test_scan_filters_contracts_spread_and_limits(settings):
    market = {
        "id": "ZECUSDT",
        "symbol": SYMBOL,
        "swap": True,
        "linear": True,
        "quote": "USDT",
        "settle": "USDT",
        "active": True,
    }
    markets = {k: dict(market, id=k, symbol=k) for k in ("A", "B", "C", "D")}
    markets["A"]["swap"] = False
    settings.schedule.candidates = 1
    quote = {
        "bid1Price": "100",
        "ask1Price": "100.01",
        "highPrice24h": "110",
        "lowPrice24h": "99",
        "turnover24h": "80000000",
    }
    rows = [
        dict(quote, symbol="A"),
        dict(quote, symbol="B", ask1Price="105"),
        dict(quote, symbol="C", turnover24h="25000000"),
        dict(quote, symbol="D", turnover24h="26000000"),
    ]
    assert [r["symbol"] for r in rank(settings, markets, rows)] == ["D"]


def test_screen_balances_liquidity_range_and_spread_after_exclusions(settings):
    names = ("BTC", "ETH", "SOL", "XRP", "SUI", "LINK")
    markets = {
        base: {
            "id": base,
            "base": base,
            "symbol": f"{base}/USDT:USDT",
            "active": True,
            "swap": True,
            "linear": True,
            "quote": "USDT",
            "settle": "USDT",
        }
        for base in names
    }
    rows = [
        {
            "symbol": base,
            "bid1Price": "100",
            "ask1Price": "100.01",
            "highPrice24h": 140,
            "lowPrice24h": 100,
            "turnover24h": 1000000000,
        }
        for base in names
    ]
    rows[3].update(ask1Price="100.09", highPrice24h=102, turnover24h=500000000)
    rows[4].update(highPrice24h=115, turnover24h=60000000)
    rows[5].update(highPrice24h=110, turnover24h=40000000, ask1Price="100.05")
    selected = rank(settings, markets, rows)
    assert [r["symbol"].split("/")[0] for r in selected] == ["SUI", "LINK", "XRP"]
    assert rank(settings, markets, rows[:3]) == []
    settings.schedule.exclude_bases = []
    assert rank(settings, markets, rows) == rank(settings, markets, reversed(rows))
    assert rank(settings, markets, rows)[0]["symbol"] == "BTC/USDT:USDT"


@pytest.fixture
def shortlist(settings, monkeypatch):
    from bybit_agent import opportunities, scheduler
    from bybit_agent.agent.ranking import rank_opportunities

    settings.execution.demo_enabled = True
    symbols = ["XRP/USDT:USDT", "SUI/USDT:USDT", "LINK/USDT:USDT"]
    candidates = [
        {"symbol": s, "turnover_usdt": D(20000000), "range_pct": D(5)} for s in symbols
    ]
    markets = SimpleNamespace(fetch_time=lambda: scheduler.PERIOD + 5000)
    state = SimpleNamespace(
        symbols=symbols,
        venues={},
        brokers=[],
        analyzed=[],
        ranked=[],
        output=[],
        actions=["LONG", "SHORT", "WAIT"],
        choice="SELECT",
        delayed=False,
        rows=candidates,
        markets=markets,
    )
    for sym in symbols:
        v = Venue()
        v.rules.symbol = sym
        v.client = SimpleNamespace(read_retries=0)
        state.venues[sym] = v

    def snapshot(symbol):
        frame = SimpleNamespace(
            candles=[SimpleNamespace(timestamp_ms=0, close=D(100))],
            indicators={"ema_20": 101, "ema_200": 99, "rsi_14": 50, "atr_14": 2},
        )
        return SimpleNamespace(
            symbol=symbol, frames={tf: frame for tf in ("15m", "1h", "4h")}
        )

    async def analyze(scoped, sid, *, prefetch):
        assert prefetch == scoped.schedule.prefetch_evidence
        symbol = scoped.exchange.symbol
        state.analyzed.append(symbol)
        action = state.actions[symbols.index(symbol)]
        if action == "FAILED":
            raise ValueError("sensitive-value")
        if action == "WAIT":
            d = plan(action, None, None, None)
        elif action == "SHORT":
            d = plan("SHORT", stop="102", target="96")
        else:
            d = plan()
        if action == "EXPIRED":
            d.created_at -= timedelta(minutes=2)
            d.valid_until -= timedelta(minutes=2)
        d.decision_id = symbol
        d.symbol = symbol
        d.snapshot_id = sid
        return {"decision": d.model_dump(mode="json")}

    async def compare(message, stream):
        options = json.loads(message)["candidates"]
        state.ranked.append(options)
        assert "equity" not in message and "leverage" not in message
        order = [symbols[1], symbols[0]]
        if state.choice == "INVALID":
            order = [symbols[2], symbols[0]]
        if state.choice == "TIMEOUT":
            raise TimeoutError
        if state.delayed:
            state.venues[symbols[1]].quote.ask = D(105)
            state.venues[symbols[1]].quote.bid = state.venues[symbols[1]].quote.mark = (
                D(105)
            )
        return SimpleNamespace(
            status="COMPLETED",
            content={
                "action": "WAIT" if state.choice == "WAIT" else "SELECT",
                "ordered_symbols": order,
                "reason_summary": "Momentum lebih kuat dan risiko lebih terkendali.",
            },
        )

    async def ranker(s, proposals):
        return await rank_opportunities(
            s, proposals, agent_factory=lambda _: SimpleNamespace(arun=compare)
        )

    def broker(scoped, *, confirmed, markets_from):
        assert confirmed and markets_from is state.venues[scoped.exchange.symbol].client
        assert len(state.analyzed) >= len(state.rows)
        symbol = scoped.exchange.symbol
        state.brokers.append(symbol)
        return state.venues[symbol]

    monkeypatch.setattr(
        scheduler, "BybitReader", lambda _: SimpleNamespace(client=markets)
    )
    monkeypatch.setattr(scheduler, "scan", lambda *_: state.rows)
    monkeypatch.setattr(
        scheduler, "DemoReader", lambda s, **kw: state.venues[s.exchange.symbol]
    )
    monkeypatch.setattr(scheduler, "DemoBroker", broker)
    monkeypatch.setattr(
        scheduler,
        "collect_snapshot",
        lambda reader, path: snapshot(reader.rules.symbol),
    )
    monkeypatch.setattr(scheduler, "save_snapshot", lambda path, snap: snap.symbol)
    monkeypatch.setattr(opportunities, "load_snapshot", lambda path, sid: snapshot(sid))
    monkeypatch.setattr(scheduler, "analyze_snapshot", analyze)
    monkeypatch.setattr(opportunities, "rank_opportunities", ranker)
    monkeypatch.setattr(
        scheduler, "monitor", lambda s, v, item, emit: scheduler.summary(item)
    )

    def run(preview=False):
        return scheduler.cycle(
            settings,
            scheduler.PERIOD,
            scanner=True,
            demo=not preview,
            confirmed=not preview,
            preview_ranking=preview,
            emit=state.output.append,
        )

    state.run = run
    return state


def test_ranking_chooses_later_short_only_and_persists_winner(settings, shortlist):
    from bybit_agent.storage.operations import history

    a, b, c = shortlist.symbols
    result = shortlist.run()
    assert result[-1]["selected_symbol"] == b and result[-1]["ordered_symbols"] == [
        b,
        a,
    ]
    assert result[1]["rank"] == 1 and result[0]["rank"] == 2
    assert "rank" not in result[2] and result[2]["action"] == "WAIT"
    assert {r["symbol"] for r in shortlist.ranked[0]} == {a, b}
    assert all(D(r["net_reward_risk"]) == 2 for r in shortlist.ranked[0])
    assert shortlist.brokers == [b]
    assert (
        len(shortlist.venues[b].sent) == 1 and shortlist.venues[b].sent[0][1] == "Sell"
    )
    assert not any(shortlist.venues[x].leverages for x in (a, c))
    path = settings.storage.database_path
    assert history(path, b)["events"][0]["selected"]
    assert history(path)["events"][0]["selected_symbol"] == b


@pytest.mark.parametrize(
    "choice,status", [("INVALID", "FAILED"), ("WAIT", "WAIT"), ("TIMEOUT", "FAILED")]
)
def test_invalid_ranking_or_abstention_never_submits(shortlist, choice, status):
    shortlist.choice = choice
    row = shortlist.run()[-1]
    assert row["status"] == status and not shortlist.brokers
    if status == "FAILED":
        assert row["error_code"] in ("INVALID_RANKING", "RANKING_TIMEOUT")
    assert "selected_symbol" not in row


def test_ranking_revalidates_price_and_never_falls_back(shortlist):
    shortlist.delayed = True
    result = shortlist.run()
    assert result[-1]["execution"] == {
        "state": "REJECTED",
        "reasons": ["ENTRY_DEVIATION"],
    }
    assert len(shortlist.brokers) == 1
    assert all(not v.sent and not v.leverages for v in shortlist.venues.values())
    shortlist.rows = shortlist.rows[1:]
    assert shortlist.run()[0]["status"] == "DUPLICATE"
    assert len(shortlist.brokers) == 1


def test_dry_run_reads_only_and_does_not_consume_real_scan(settings, shortlist):
    assert shortlist.run(preview=True)[-1]["selected_symbol"] == shortlist.symbols[1]
    assert not shortlist.brokers
    with database(settings.storage.database_path) as con:
        for table in ("execution_intents", "daily_limits"):
            assert not con.execute(f"SELECT 1 FROM {table}").fetchone()
    assert shortlist.run()[-1]["status"] == "SELECTED"
    assert len(shortlist.brokers) == 1


def test_scan_skips_expired_failed_rejected_and_empty(shortlist):
    shortlist.actions = ["EXPIRED", "FAILED", "LONG"]
    shortlist.venues[shortlist.symbols[2]].quote.ask = D(102)
    shortlist.venues[shortlist.symbols[2]].quote.bid = shortlist.venues[
        shortlist.symbols[2]
    ].quote.mark = D(102)
    result = shortlist.run()
    assert result[0]["reasons"] == ["EXPIRED"]
    assert result[1]["status"] == "FAILED"
    assert result[2]["reasons"] == ["ENTRY_DEVIATION"]
    assert "sensitive-value" not in str(result)
    assert not shortlist.ranked and not shortlist.brokers
    shortlist.rows = []
    assert shortlist.run(preview=True)[-1]["status"] == "WAIT"


def test_only_eligible_candidate_has_no_extra_llm_call(shortlist):
    shortlist.actions = ["WAIT", "SHORT", "FAILED"]
    result = shortlist.run()
    assert result[-1]["reason"] == "ONLY_ELIGIBLE_CANDIDATE"
    assert not shortlist.ranked and shortlist.brokers == [shortlist.symbols[1]]


def test_exhausted_clock_recovery_visible_even_if_preflight_fails(
    shortlist, monkeypatch
):
    import ccxt

    from bybit_agent import scheduler

    def failed_preflight(settings, reader, *, record):
        reader.client.read_retries = reader.client.clock_resyncs = 1
        raise ccxt.InvalidNonce("private-response")

    monkeypatch.setattr(scheduler, "preflight", failed_preflight)
    events = shortlist.run(preview=True)
    for event in events[:-1]:
        assert event["stage"] == "preflight"
        assert event["error_type"] == "InvalidNonce"
        assert event["clock_resyncs"] == event["read_retries"] == 1
    assert "private-response" not in str(events)
    assert not shortlist.analyzed and not shortlist.brokers


def test_new_bar_invalidates_entire_selection(shortlist):
    from bybit_agent import scheduler

    shortlist.markets.fetch_time = lambda: 2 * scheduler.PERIOD
    result = shortlist.run()
    assert result[-1]["execution"]["reasons"] == ["CANDLE_ROLLED"]
    assert not shortlist.brokers


@pytest.mark.parametrize(
    "options",
    [["--top", "5"], ["--dry-run"], ["--scan", "--dry-run", "--confirm-demo"]],
)
def test_ambiguous_demo_cli_options_are_rejected(monkeypatch, options):
    from bybit_agent.commands import parse_args

    monkeypatch.setattr(sys, "argv", ["bybit-agent", "run-demo", *options])
    with pytest.raises(SystemExit, match="2"):
        parse_args()


def test_outage_recovery_and_forced_close(settings, monkeypatch):
    v = Venue()
    d = plan()
    submit_entry(settings, v, d)
    v.fill()
    original = v.position

    def unavailable():
        raise TimeoutError("redact-me")

    v.position = unavailable
    result = reconcile(settings, v)
    assert result["state"] == "RECOVERY_REQUIRED" and "redact-me" not in str(result)
    v.position = original
    assert reconcile(settings, v)["state"] == "PROTECTED"
    monkeypatch.setattr(
        "bybit_agent.execution.engine.utcnow", lambda: d.max_holding_until
    )
    assert reconcile(settings, v)["close_reason"] == "MAX_HOLDING"
    assert v.sent[-1][-1] == {"close": True}


@pytest.mark.parametrize("mode", ["schedule", "run-demo", "monitor"])
def test_ctrl_c_stops_continuous_cli_without_new_order(settings, monkeypatch, mode):
    from bybit_agent import cli, scheduler
    from bybit_agent.execution import monitor

    command = "run-demo" if mode == "monitor" else mode
    args = ["bybit-agent", command, "--continuous"]
    if command == "run-demo":
        args.append("--confirm-demo")
    settings.execution.demo_enabled = True
    monkeypatch.setattr(sys, "argv", args)
    monkeypatch.setattr(cli, "load_settings", lambda *args, **kwargs: settings)
    messages = []
    monkeypatch.setattr(cli, "emit", messages.append)
    client = SimpleNamespace(fetch_time=lambda: scheduler.PERIOD + 10000)
    monkeypatch.setattr(
        scheduler, "BybitReader", lambda _: SimpleNamespace(client=client)
    )
    venue = Venue()
    monkeypatch.setattr(scheduler, "DemoBroker", lambda *a, **kw: venue)
    sleeps = []

    def interrupt(seconds):
        sleeps.append(seconds)
        raise KeyboardInterrupt

    if mode == "monitor":
        intent = submit_entry(settings, venue, plan())
        venue.fill()
        monkeypatch.setattr(
            monitor, "time", SimpleNamespace(time=lambda: 0, sleep=interrupt)
        )
    else:
        monkeypatch.setattr(
            scheduler, "cycle", lambda *a, **kw: [{"status": "SUCCEEDED"}]
        )
        monkeypatch.setattr(scheduler, "time", SimpleNamespace(sleep=interrupt))

    cli.main()
    assert len(sleeps) == 1
    assert messages[-1]["status"] == "STOPPED"
    assert messages[-1]["reason"] == "CTRL_C"
    assert ("reconcile" in messages[-1].get("hint", "")) == (command == "run-demo")
    assert not venue.cancelled
    if mode == "monitor":
        current = active(settings.storage.database_path)
        assert current["id"] == intent["id"] and current["state"] == "PROTECTED"
        assert len(venue.sent) == 1  # Only the fixture entry, no close.
    else:
        assert not venue.sent
        assert sleeps == [895]  # Next close plus the five-second buffer.


def test_interrupted_cycle_keeps_candle_claim(settings, monkeypatch):
    from bybit_agent import scheduler

    def interrupt(_, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(scheduler, "BybitReader", interrupt)
    with pytest.raises(KeyboardInterrupt):
        scheduler.cycle(settings, scheduler.PERIOD)
    with database(settings.storage.database_path) as con:
        assert con.execute("SELECT status FROM events").fetchone()[0] == "INTERRUPTED"
    assert scheduler.cycle(settings, scheduler.PERIOD)[0]["status"] == "DUPLICATE"


def test_demo_schedule_verifies_before_trade_and_skips_duplicates(
    settings, monkeypatch
):
    from bybit_agent import scheduler

    v = Venue()
    settings.execution.demo_enabled = True
    close = 900000
    snapshot = SimpleNamespace(
        frames={"15m": SimpleNamespace(candles=[SimpleNamespace(timestamp_ms=0)])}
    )
    v.client = SimpleNamespace(read_retries=0)
    monkeypatch.setattr(scheduler, "DemoReader", lambda s, **kwargs: v)
    monkeypatch.setattr(scheduler, "collect_snapshot", lambda reader, path: snapshot)
    monkeypatch.setattr(scheduler, "save_snapshot", lambda path, snap: "s")

    def broker(s, confirmed, markets_from):
        assert confirmed and markets_from is v.client
        return v

    monkeypatch.setattr(scheduler, "DemoBroker", broker)

    async def analyze(s, sid, *, prefetch):
        assert not prefetch
        return {"decision": plan().model_dump(mode="json")}

    monkeypatch.setattr(scheduler, "analyze_snapshot", analyze)

    def rejected(*args, **kwargs):
        v.order_data = {
            "orderStatus": "Rejected",
            "orderId": "order",
            "cumExecQty": "0",
            "side": "Buy",
        }
        return "order"

    v.submit = rejected
    result = scheduler.cycle(settings, close, demo=True, confirmed=True)
    assert result[0]["execution"]["state"] == "REJECTED"
    assert v.leverages == [50]
    assert (
        scheduler.cycle(settings, close, demo=True, confirmed=True)[0]["status"]
        == "DUPLICATE"
    )


def test_close_on_valid_review_keeps_monitoring(settings, monkeypatch):
    from bybit_agent.execution import monitor

    v = Venue()
    intent = submit_entry(settings, v, plan())
    v.fill()
    next_close = (
        int(datetime.fromisoformat(intent["created"]).timestamp()) // 900 + 1
    ) * 900
    clock = SimpleNamespace(time=lambda: next_close + sum(loops))
    monkeypatch.setattr(
        monitor,
        "review_position",
        lambda s, item: {
            "status": "SUCCEEDED",
            "valid_until": (datetime.now(UTC) + timedelta(seconds=30)).isoformat(),
            "review": {"action": "CLOSE"},
        },
    )
    loops = []

    def poll(seconds):
        if not loops:
            with database(settings.storage.database_path) as con:
                assert not con.execute(
                    "SELECT 1 FROM events WHERE kind='review'"
                ).fetchone()
        loops.append(seconds)
        if len(loops) > 20:
            pytest.fail("position not closed")
        if len(v.sent) > 1:
            v.pos["size"] = "0"
            v.trades.append(
                dict(
                    v.trades[0],
                    execId="b",
                    orderId="other",
                    orderLinkId=v.sent[-1][0],
                    side="Sell",
                    execPrice="101",
                    closedSize="1.25",
                )
            )

    clock.sleep = poll
    monkeypatch.setattr(monitor, "time", clock)
    done = monitor.monitor(settings, v, intent, lambda event: None)
    assert done["state"] == "CLOSED" and done["close_reason"] == "AGENT_CLOSE"
    assert len(v.sent) == 2
