"""Fail closed on unrelated, conflicting or unbalanced executions."""

from decimal import Decimal

from bybit_agent.storage.intents import merge_fills, stored_fills

TRIGGERS = {"TakeProfit", "StopLoss", "PartialTakeProfit", "PartialStopLoss"}


class Mismatch(ValueError):
    pass


def attempts(item):
    if "close_attempts" in item:
        return item["close_attempts"]
    if not item.get("close_requested"):
        return []
    return [
        {
            "link": "bac" + item["id"],
            "order_id": item.get("close_order_id"),
            "at": item["close_started_at"],
        }
    ]


def sum_qty(rows):
    return sum((Decimal(row["execQty"]) for row in rows), Decimal(0))


def collect(path, venue, item, order_id, start):
    known = stored_fills(path, item)
    current = venue.fills(start)
    entries, exits, funding = [], [], []
    entry_link = "bae" + item["id"]
    closers = {a["link"]: a for a in attempts(item)}
    close_ids = {}
    seen = {}
    children = {}
    for raw in known + current:
        f = dict(raw)
        key = f.get("execId")
        if not key or (f.get("symbol") and f["symbol"] != venue.params["symbol"]):
            raise Mismatch("EXECUTION_IDENTITY")
        if key in seen:
            prior = seen[key]
            if any(prior[k] != f[k] for k in prior.keys() & f.keys()):
                raise Mismatch("CONFLICTING_EXECUTION")
            continue
        seen[key] = f
        if f["execType"] == "Funding":
            funding.append(f)
            continue
        if (
            f["execType"] != "Trade"
            or not f.get("orderId")
            or Decimal(f["execQty"]) <= 0
            or Decimal(f["execPrice"]) <= 0
            or f.get("feeCurrency") not in ("", "USDT", None)
        ):
            raise Mismatch("UNEXPECTED_EXECUTION")
        link = f.get("orderLinkId")
        if link == entry_link or (order_id and f["orderId"] == order_id):
            if (
                (link and link != entry_link)
                or (order_id and f["orderId"] != order_id)
                or f["side"] != item["side"]
                or Decimal(f.get("closedSize") or 0) != 0
            ):
                raise Mismatch("ENTRY_FILL_MISMATCH")
            order_id = f["orderId"]
            entries.append(f)
            continue
        if f["side"] != ("Sell" if item["side"] == "Buy" else "Buy") or Decimal(
            f.get("closedSize") or 0
        ) != Decimal(f["execQty"]):
            raise Mismatch("UNATTRIBUTED_FILL")
        if link in closers:
            expected = closers[link].get("order_id")
            if (
                (expected and expected != f["orderId"])
                or close_ids.setdefault(link, f["orderId"]) != f["orderId"]
                or len(set(close_ids.values())) != len(close_ids)
            ):
                raise Mismatch("CLOSE_ORDER_MISMATCH")
        elif f.get("stopOrderType") in TRIGGERS:
            parent = f.get("parentOrderLinkId")
            if not parent:
                if f["orderId"] not in children:
                    children[f["orderId"]] = venue.lookup_order("orderId", f["orderId"])
                child = children[f["orderId"]] or {}
                if (
                    child.get("side") != f["side"]
                    or child.get("stopOrderType") != f["stopOrderType"]
                    or child.get("reduceOnly") is not True
                ):
                    raise Mismatch("UNVERIFIED_TRIGGER")
                parent = child.get("parentOrderLinkId")
            if parent != entry_link:
                raise Mismatch("UNATTRIBUTED_FILL")
            f["parentOrderLinkId"] = parent
        else:
            raise Mismatch("UNATTRIBUTED_FILL")
        exits.append(f)
    for batch in (entries, exits, funding):
        batch.sort(
            key=lambda f: (int(f["execTime"]), int(f.get("seq") or 0), f["execId"])
        )
    if exits and (
        not entries or int(exits[0]["execTime"]) < int(entries[0]["execTime"])
    ):
        raise Mismatch("EXIT_BEFORE_ENTRY")
    if entries:
        funding = [
            f for f in funding if int(f["execTime"]) >= int(entries[0]["execTime"])
        ]
    else:
        funding = []
    if sum_qty(entries) > Decimal(item["risk"]["quantity"]) or sum_qty(exits) > sum_qty(
        entries
    ):
        raise Mismatch("UNBALANCED_EXECUTIONS")
    merge_fills(path, item, entries + exits + funding)
    return entries, exits, funding
