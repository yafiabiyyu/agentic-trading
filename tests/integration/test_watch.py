import asyncio
import json
import sys
from types import SimpleNamespace

import aiohttp
import pytest

from bybit_agent import cli, scheduler, watch
from bybit_agent.agent.analysis import AnalysisError
from bybit_agent.config import Settings
from bybit_agent.exchange.public_stream import PERIOD_MS, Kline, consume
from bybit_agent.storage.operations import history

BTC = "BTC/USDT:USDT"
ETH = "ETH/USDT:USDT"
SOL = "SOL/USDT:USDT"
CLIENT = SimpleNamespace(market=lambda s: {"id": s.split("/")[0] + "USDT"})


def bar(closed=False, start=0):
    return Kline(
        start=start,
        end=start + PERIOD_MS - 1,
        interval="15",
        open="100",
        close="101",
        confirm=closed,
    )


def candidates(*symbols):
    return [{"symbol": s} for s in symbols]


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        storage={"database_path": tmp_path / "journal.db"},
        llm_api_key="fixture",
        llm_provider="openai",
        llm_model_id="test",
        api_key="demo-secret",
        api_secret="demo-secret",
        execution={"demo_enabled": True},
    )


def test_watchlist_only_queues_closed_candles_and_drops_removed_symbols(settings):
    events = []
    book = watch.Watchlist(settings, True, events.append)
    book.select(candidates(BTC, ETH), CLIENT)
    btc, eth = book.topics
    book.update(btc, bar(), 10)
    book.update(eth, bar(True), PERIOD_MS - 20)
    assert [p["status"] for p in book.prices()] == ["LIVE", "PENDING"]
    assert not book.pending
    book.update(btc, bar(True), PERIOD_MS)
    book.update(btc, bar(True), PERIOD_MS + 1)
    book.update(btc, bar(), 20)
    book.update(eth, bar(True), PERIOD_MS + 2)
    assert set(book.pending) == {BTC, ETH}
    assert len([e for e in events if e["status"] == "CANDLE_CLOSED"]) == 2
    assert all(p["confirmed"] for p in book.prices())
    book.select(candidates(ETH, SOL), CLIENT)
    book.update(btc, bar(start=PERIOD_MS), PERIOD_MS + 5)
    assert list(book.pending) == [ETH] and BTC not in book.latest
    assert [p["symbol"] for p in book.prices()] == [ETH, SOL]


def test_single_socket_changes_subscriptions_and_ignores_bad_data(settings):
    book = watch.Watchlist(settings, False, lambda _: None)
    book.select(candidates(BTC, ETH), CLIENT)
    sent = []
    messages = [
        {"op": "subscribe", "req_id": "1", "success": True},
        {
            "topic": "kline.15.BTCUSDT",
            "data": [{"confirm": True}],
            "ts": 100,
            "type": "snapshot",
        },
        {
            "topic": "kline.15.ETHUSDT",
            "data": [bar(True).model_dump(mode="json")],
            "ts": PERIOD_MS,
            "type": "snapshot",
        },
    ]

    class Socket:
        async def send_json(self, body):
            sent.append(body)

        async def receive(self, timeout):
            if len(messages) == 1:
                book.select(candidates(ETH, SOL), CLIENT)
            if not messages:
                raise ConnectionError
            return SimpleNamespace(
                type=aiohttp.WSMsgType.TEXT, data=json.dumps(messages.pop(0))
            )

    with pytest.raises(ConnectionError):
        asyncio.run(consume(Socket(), book))
    assert [(m["op"], m["args"]) for m in sent] == [
        ("subscribe", ["kline.15.BTCUSDT", "kline.15.ETHUSDT"]),
        ("unsubscribe", ["kline.15.BTCUSDT"]),
        ("subscribe", ["kline.15.SOLUSDT"]),
    ]
    assert book.confirmed == {ETH: PERIOD_MS} and not book.pending


def test_stream_analysis_dedup_and_cancellation(settings, monkeypatch):
    events = []
    book = watch.Watchlist(settings, True, events.append)
    book.select(candidates(BTC, ETH), CLIENT)
    book.pending = {BTC: (PERIOD_MS, 0), ETH: (PERIOD_MS, 0)}
    calls = []

    async def run():
        entered = asyncio.Event()

        async def analyze(scoped, event, markets_from):
            assert markets_from is CLIENT
            calls.append(scoped.exchange.symbol)
            event["stage"] = "analysis"
            if scoped.exchange.symbol == BTC:
                raise AnalysisError(
                    "sensitive raw response", run_id="run", error_code="INVALID_OUTPUT"
                )
            entered.set()
            await asyncio.sleep(100)

        monkeypatch.setattr(watch, "analyze_candle", analyze)
        task = asyncio.create_task(watch.analyze_closes(book))
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    assert calls == [BTC, ETH]
    data = history(settings.storage.database_path)["events"]
    assert data[0]["error_code"] == "INVALID_OUTPUT"
    assert data[0]["stage"] == "analysis" and data[0]["run_id"] == "run"
    assert "sensitive" not in str(data)
    assert data[1]["status"] == "INTERRUPTED"
    assert scheduler.cycle(settings, PERIOD_MS)[0]["status"] == "DUPLICATE"


def test_watch_cli_streams_public_only_without_claims(settings, monkeypatch, capsys):
    def reader(scoped):
        assert scoped.api_key is None and scoped.api_secret is None
        assert scoped.schedule.candidates == 2
        return SimpleNamespace(client=CLIENT)

    async def feed(book, emit):
        while not book.topics:
            await asyncio.sleep(0)
        for topic in book.topics:
            book.update(topic, bar(True), PERIOD_MS)
        emit({"pairs": book.prices()})

    monkeypatch.setattr(watch, "BybitReader", reader)
    monkeypatch.setattr(watch, "scan", lambda *_: candidates(BTC, SOL))
    monkeypatch.setattr(watch, "stream", feed)
    monkeypatch.setattr(
        sys, "argv", ["bybit-agent", "watch", "--top", "2", "--seconds", "2"]
    )
    monkeypatch.setattr(cli, "load_settings", lambda *args, **kw: settings)
    cli.main()
    output = capsys.readouterr().out
    assert output.count('"LIVE"') == 2 and "demo-secret" not in output
    assert not settings.storage.database_path.exists()
    assert history(settings.storage.database_path) == {"events": []}
    assert not settings.storage.database_path.exists()


@pytest.mark.parametrize(
    "args", [["--top", "11"], ["--seconds", "0"], ["--confirm-demo"]]
)
def test_watch_rejects_invalid_options(monkeypatch, args):
    monkeypatch.setattr(sys, "argv", ["bybit-agent", "watch", *args])
    with pytest.raises(SystemExit, match="2"):
        cli.parse_args()


def test_untrusted_data_error_does_not_leak_to_history(settings, monkeypatch):
    def invalid_market():
        Kline.model_validate({"close": "sensitive-key"})

    monkeypatch.setattr(
        scheduler,
        "BybitReader",
        lambda *a, **kw: SimpleNamespace(market=invalid_market),
    )
    event = scheduler.cycle(settings, PERIOD_MS)[0]
    assert event["status"] == "FAILED" and event["stage"] == "market"
    assert "close" in event["fields"] and event["schema"] == "Kline"
    assert "sensitive-key" not in json.dumps(history(settings.storage.database_path))


def test_ctrl_c_in_watch_returns_cleanly(settings, monkeypatch, capsys):
    async def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(watch, "watch", interrupted)
    monkeypatch.setattr(cli, "load_settings", lambda *args, **kw: settings)
    monkeypatch.setattr(sys, "argv", ["bybit-agent", "watch"])
    cli.main()
    assert json.loads(capsys.readouterr().out) == {
        "status": "STOPPED",
        "reason": "CTRL_C",
        "command": "watch",
    }


def test_stream_reconnects_and_resubscribes(settings, monkeypatch):
    from bybit_agent.exchange import public_stream

    changes = []
    book = watch.Watchlist(settings, False, changes.append)
    book.select(candidates(BTC, ETH), CLIENT)
    subscriptions = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def ws_connect(self, url):
            assert url == "wss://stream.bybit.com/v5/public/linear"
            return self

        async def send_json(self, message):
            subscriptions.append(message["args"])

        async def receive(self, timeout):
            if len(subscriptions) == 1:
                raise ConnectionError("sensitive")
            raise asyncio.CancelledError

    monkeypatch.setattr(public_stream.aiohttp, "ClientSession", Session)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(public_stream.stream(book, changes.append))
    assert subscriptions == [sorted(book.topics)] * 2
    assert changes[-1]["status"] == "RECONNECTING"
    assert "sensitive" not in str(changes)
