"""Failure injection against the same journal and supervisor used by the Demo CLI."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_trading import Venue, plan
from test_trading import settings as trading_settings

from bybit_agent.exchange.demo import DemoReader, DemoTransport, WalletReader
from bybit_agent.exchange.private_stream import relevant
from bybit_agent.execution import monitor
from bybit_agent.execution.audit import check_ledger
from bybit_agent.execution.engine import reconcile, submit_entry
from bybit_agent.storage.control import beat, exclusive_writer, health, set_mode
from bybit_agent.storage.database import database
from bybit_agent.storage.intents import active, stored_fills
from bybit_agent.storage.operations import daily_limit

settings = trading_settings


def opened(settings):
    v = Venue()
    item = submit_entry(settings, v, plan())
    v.fill()
    return v, item


def exit_fill(v, quantity="1.25", **kwargs):
    return {
        **v.trades[0],
        "execId": "b",
        "orderId": "other",
        "orderLinkId": v.sent[-1][0],
        "side": "Sell",
        "closedSize": quantity,
        "execQty": quantity,
        "execTime": "101",
        "execPrice": "104",
        **kwargs,
    }


def test_remaining_daily_stress_and_nonpositive_latch(settings):
    path = settings.storage.database_path
    now = datetime.now(UTC)
    daily_limit(path, now, D(1000), 0.01)
    v = Venue()
    v.account.equity = D(991)
    result = submit_entry(settings, v, plan())
    assert D(result["risk"]["budget"]) == 1
    assert D(result["risk"]["initial_risk"]) < D(result["risk"]["stress_loss"]) <= 1
    assert daily_limit(path, now, D(0), 0.01)
    assert daily_limit(path, now, D(1010), 0.01)


@pytest.mark.parametrize(
    "key,value,reason",
    [
        ("im_rate", D("0.5"), "CROSS_MARGIN_USAGE"),
        ("mm_rate", D("0.3"), "CROSS_MARGIN_USAGE"),
        ("collateral_ok", False, "CROSS_COLLATERAL_OR_EXPOSURE"),
        ("outstanding_margin", D("0.1"), "CROSS_COLLATERAL_OR_EXPOSURE"),
    ],
)
def test_account_stress(settings, key, value, reason):
    v = Venue()
    setattr(v.account, key, value)
    assert reason in submit_entry(settings, v, plan())["reasons"]
    assert not v.sent and not v.leverages


def test_basis_tight_stop_and_funding(settings):
    v = Venue()
    v.quote.mark = D(101)
    assert "MARK_DEVIATION" in submit_entry(settings, v, plan())["reasons"]
    v.quote.mark = D(100)
    assert "STOP_TOO_TIGHT" in submit_entry(settings, v, plan(stop="99.95"))["reasons"]
    v.quote.next_funding_at = datetime.now(UTC) + timedelta(minutes=30)
    assert "FUNDING_UNVERIFIED" in submit_entry(settings, v, plan())["reasons"]
    v.quote.funding_rate = D("0.001")
    result = submit_entry(settings, v, plan())
    assert D(result["risk"]["funding_reserve"]) > 0


@pytest.mark.parametrize("key,value", [("execPrice", "101"), ("execFee", "0.3")])
def test_slipped_entry_or_excess_fee_exits_once(settings, key, value):
    v, _ = opened(settings)
    v.trades[0][key] = value
    result = reconcile(settings, v)
    assert result["actual"]["breach"] and result["close_reason"] == "POST_FILL_RISK"
    assert v.sent[-1][3] == {"close": True}
    assert reconcile(settings, v)["state"] == "RECOVERY_REQUIRED" and len(v.sent) == 2


def test_empty_fills_never_promote_to_protected(settings):
    v, _ = opened(settings)
    v.trades = []
    assert reconcile(settings, v)["state"] == "UNKNOWN"


def test_protection_survives_private_history_outage(settings):
    v, _ = opened(settings)
    assert reconcile(settings, v)["state"] == "PROTECTED"
    v.fills = Mock(side_effect=TimeoutError)
    assert reconcile(settings, v)["state"] == "RECOVERY_REQUIRED"
    v.pos["stopLoss"] = ""
    v.order = Mock(side_effect=TimeoutError)
    result = reconcile(settings, v)
    assert result["close_reason"] == "MISSING_PROTECTION"
    assert len(v.sent) == 2
    assert reconcile(settings, v)["state"] == "RECOVERY_REQUIRED" and len(v.sent) == 2


def test_replaced_position_never_closed(settings):
    v, _ = opened(settings)
    v.pos["seq"] = 10
    assert reconcile(settings, v)["state"] == "PROTECTED"
    v.pos.update(seq=11, stopLoss="")
    assert reconcile(settings, v)["reason"] == "POSITION_REPLACED"
    assert len(v.sent) == 1


def test_foreign_trigger_and_conflicting_fill_fail_closed(settings):
    v, item = opened(settings)
    v.trades.append(
        exit_fill(
            v, orderLinkId="", parentOrderLinkId="foreign", stopOrderType="TakeProfit"
        )
    )
    v.pos["size"] = "0"
    assert reconcile(settings, v)["reason"] == "UNATTRIBUTED_FILL"
    assert not stored_fills(settings.storage.database_path, item)
    v.trades.pop()
    v.trades.append(dict(v.trades[0], execQty="1"))
    assert reconcile(settings, v)["reason"] == "CONFLICTING_EXECUTION"
    assert active(settings.storage.database_path)


def test_trigger_must_be_attached(settings):
    v, _ = opened(settings)
    v.trades.append(exit_fill(v, orderLinkId="", stopOrderType="StopLoss"))
    v.pos["size"] = "0"
    v.lookup_order = Mock(
        return_value={
            "parentOrderLinkId": v.sent[0][0],
            "side": "Sell",
            "stopOrderType": "StopLoss",
            "reduceOnly": True,
        }
    )
    assert reconcile(settings, v)["state"] == "CLOSED"
    v.lookup_order.assert_called_once_with("orderId", "other")


def test_residual_only_after_final_confirmed_partial(settings):
    v, _ = opened(settings)
    assert reconcile(settings, v, close_reason="MAX_HOLDING")["state"] == "CLOSING"
    v.pos["size"] = "0.50"
    v.trades.append(exit_fill(v, "0.75"))
    close = {
        "orderId": "other",
        "orderStatus": "PartiallyFilled",
        "cumExecQty": "0.75",
        "reduceOnly": True,
        "side": "Sell",
    }
    v.order = lambda link: v.order_data if link.startswith("bae") else close
    assert reconcile(settings, v)["state"] == "CLOSING" and len(v.sent) == 2
    close["orderStatus"] = "PartiallyFilledCanceled"

    def submit(link, side, qty, **kwargs):
        v.sent.append((link, side, qty, kwargs))
        return "residual"

    v.submit = submit
    result = reconcile(settings, v)
    assert len(result["close_attempts"]) == 2
    assert v.sent[-1][0] != v.sent[-2][0] and v.sent[-1][0].startswith("bac")
    assert v.sent[-1][1:] == ("Sell", D(".50"), {"close": True})
    assert reconcile(settings, v)["state"] == "RECOVERY_REQUIRED" and len(v.sent) == 3
    v.trades.append(exit_fill(v, ".50", execId="c", execTime="102", orderId="residual"))
    v.pos["size"] = "0"
    done = reconcile(settings, v)
    assert done["state"] == "CLOSED" and done["ledger"]["exit_fills"] == 2


def test_close_timeout_no_retry_or_expired_review(settings):
    v, _ = opened(settings)
    assert (
        reconcile(
            settings,
            v,
            close_reason="AGENT_CLOSE",
            valid_until=datetime.now(UTC) - timedelta(seconds=1),
        )["state"]
        == "PROTECTED"
    )
    v.timeout = True
    assert reconcile(settings, v, close_reason="MAX_HOLDING")["state"] == "UNKNOWN"
    for _ in range(5):
        assert reconcile(settings, v)["state"] == "RECOVERY_REQUIRED"
    assert len(v.sent) == 2


def test_monitor_recovers_after_more_than_three_failures(settings, monkeypatch):
    v, item = opened(settings)
    position = v.position
    v.position = Mock(side_effect=[TimeoutError()] * 4 + [position(), position()])
    events = []

    def wait(_):
        if v.position.call_count == 5:
            v.pos["size"] = "0"
            v.trades.append(
                exit_fill(
                    v,
                    orderLinkId="",
                    parentOrderLinkId=v.sent[0][0],
                    stopOrderType="TakeProfit",
                )
            )

    monkeypatch.setattr(monitor, "time", SimpleNamespace(time=lambda: 0, sleep=wait))
    assert monitor.monitor(settings, v, item, events.append)["state"] == "CLOSED"
    assert sum(e.get("code") == "RECOVERY_REQUIRED" for e in events) == 2
    assert len(v.sent) == 1


def test_interlock_and_watchdog_status(settings, tmp_path):
    path = settings.storage.database_path
    assert health(settings)["reasons"] == ["DATABASE_MISSING"] and not path.exists()
    with (
        exclusive_writer(settings, root=tmp_path),
        pytest.raises(ValueError, match="writer"),
        exclusive_writer(settings, root=tmp_path),
    ):
        pytest.fail("two writers")
    with exclusive_writer(settings, root=tmp_path):
        beat(path, "controller")
    assert health(settings)["status"] == "HEALTHY"
    v = Venue()
    for mode in ["PAUSE_ENTRY", "CLOSE_ONLY", "EMERGENCY"]:
        set_mode(path, mode)
        assert "ENTRY_DISABLED" in submit_entry(settings, v, plan())["reasons"]
    assert not v.sent and not v.leverages
    set_mode(path, "RUNNING")
    v, item = opened(settings)
    assert "STALE_SUPERVISOR" in health(settings)["reasons"]
    beat(path, "supervisor", intent=item["id"])
    assert health(settings)["status"] == "HEALTHY"
    set_mode(path, "EMERGENCY")
    assert reconcile(settings, v)["close_reason"] == "EMERGENCY"
    assert len(v.sent) == 2


def test_independent_transaction_audit(settings):
    v, _ = opened(settings)
    reconcile(settings, v, close_reason="AGENT_CLOSE")
    v.trades.append(exit_fill(v))
    v.pos["size"] = "0"
    item = reconcile(settings, v)
    rows = [
        {
            "type": "TRADE",
            "tradeId": t["execId"],
            "id": t["execId"],
            "orderId": t["orderId"],
            "currency": "USDT",
            "cashFlow": str(5 * i),
            "fee": "0",
            "funding": "0",
            "change": str(5 * i),
        }
        for i, t in enumerate(v.trades)
    ]
    v.transactions = lambda *_: rows
    path = settings.storage.database_path
    assert "LEDGER_UNVERIFIED" in health(settings)["reasons"]
    with pytest.raises(ValueError, match="Audit pending"):
        set_mode(path, "RUNNING")
    assert check_ledger(path, v, item)["status"] == "MATCHED"
    assert not health(settings)["ledger_pending"]
    rows[-1]["funding"] = "0.05"
    assert "FUNDING_MISMATCH" in check_ledger(path, v, item)["issues"]
    with database(path) as con:
        assert (
            con.execute(
                "SELECT COUNT(*) FROM execution_events WHERE state='LEDGER_AUDIT'"
            ).fetchone()[0]
            == 2
        )


def test_wallet_reader_does_not_load_instruments(settings, monkeypatch):
    from pydantic import SecretStr

    settings.api_key = settings.api_secret = SecretStr("fake")
    monkeypatch.setattr(
        WalletReader, "market", lambda *_: pytest.fail("instrument lookup")
    )
    reader = WalletReader(settings)
    assert reader.client.urls["api"]["private"] == "https://api-demo.bybit.com"


def test_ticker_zero_and_private_topic():
    reader = object.__new__(DemoReader)
    reader.params = {"symbol": "ONEUSDT"}
    ticker = {
        "symbol": "ONEUSDT",
        "bid1Price": "10",
        "ask1Price": "11",
        "markPrice": "10",
        "nextFundingTime": "0",
    }
    reader.client = SimpleNamespace(
        public_get_v5_market_tickers=lambda _: {
            "result": {"list": [ticker]},
            "time": 100,
        }
    )
    assert reader.market_quote().next_funding_at is None
    event = {"topic": "execution", "data": [ticker]}
    assert relevant(event, "ONEUSDT")
    assert not relevant(event, "TWOUSDT") and not relevant(
        {"topic": "wallet", "data": [ticker]}, "ONEUSDT"
    )


def test_watchdog_is_passive_without_consent_and_takes_over_only_stale_intents(
    settings, tmp_path, monkeypatch
):
    from bybit_agent.exchange import demo
    from bybit_agent.execution import watchdog
    from bybit_agent.storage.control import prometheus

    v, item = opened(settings)
    settings.execution.demo_enabled = True
    monkeypatch.setattr(
        watchdog, "exclusive_writer", lambda s: exclusive_writer(s, root=tmp_path)
    )

    def interrupt(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(watchdog, "time", SimpleNamespace(sleep=interrupt))
    broker = Mock(return_value=v)
    monkeypatch.setattr(demo, "DemoBroker", broker)
    handler = Mock()
    monkeypatch.setattr(monitor, "resume", handler)
    for confirmed in (False, True):
        with pytest.raises(KeyboardInterrupt):
            watchdog.watchdog(settings, confirmed, lambda event: None)
        assert broker.call_count == handler.call_count == int(confirmed)
    beat(settings.storage.database_path, "supervisor", intent=item["id"])
    with pytest.raises(KeyboardInterrupt):
        watchdog.watchdog(settings, True, lambda event: None)
    assert handler.call_count == 1 and len(v.sent) == 1
    metrics = prometheus(health(settings))
    assert "bybit_demo_active_intent 1" in metrics and item["id"] not in metrics


def test_supervisor_waits_out_private_restriction_and_keeps_heartbeat(
    settings, monkeypatch
):
    from bybit_agent.storage.control import pause_private

    v, item = opened(settings)
    v.position = Mock(side_effect=AssertionError("no network during cooldown"))
    pause_private(settings.storage.database_path)

    def interrupt(_):
        raise KeyboardInterrupt

    monkeypatch.setattr(monitor, "time", SimpleNamespace(sleep=interrupt))
    with pytest.raises(KeyboardInterrupt):
        monitor.monitor(settings, v, item, lambda _: None)
    assert not v.position.called
    assert (
        health(settings)["components"]["supervisor"]["state"]
        == "BYBIT_PRIVATE_COOLDOWN"
    )
    assert len(v.sent) == 1


def test_resume_uses_frozen_rules_for_legacy_intent(settings):
    from bybit_agent.storage.intents import recovery_input

    _, item = opened(settings)
    market = item.pop("market")
    assert recovery_input(settings.storage.database_path, item) == {"market": market}
    item["symbol"] = "OTHER/USDT:USDT"
    assert recovery_input(settings.storage.database_path, item) is None


def test_trigger_requires_full_size_parent_and_correct_trigger():
    venue = object.__new__(DemoReader)
    venue.params = {"symbol": "ONEUSDT"}
    position = {"side": "Buy", "size": "2", "stopLoss": "98", "takeProfit": "104"}
    rows = [
        {
            "symbol": "ONEUSDT",
            "parentOrderLinkId": "bae",
            "stopOrderType": kind,
            "triggerBy": "LastPrice",
            "tpslMode": "Full",
            "orderType": "Market",
            "orderStatus": "Untriggered",
            "triggerPrice": price,
            "side": "Sell",
            "positionIdx": 0,
            "reduceOnly": True,
            "qty": "2",
        }
        for kind, price in [("StopLoss", "98"), ("TakeProfit", "104")]
    ]
    venue.client = SimpleNamespace(
        private_get_v5_order_realtime=lambda _: {"result": {"list": rows}}
    )
    assert venue.protection("bae", position)
    for key, value in (
        ("qty", "1"),
        ("parentOrderLinkId", "foreign"),
        ("triggerBy", "MarkPrice"),
        ("tpslMode", "Partial"),
    ):
        original = rows[0][key]
        rows[0][key] = value
        assert not venue.protection("bae", position)
        rows[0][key] = original


def test_transport_rejects_additional_order_fields():
    client = DemoTransport({"apiKey": "test", "secret": "test"})
    order = {
        "category": "linear",
        "symbol": "ONEUSDT",
        "orderLinkId": "bac" + "a" * 32,
        "orderType": "Market",
        "qty": "1",
        "side": "Sell",
        "positionIdx": 0,
        "reduceOnly": True,
        "triggerPrice": "1",
    }
    with pytest.raises(ValueError, match="Blocked"):
        client.sign("v5/order/create", ["private"], "POST", order)
