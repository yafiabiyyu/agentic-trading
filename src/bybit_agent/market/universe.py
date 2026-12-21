"""Public market metadata and bounded candidate selection."""

from decimal import Decimal, InvalidOperation

from bybit_agent.domain.trading import Instrument


def instrument(market, client):
    info = market["info"]
    lot = info["lotSizeFilter"]
    params = {"category": "linear", "symbol": market["id"]}
    tiers = []
    for _ in range(20):
        page = client.public_get_v5_market_risk_limit(params)["result"]
        tiers.extend(
            (Decimal(r["riskLimitValue"]), Decimal(r["maxLeverage"]))
            for r in page["list"]
            if r["symbol"] == market["id"]
        )
        if not page.get("nextPageCursor"):
            break
        params["cursor"] = page["nextPageCursor"]
    else:
        raise ValueError("Incomplete risk tier list")
    return Instrument(
        symbol=market["symbol"],
        contract_size=market["contractSize"],
        tick=info["priceFilter"]["tickSize"],
        step=lot["qtyStep"],
        minimum=lot["minOrderQty"],
        maximum=lot["maxMktOrderQty"],
        min_notional=lot["minNotionalValue"],
        max_leverage=info["leverageFilter"]["maxLeverage"],
        min_leverage=info["leverageFilter"]["minLeverage"],
        leverage_step=info["leverageFilter"]["leverageStep"],
        tiers=sorted(tiers),
    )


def rank(settings, markets, tickers):
    symbols = {
        m["id"]: m["symbol"]
        for m in markets.values()
        if m["active"]
        and m["swap"]
        and m["linear"]
        and m["settle"] == "USDT"
        and m["quote"] == "USDT"
    }
    results = {}
    for row in tickers:
        symbol = symbols.get(row.get("symbol"))
        if not symbol:
            continue
        try:
            bid, ask, high, low, turnover = (
                Decimal(str(row[k]))
                for k in (
                    "bid1Price",
                    "ask1Price",
                    "highPrice24h",
                    "lowPrice24h",
                    "turnover24h",
                )
            )
            if (
                not all(
                    v.is_finite() and v > 0 for v in (bid, ask, high, low, turnover)
                )
                or ask < bid
            ):
                continue
            spread = 10000 * (ask / bid - 1)
            amplitude = 100 * (high / low - 1)
            if (
                spread > settings.risk.max_spread_bps
                or turnover < settings.schedule.min_turnover_usdt
                or amplitude < settings.schedule.min_range_pct
            ):
                continue
        except (KeyError, InvalidOperation):
            continue
        results[symbol] = {
            "symbol": symbol,
            "range_pct": amplitude,
            "turnover_usdt": turnover,
            "spread_bps": spread,
        }
    return sorted(
        results.values(),
        key=lambda r: (-r["turnover_usdt"], -r["range_pct"], r["symbol"]),
    )[: settings.schedule.candidates]


def scan(settings, client):
    markets = client.load_markets()
    rows = client.public_get_v5_market_tickers({"category": "linear"})["result"]["list"]
    return rank(settings, markets, rows)
