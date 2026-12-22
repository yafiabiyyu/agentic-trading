import json

import ccxt
import pytest
from requests import Response

from bybit_agent.config import Settings
from bybit_agent.exchange import bybit_ccxt
from bybit_agent.exchange.bybit_ccxt import BybitReader, BybitReadLimit
from bybit_agent.exchange.demo import DemoTransport


def mock_http(monkeypatch, client, responses):
    calls = []
    delays = []

    def request(method, url, **kwargs):
        calls.append(method)
        response = Response()
        status, code, headers = responses[min(len(calls) - 1, len(responses) - 1)]
        response.status_code = status
        response.headers.update(headers)
        response._content = json.dumps(
            {"time": 10000, "retCode": code, "retMsg": "raw-secret"}
        ).encode()
        return response

    client.enableRateLimit = False
    monkeypatch.setattr(client.session, "request", request)
    monkeypatch.setattr(bybit_ccxt.time, "sleep", delays.append)
    return calls, delays


def test_retries_only_failed_get_with_server_delay(monkeypatch):
    reader = BybitReader(Settings(_env_file=None))
    calls, delays = mock_http(
        monkeypatch,
        reader.client,
        [
            (200, 10006, {"X-Bapi-Limit-Reset-Timestamp": "11500"}),
            (429, 429, {}),
            (200, 0, {}),
        ],
    )
    assert reader.client.public_get_v5_market_time()["retCode"] == 0
    assert calls == ["GET"] * 3 and delays == [1.5, 2]
    assert reader.client.read_retries == 2


@pytest.mark.parametrize(
    "status,code,headers,retries",
    [
        (429, 429, {}, 2),
        (403, 0, {}, 0),
        (200, 10006, {"Retry-After": "60"}, 0),
        (200, 10006, {"Retry-After": "not numeric"}, 0),
    ],
)
def test_limits_are_bounded_and_redacted(monkeypatch, status, code, headers, retries):
    reader = BybitReader(Settings(_env_file=None))
    calls, delays = mock_http(monkeypatch, reader.client, [(status, code, headers)])
    with pytest.raises(BybitReadLimit) as error:
        reader.client.public_get_v5_market_kline({"symbol": "XYZUSDT"})
    details = error.value.details()
    assert len(calls) == retries + 1 and len(delays) == retries
    assert details["endpoint"] == "v5/market/kline"
    assert details["read_retries"] == retries and details["http_status"] == status
    assert "raw-secret" not in str(details) and "XYZUSDT" not in str(details)


def test_no_retry_on_leverage_change_or_active_monitor(monkeypatch):
    client = DemoTransport({"apiKey": "test", "secret": "test"})
    client.urls["api"]["private"] = "https://api-demo.bybit.com"
    calls, delays = mock_http(monkeypatch, client, [(200, 10006, {})])
    with pytest.raises(ccxt.RateLimitExceeded):
        client.private_post_v5_position_set_leverage(
            {
                "category": "linear",
                "symbol": "BTCUSDT",
                "buyLeverage": "3",
                "sellLeverage": "3",
            }
        )
    with pytest.raises(BybitReadLimit):
        client.private_get_v5_position_list({"category": "linear", "symbol": "BTCUSDT"})
    assert calls == ["POST", "GET"] and not delays


@pytest.mark.parametrize("final_code", [0, 10002])
def test_private_read_recalibrates_clock_only_once(monkeypatch, final_code):
    settings = Settings(_env_file=None, api_key="test", api_secret="test")
    client = BybitReader(settings).client
    calls, delays = mock_http(
        monkeypatch, client, [(200, 10002, {}), (200, final_code, {})]
    )
    monkeypatch.setattr(
        client, "fetch_time", lambda params: client.milliseconds() - 2300
    )
    if final_code:
        with pytest.raises(ccxt.InvalidNonce):
            client.private_get_v5_account_info()
    else:
        assert client.private_get_v5_account_info()["retCode"] == 0
    assert calls == ["GET", "GET"] and not delays
    assert client.options["timeDifference"] >= 2300
    assert client.read_retries == client.clock_resyncs == 1


def test_private_403_stops_other_clients_until_cooldown_expires(monkeypatch, tmp_path):
    from datetime import UTC, datetime, timedelta

    from bybit_agent.exchange.demo import WalletReader
    from bybit_agent.storage.control import beat, health, private_pause

    settings = Settings(
        _env_file=None,
        storage={"database_path": tmp_path / "demo.db"},
        api_key="test",
        api_secret="test",
    )
    first = WalletReader(settings).client
    calls, _ = mock_http(monkeypatch, first, [(403, 0, {})])
    with pytest.raises(BybitReadLimit):
        first.private_get_v5_account_info()
    assert len(calls) == 1 and private_pause(settings.storage.database_path) >= 600
    assert "BYBIT_PRIVATE_COOLDOWN" in health(settings)["reasons"]
    new = WalletReader(settings).client
    second, _ = mock_http(monkeypatch, new, [(200, 0, {})])
    with pytest.raises(BybitReadLimit) as err:
        new.private_get_v5_account_info()
    assert err.value.blocked and not second
    beat_time = datetime.now(UTC) - timedelta(seconds=2)
    from bybit_agent.storage.control import put
    from bybit_agent.storage.database import database

    with database(settings.storage.database_path) as con:
        put(con, "private_resume_at", beat_time.isoformat())
    beat(settings.storage.database_path, "controller")
    assert health(settings)["status"] == "HEALTHY"
    assert new.private_get_v5_account_info()["retCode"] == 0
    assert second == ["GET"]


def test_nonce_never_replays_a_write(monkeypatch):
    client = DemoTransport({"apiKey": "test", "secret": "test"})
    client.urls["api"]["private"] = "https://api-demo.bybit.com"
    calls, _ = mock_http(monkeypatch, client, [(200, 10002, {})])
    with pytest.raises(ccxt.InvalidNonce):
        client.private_post_v5_position_set_leverage(
            {
                "category": "linear",
                "symbol": "ZECUSDT",
                "buyLeverage": "3",
                "sellLeverage": "3",
            }
        )
    assert calls == ["POST"]
    assert client.clock_resyncs == 0
