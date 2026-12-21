"""Read-only CCXT transport with a request-level allowlist."""

from urllib.parse import urlsplit

import ccxt

from bybit_agent.config import Settings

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
    "v5/position/list",
    "v5/order/realtime",
    "v5/order/history",
    "v5/execution/list",
}


class ReadOnlyBybit(ccxt.bybit):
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

    def __init__(self, settings: Settings):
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
