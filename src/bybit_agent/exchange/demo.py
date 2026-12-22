"""Bybit V5 native methods via CCXT. Only the dedicated Demo broker permits writes."""

import re
from datetime import UTC, datetime
from decimal import Decimal
from urllib.parse import urlsplit

import ccxt

from bybit_agent.domain.trading import Account, Quote
from bybit_agent.exchange.bybit_ccxt import BybitReader, ReadOnlyBybit
from bybit_agent.market.universe import instrument


def stamp(ms):
    return datetime.fromtimestamp(int(ms) / 1000, UTC)


def number(value):
    return Decimal(str(value or 0))


def pages(method, params):
    cursor = None
    for _ in range(50):
        page = method({**params, **({"cursor": cursor} if cursor else {})})["result"]
        yield from page["list"]
        cursor = page.get("nextPageCursor")
        if not cursor:
            return
    raise ValueError("Incomplete exchange pagination")


class DemoTransport(ReadOnlyBybit):
    # Active orders use the monitor's own polling and recovery deadlines.
    max_read_retries = 0

    def sign(self, path, api=None, method="GET", params=None):
        if method == "GET":
            return super().sign(path, api, method, params)
        p = params or {}
        if (
            api not in (["private"], "private")
            or method != "POST"
            or path
            not in ("v5/order/create", "v5/order/cancel", "v5/position/set-leverage")
            or p.get("category") != "linear"
            or not re.fullmatch(r"[A-Z0-9]+USDT", p.get("symbol", ""))
        ):
            raise ValueError("Blocked unsupported Demo request")
        close = p.get("orderLinkId", "").startswith("bac")
        if path == "v5/position/set-leverage":
            if (
                set(p) != {"category", "symbol", "buyLeverage", "sellLeverage"}
                or p["buyLeverage"] != p["sellLeverage"]
                or not number(p["buyLeverage"]).is_finite()
                or number(p["buyLeverage"]) < 1
            ):
                raise ValueError("Invalid one-way Demo leverage")
        elif not re.fullmatch(r"ba[ec][0-9a-f]{32}", p.get("orderLinkId", "")):
            raise ValueError("Invalid bot order ID")
        elif path == "v5/order/create":
            if (
                p.get("orderType") != "Market"
                or p.get("positionIdx") != 0
                or p.get("side") not in ("Buy", "Sell")
                or number(p.get("qty")) <= 0
                or p.get("reduceOnly") is not close
                or (
                    not close
                    and (
                        p.get("tpslMode") != "Full"
                        or number(p.get("stopLoss")) <= 0
                        or number(p.get("takeProfit")) <= 0
                    )
                )
            ):
                raise ValueError("Blocked unprotected or invalid Demo order")
        elif close or set(p) != {"orderLinkId", "category", "symbol"}:
            raise ValueError("Blocked non-entry cancellation")
        request = ccxt.bybit.sign(self, path, ["private"], method, p)
        url = urlsplit(request["url"])
        if (url.scheme, url.netloc, url.path) != (
            "https",
            "api-demo.bybit.com",
            "/" + path,
        ):
            raise ValueError("Blocked non-Demo order routing")
        return request


class DemoReader(BybitReader):
    def __init__(self, settings, *, markets_from=None):
        if not (settings.api_key and settings.api_secret):
            raise ValueError("Demo credentials required")
        super().__init__(settings, markets_from=markets_from)
        market = self.market()
        self.rules = instrument(market, self.client)
        self.params = {"category": "linear", "symbol": market["id"]}

    def position(self):
        rows = self.client.private_get_v5_position_list(self.params)["result"]["list"]
        if (
            len(rows) != 1
            or rows[0].get("symbol") != self.params["symbol"]
            or str(rows[0].get("positionIdx")) != "0"
        ):
            raise ValueError("ONE_WAY_UNVERIFIED")
        return rows[0]

    def wallet(self):
        wallet = self.client.private_get_v5_account_wallet_balance(
            {"accountType": "UNIFIED", "coin": "USDT"}
        )
        wallet_data = wallet["result"]["list"][0]
        coins = wallet_data["coin"]
        coin = next((c for c in coins if c["coin"] == "USDT"), None)
        if coin is None:
            raise ValueError("USDT balance unavailable")
        return wallet_data, coin, stamp(wallet["time"])

    def equity_sample(self):
        data, coin, observed = self.wallet()
        equity, usd = number(coin["equity"]), number(coin["usdValue"])
        if equity > 0 and usd > 0:
            equity = min(equity, number(data["totalEquity"]) * equity / usd)
        return equity, observed

    def account_quote(self):
        client = self.client
        mode = client.private_get_v5_account_info()["result"]["marginMode"]
        pos = self.position()
        all_usdt = {"category": "linear", "settleCoin": "USDT", "limit": 50}
        positions = sum(
            number(p["size"]) > 0
            for p in pages(client.private_get_v5_position_list, all_usdt)
        )
        orders = sum(1 for _ in pages(client.private_get_v5_order_realtime, all_usdt))
        wallet_data, coin, observed = self.wallet()
        available = number(coin["walletBalance"]) - sum(
            number(coin.get(k))
            for k in (
                "totalPositionIM",
                "totalOrderIM",
                "locked",
                "bonus",
                "borrowAmount",
            )
        )
        # Bybit account-wide balances are USD. Limit the budget to the USDT collateral.
        equity = number(coin["equity"])
        usd_value = number(coin["usdValue"])
        if mode == "REGULAR_MARGIN":
            rate = equity / usd_value if equity > 0 and usd_value > 0 else Decimal(0)
            available = min(
                available, number(wallet_data["totalAvailableBalance"]) * rate
            )
            equity = min(equity, number(wallet_data["totalEquity"]) * rate)
        account = Account(
            equity=equity,
            available=available,
            observed_at=observed,
            cross=mode == "REGULAR_MARGIN",
            one_way=True,
            leverage=number(pos["leverage"]),
            positions=max(positions, int(number(pos["size"]) > 0)),
            orders=orders,
            daily_blocked=False,
        )
        self.last_quote = self.market_quote()
        return account, self.last_quote

    def market_quote(self):
        response = self.client.public_get_v5_market_tickers(self.params)
        ticker = response["result"]["list"][0]
        if ticker["symbol"] != self.params["symbol"]:
            raise ValueError("Ticker mismatch")
        return Quote(
            bid=ticker["bid1Price"],
            ask=ticker["ask1Price"],
            mark=ticker["markPrice"],
            observed_at=stamp(response["time"]),
            funding_rate=ticker.get("fundingRate") or None,
            next_funding_at=stamp(ticker["nextFundingTime"])
            if ticker.get("nextFundingTime")
            else None,
        )

    def order(self, link):
        params = {**self.params, "orderLinkId": link}
        for method in (
            self.client.private_get_v5_order_realtime,
            self.client.private_get_v5_order_history,
        ):
            rows = method(params)["result"]["list"]
            if rows:
                if (
                    len(rows) != 1
                    or rows[0]["orderLinkId"] != link
                    or rows[0]["symbol"] != self.params["symbol"]
                ):
                    raise ValueError("Ambiguous order lookup")
                return rows[0]
        return None

    def fills(self, start_ms):
        rows = pages(
            self.client.private_get_v5_execution_list,
            {**self.params, "startTime": start_ms, "limit": 100},
        )
        return [
            {
                k: r.get(k)
                for k in (
                    "execId",
                    "orderId",
                    "orderLinkId",
                    "side",
                    "execQty",
                    "execPrice",
                    "execFee",
                    "execTime",
                    "execType",
                    "closedSize",
                    "stopOrderType",
                    "feeCurrency",
                )
            }
            for r in rows
            if r["symbol"] == self.params["symbol"] and int(r["execTime"]) >= start_ms
        ]


class DemoBroker(DemoReader):
    transport = DemoTransport

    def __init__(self, settings, *, confirmed, markets_from=None):
        if not (settings.execution.demo_enabled and confirmed):
            raise ValueError(
                "Demo execution disabled. Requires demo_enabled and --confirm-demo"
            )
        super().__init__(settings, markets_from=markets_from)

    def set_leverage(self, leverage):
        if (
            not self.rules.min_leverage <= leverage <= self.rules.max_leverage
            or leverage % self.rules.leverage_step
        ):
            raise ValueError("Invalid instrument leverage")
        value = format(leverage.normalize(), "f")
        self.client.private_post_v5_position_set_leverage(
            {**self.params, "buyLeverage": value, "sellLeverage": value}
        )

    def submit(self, link, side, qty, *, stop=None, target=None, close=False):
        params = {
            **self.params,
            "side": side,
            "orderType": "Market",
            "qty": format(qty, "f"),
            "positionIdx": 0,
            "orderLinkId": link,
            "reduceOnly": close,
        }
        if not close:
            params.update(
                stopLoss=format(stop, "f"),
                takeProfit=format(target, "f"),
                tpslMode="Full",
                slTriggerBy="LastPrice",
                tpTriggerBy="LastPrice",
            )
        result = self.client.private_post_v5_order_create(params)["result"]
        if result["orderLinkId"] != link or not result["orderId"]:
            raise ValueError("Unverified acknowledgement")
        return result["orderId"]

    def cancel(self, link):
        self.client.private_post_v5_order_cancel({**self.params, "orderLinkId": link})
