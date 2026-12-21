import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from bybit_agent.config import Settings, load_settings
from bybit_agent.domain.models import Snapshot
from bybit_agent.exchange.bybit_ccxt import BybitReader
from bybit_agent.market.snapshots import closed_frame
from bybit_agent.storage.database import save_snapshot


def test_sources_and_secrets(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config.toml"
    config.write_text('[exchange]\nsymbol="TOML"\n[analysis]\ntimeout_seconds=75\n')
    (tmp_path / ".env").write_text(
        "TRADING_EXCHANGE__SYMBOL=DOTENV\nBYBIT_DEMO_API_KEY=private-value\n"
    )
    assert load_settings(config).exchange.symbol == "DOTENV"
    monkeypatch.setenv("TRADING_EXCHANGE__SYMBOL", "ENV")
    assert load_settings(config).exchange.symbol == "ENV"
    settings = load_settings(config, exchange={"symbol": "CLI"})
    assert settings.exchange.symbol == "CLI"
    assert settings.analysis.timeout_seconds == 75
    assert "private-value" not in settings.model_dump_json()
    monkeypatch.setenv("TRADING_EXCHANGE__ENVIRONMENT", "mainnet")
    with pytest.raises(ValidationError):
        load_settings(config)


def test_collection_waits_only_for_small_clock_skew(monkeypatch):
    from bybit_agent.market import snapshots

    cutoff = datetime.now(UTC)
    times = iter([cutoff - timedelta(seconds=1), cutoff, cutoff - timedelta(seconds=3)])
    sleeps = []

    class Clock:
        @staticmethod
        def now(tz):
            return next(times)

    monkeypatch.setattr(snapshots, "datetime", Clock)
    monkeypatch.setattr(snapshots.time, "sleep", sleeps.append)
    assert snapshots.collection_time(cutoff) == cutoff
    with pytest.raises(ValueError, match="local clock"):
        snapshots.collection_time(cutoff)
    assert sleeps == [1]


def test_transport_blocks_mutation_and_wrong_host():
    client = BybitReader(
        Settings(_env_file=None, api_key="demo", api_secret="secret")
    ).client
    for path, api, method in [
        ("v5/order/create", "private", "POST"),
        ("v5/position/set-leverage", "private", "POST"),
        ("v5/asset/transfer/inter-transfer", "private", "GET"),
    ]:
        with pytest.raises(ValueError):
            client.sign(path, api, method)
    assert client.sign("v5/market/time")["url"].startswith("https://api.bybit.com/")
    assert client.sign("v5/account/info", "private")["url"].startswith(
        "https://api-demo.bybit.com/"
    )
    client.urls["api"]["private"] = "https://api.bybit.com"
    with pytest.raises(ValueError):
        client.sign("v5/account/info", "private")


def rows():
    return [[i * 900000, 100 + i, 102 + i, 99 + i, 101 + i, 1000] for i in range(501)]


def test_closed_cutoff_indicators_and_persistence(tmp_path):
    cutoff = 500 * 900000
    frame = closed_frame(rows(), "15m", cutoff)
    assert len(frame.candles) == 500
    assert frame.candles[-1].close == Decimal(600)
    assert frame.indicators["ema_200"] == pytest.approx(500.5)
    assert frame.trend.price_vs_ema200 == "above"
    assert frame.trend.ema200_change_pct > 0
    assert frame.trend.price_ema_crosses == 0
    modified = rows()
    modified[-1][4] = 99999  # forming candle must have no effect
    assert closed_frame(modified, "15m", cutoff) == frame
    snapshot = Snapshot(
        symbol="BTC/USDT:USDT",
        cutoff=datetime.fromtimestamp(cutoff / 1000, UTC),
        collected_at=datetime.now(UTC),
        frames={"15m": frame},
    )
    digest = save_snapshot(tmp_path / "db.sqlite3", snapshot)
    assert save_snapshot(tmp_path / "db.sqlite3", snapshot) == digest
    assert json.loads(snapshot.model_dump_json())["frames"]["15m"]["indicators"]


@pytest.mark.parametrize(
    "bad",
    [
        rows()[:100],
        rows()[:-2],
        rows()[:150] + rows()[151:],
        rows()[:150] + rows()[149:],
    ],
)
def test_bad_candle_sequences(bad):
    with pytest.raises(ValueError):
        closed_frame(bad, "15m", 500 * 900000)
