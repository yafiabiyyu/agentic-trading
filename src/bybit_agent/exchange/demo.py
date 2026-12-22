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
                set(p)
                != (
                    {
                        "category",
                        "symbol",
                        "orderLinkId",
                        "orderType",
                        "positionIdx",
                        "side",
                        "qty",
                        "reduceOnly",
                    }
                    | (
                        set()
                        if close
                        else {
                            "stopLoss",
                            "takeProfit",
                            "tpslMode",
                            "slTriggerBy",
                            "tpTriggerBy",
                        }
                    )
                )
                or p.get("orderType") != "Market"
                or not number(p.get("qty")).is_finite()
                or p.get("positionIdx") != 0
                or p.get("side") not in ("Buy", "Sell")
                or number(p.get("qty")) <= 0
                or p.get("reduceOnly") is not close
                or (
                    not close
                    and (
                        p.get("tpslMode") != "Full"
                        or p.get("slTriggerBy") != "LastPrice"
                        or p.get("tpTriggerBy") != "LastPrice"
                        or not all(
                            number(p[k]).is_finite() for k in ("stopLoss", "takeProfit")
                        )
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


class WalletReader(BybitReader):
    def __init__(self, settings, *, markets_from=None):
        if not (settings.api_key and settings.api_secret):
            raise ValueError("Demo credentials required")
        super().__init__(settings, markets_from=markets_from)
        self.risk = settings.risk
        self.client.access_journal = settings.storage.database_path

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
        self.margin_breach = (
            Decimal(data["accountIMRate"]) >= self.risk.max_im_rate
            or Decimal(data["accountMMRate"]) >= self.risk.max_mm_rate
        )
        return equity, observed


class DemoReader(WalletReader):
    def __init__(self, settings, *, markets_from=None, recovery=None):
        super().__init__(settings, markets_from=markets_from)
        if recovery:
            from bybit_agent.domain.trading import Instrument

            self.rules = Instrument.model_validate(recovery["market"])
            if self.rules.symbol != self.symbol:
                raise ValueError("Recovery market mismatch")
            self.params = {
                "category": "linear",
                "symbol": self.symbol.split("/")[0] + "USDT",
            }
        else:
            market = self.market()
            self.rules = instrument(market, self.client)
            self.params = {"category": "linear", "symbol": market["id"]}

    def position(self):
        reply = self.client.private_get_v5_position_list(self.params)
        rows = reply["result"]["list"]
        if (
            len(rows) != 1
            or rows[0].get("symbol") != self.params["symbol"]
            or str(rows[0].get("positionIdx")) != "0"
        ):
            raise ValueError("ONE_WAY_UNVERIFIED")
        if not -1 <= (datetime.now(UTC) - stamp(reply["time"])).total_seconds() <= 5:
            raise ValueError("STALE_POSITION")
        return rows[0]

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
            im_rate=Decimal(wallet_data["accountIMRate"]),
            mm_rate=Decimal(wallet_data["accountMMRate"]),
            outstanding_margin=Decimal(wallet_data["totalInitialMargin"]),
            collateral_ok=(
                coin.get("collateralSwitch") is True
                and coin.get("marginCollateral") is True
                and number(coin.get("borrowAmount")) == 0
                and number(coin.get("spotBorrow")) == 0
                and number(coin.get("locked")) == 0
            ),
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
            if int(ticker.get("nextFundingTime") or 0) > 0
            else None,
        )

    def order(self, link):
        return self.lookup_order("orderLinkId", link)

    def lookup_order(self, field, value):
        if field not in {"orderId", "orderLinkId"} or not value:
            raise ValueError("Missing order identity")
        params = {**self.params, field: value}
        for method in (
            self.client.private_get_v5_order_realtime,
            self.client.private_get_v5_order_history,
        ):
            rows = method(params)["result"]["list"]
            if rows:
                if (
                    len(rows) != 1
                    or rows[0][field] != value
                    or rows[0]["symbol"] != self.params["symbol"]
                ):
                    raise ValueError("Ambiguous order lookup")
                return rows[0]
        return None

    def protection(self, entry_link, position):
        """Both attached market triggers must protect the entire one-way position."""
        found = set()
        for row in pages(
            self.client.private_get_v5_order_realtime, {**self.params, "limit": 50}
        ):
            kind = row.get("stopOrderType")
            if kind not in {"TakeProfit", "StopLoss"}:
                continue
            expected = position.get("stopLoss" if kind == "StopLoss" else "takeProfit")
            if (
                row.get("symbol") != self.params["symbol"]
                or row.get("parentOrderLinkId") != entry_link
                or row.get("tpslMode") != "Full"
                or row.get("triggerBy") != "LastPrice"
                or row.get("orderType") != "Market"
                or row.get("orderStatus") != "Untriggered"
                or row.get("side") != ("Sell" if position["side"] == "Buy" else "Buy")
                or str(row.get("positionIdx")) != "0"
                or row.get("reduceOnly") is not True
                or number(row.get("triggerPrice")) != number(expected)
                or number(row.get("qty")) < number(position["size"])
            ):
                return False
            found.add(kind)
        return len(found) == 2

    def transactions(self, start_ms, end_ms):
        for row in pages(
            self.client.private_get_v5_account_transaction_log,
            {
                "accountType": "UNIFIED",
                "category": "linear",
                "currency": "USDT",
                "startTime": start_ms,
                "endTime": end_ms,
                "limit": 50,
            },
        ):
            if row.get("symbol") == self.params["symbol"]:
                yield row

    def fills(self, start_ms):
        end_ms = int(datetime.now(UTC).timestamp() * 1000) + 1000
        if end_ms - start_ms > 7 * 86_400_000:
            raise ValueError("Execution retention window exceeded")
        rows = pages(
            self.client.private_get_v5_execution_list,
            {**self.params, "startTime": start_ms, "endTime": end_ms, "limit": 100},
        )
        return [
            {
                k: r.get(k)
                for k in (
                    "execId",
                    "symbol",
                    "seq",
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

    def __init__(self, settings, *, confirmed, markets_from=None, recovery=None):
        if not (settings.execution.demo_enabled and confirmed):
            raise ValueError(
                "Demo execution disabled. Requires demo_enabled and --confirm-demo"
            )
        super().__init__(settings, markets_from=markets_from, recovery=recovery)
        self.client.timeout = min(
            3000, settings.execution.protection_deadline_seconds * 300
        )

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
