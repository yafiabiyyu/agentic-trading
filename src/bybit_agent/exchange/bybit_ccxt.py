"""Read-only CCXT transport with a request-level allowlist."""

import time
from threading import Lock
from time import sleep as pace_delay
from urllib.parse import urlsplit

import ccxt

from bybit_agent.config import Settings
from bybit_agent.storage.control import pause_private, private_pause

PUBLIC_PATHS = {
    "v5/market/time",
    "v5/market/instruments-info",
    "v5/market/kline",
    "v5/market/tickers",
    "v5/market/risk-limit",
}
PRIVATE_PATHS = {
    "v5/account/wallet-balance",
    "v5/account/info",
    "v5/account/transaction-log",
    "v5/position/list",
    "v5/order/realtime",
    "v5/order/history",
    "v5/execution/list",
}


class BybitReadLimit(ccxt.RateLimitExceeded):
    """Only expose allowlisted endpoint names and numeric response metadata."""

    def __init__(self, endpoint, status, response, headers):
        super().__init__("Bybit read rate limit or access restriction")
        self.endpoint = endpoint
        self.http_status = status
        self.ret_code = str(response.get("retCode", ""))
        self.retries = 0
        self.retry_after = 0.0
        self.blocked = status == 403 or self.ret_code == "10018"
        try:
            reset = int(headers.get("X-Bapi-Limit-Reset-Timestamp", 0))
            now = int(response.get("time") or time.time() * 1000)
            self.retry_after = max(
                0, (reset - now) / 1000, int(headers.get("Retry-After", 0))
            )
        except (TypeError, ValueError, OverflowError):
            # A malformed or non-numeric server delay must not trigger a fast retry.
            self.blocked = True

    def details(self):
        data = {
            "error_type": "RateLimitExceeded",
            "endpoint": self.endpoint,
            "http_status": self.http_status,
            "read_retries": self.retries,
        }
        if self.ret_code in {"429", "10006", "10018"}:
            data["ret_code"] = int(self.ret_code)
        if self.blocked:
            data["retry_blocked"] = True
        if self.retry_after:
            data["retry_after"] = self.retry_after
        return data


_gate = Lock()
_next_request = {"private": 0.0, "public": 0.0}


def pace(private):
    # Shared across CCXT clients. Keep private calls independent of public refreshes.
    group = "private" if private else "public"
    with _gate:
        now = time.monotonic()
        start = max(now, _next_request[group])
        _next_request[group] = start + (0.1 if private else 0.05)
    if start > now:
        pace_delay(start - now)


class ReadOnlyBybit(ccxt.bybit):
    max_read_retries = 2
    access_journal = None
    read_retries = 0
    clock_resyncs = 0

    def handle_errors(
        self,
        code,
        reason,
        url,
        method,
        headers,
        body,
        response,
        requestHeaders,
        requestBody,
    ):
        data = response if isinstance(response, dict) else {}
        if method == "GET" and (
            code in (403, 429) or str(data.get("retCode")) in {"429", "10006", "10018"}
        ):
            path = urlsplit(url).path.lstrip("/")
            if path in PUBLIC_PATHS or path in PRIVATE_PATHS:
                raise BybitReadLimit(path, code, data, headers or {})
        return super().handle_errors(
            code,
            reason,
            url,
            method,
            headers,
            body,
            response,
            requestHeaders,
            requestBody,
        )

    def request(self, path, api=None, method="GET", params=None, config=None):
        # Retry just the failed GET and let CCXT sign it again. Never replay a POST.
        retries = 0
        resynced = False
        private = api in ("private", ["private"])
        while True:
            pace(private)
            if private and (delay := private_pause(self.access_journal)):
                blocked = BybitReadLimit(path, 403, {}, {})
                blocked.retry_after = delay
                raise blocked
            try:
                return super().request(
                    path, api or ["public"], method, params or {}, config or {}
                )
            except ccxt.InvalidNonce:
                if (
                    method != "GET"
                    or path not in PRIVATE_PATHS
                    or api not in ("private", ["private"])
                    or resynced
                    or retries >= self.max_read_retries
                ):
                    raise
                # Bybit 10002. Recalibrate only this CCXT client using public server time.
                self.load_time_difference()
                resynced = True
                self.clock_resyncs += 1
                self.read_retries += 1
                retries += 1
            except BybitReadLimit as exc:
                exc.retries = retries
                if private and self.access_journal and exc.http_status == 403:
                    self.session.close()
                    pause_private(self.access_journal, exc.retry_after)
                delay = max(2**retries, exc.retry_after)
                if (
                    method != "GET"
                    or exc.blocked
                    or retries >= self.max_read_retries
                    or delay > 5
                ):
                    raise
                time.sleep(delay)
                retries += 1
                self.read_retries += 1

    def sign(self, path, api=None, method="GET", params=None):
        api = ["public"] if api is None else [api] if isinstance(api, str) else api
        api_name = api[0] if len(api) == 1 else None
        allowed = (
            PUBLIC_PATHS
            if api_name == "public"
            else PRIVATE_PATHS
            if api_name == "private"
            else set()
        )
        if method != "GET" or path not in allowed:
            raise ValueError("Read-only transport blocked an unsupported request")
        request = super().sign(path, api, method, params or {})
        url = urlsplit(request["url"])
        host = "api-demo.bybit.com" if api_name == "private" else "api.bybit.com"
        if url.scheme != "https" or url.hostname != host or url.port not in (None, 443):
            raise ValueError("Read-only transport blocked unexpected routing")
        return request


class BybitReader:
    transport = ReadOnlyBybit

    def __init__(self, settings: Settings, *, markets_from=None):
        self.symbol = settings.exchange.symbol
        self.client = self.transport(
            {
                "apiKey": settings.api_key.get_secret_value()
                if settings.api_key
                else None,
                "secret": settings.api_secret.get_secret_value()
                if settings.api_secret
                else None,
                "enableRateLimit": True,
                "timeout": 15000,
                "options": {
                    "defaultType": "swap",
                    "fetchMarkets": {"types": ["linear"]},
                    "fetchCurrencies": False,
                },
            }
        )
        self.client.enable_demo_trading(True)
        self.client.session.max_redirects = 0
        # Public data is mainnet, private data is demo. Never use sandbox mode.
        for key in self.client.urls["api"]:
            self.client.urls["api"][key] = (
                "https://api-demo.bybit.com"
                if key.startswith("private")
                else "https://api.bybit.com"
            )
        if markets_from is not None:
            self.client.set_markets_from_exchange(markets_from)
            self.client.options["timeDifference"] = markets_from.options.get(
                "timeDifference", 0
            )

    def market(self):
        self.client.load_markets()
        market = self.client.market(self.symbol)
        if not (
            market["swap"]
            and market["linear"]
            and market["settle"] == "USDT"
            and market["active"]
        ):
            raise ValueError("Expected an active USDT linear perpetual")
        return market

    def account(self):
        balance = self.client.fetch_balance({"type": "swap"})
        positions = self.client.fetch_positions([self.symbol])
        orders = self.client.fetch_open_orders(self.symbol)
        info = self.client.private_get_v5_account_info()["result"]
        active = [p for p in positions if float(p.get("contracts") or 0) != 0]
        mode = info.get("marginMode")
        indices = [p.get("info", {}).get("positionIdx") for p in positions]
        position_mode = "unverified"
        if indices and all(index is not None for index in indices):
            position_mode = (
                "hedge" if any(int(index) != 0 for index in indices) else "one_way"
            )
        return {
            "usdt": balance.get("USDT"),
            "margin_mode": mode,
            "active_positions": len(active),
            "open_orders": len(orders),
            "position_mode": position_mode,
            "configured_margin_matches": mode == "REGULAR_MARGIN",
            "leverage": [p.get("leverage") for p in positions],
            "read_only": True,
        }
