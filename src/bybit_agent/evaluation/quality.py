"""Decision quality, execution evidence and measured Demo performance."""

import asyncio
import json
from collections import Counter
from datetime import datetime
from decimal import Decimal

from bybit_agent.storage.database import database
from bybit_agent.storage.operations import encode


def token_cost(records, pricing):
    """Never infer price for missing token counts or another route."""
    rates = (pricing.input_usd_per_million, pricing.output_usd_per_million)
    total = Decimal(0)
    covered = 0
    for record in records:
        tokens = record.get("usage") or {}
        if None in rates or not all(
            key in tokens for key in ("input_tokens", "output_tokens")
        ):
            continue
        total += (
            tokens["input_tokens"] * rates[0] + tokens["output_tokens"] * rates[1]
        ) / 1_000_000
        covered += 1
    return {
        "records": len(records),
        "reported_tokens": sum(
            r.get("usage", {}).get("total_tokens", 0) for r in records
        ),
        "priced_records": covered,
        "estimated_usd": total if covered else None,
        "complete": bool(records) and covered == len(records),
    }


def decision_quality(runs, actions, risk, pricing):
    durations = sorted(r["duration_seconds"] for r in runs if "duration_seconds" in r)
    return {
        "runs": dict(Counter(r["status"] for r in runs)),
        "errors": dict(Counter(r["error_code"] for r in runs if r.get("error_code"))),
        "provider_failures": dict(
            Counter(r["provider_failure"] for r in runs if r.get("provider_failure"))
        ),
        "actions": dict(Counter(actions)),
        "wait_fraction": actions.count("WAIT") / len(actions) if actions else None,
        "valid_fraction": sum(r["status"] == "SUCCEEDED" for r in runs) / len(runs)
        if runs
        else None,
        "p95_seconds": durations[(95 * len(durations) - 1) // 100]
        if durations
        else None,
        "risk_checks": len(risk),
        "rejection_reasons": dict(
            Counter(reason for r in risk for reason in r["reasons"])
        ),
        "analysis_cost": token_cost(runs, pricing),
    }


def trade_facts(con, item):
    ident = item["id"]
    states = [
        r[0]
        for r in con.execute(
            "SELECT state FROM execution_events WHERE intent_id=? ORDER BY id", (ident,)
        )
    ]
    reviews = [
        json.loads(r[0])
        for r in con.execute(
            "SELECT payload FROM position_reviews WHERE intent_id=? ORDER BY rowid",
            (ident,),
        )
    ]
    marks = [
        Decimal(r[0])
        for r in con.execute(
            "SELECT mark FROM position_samples WHERE intent_id=? AND mark IS NOT NULL",
            (ident,),
        )
    ]
    ledger = item["ledger"]
    if ledger.get("exit_at"):
        exit_time = datetime.fromisoformat(ledger["exit_at"])
        reviews = [
            r
            for r in reviews
            if r.get("created_at")
            and datetime.fromisoformat(r["created_at"]) <= exit_time
        ]
    price = Decimal(ledger["entry_vwap"])
    sign = 1 if item["side"] == "Buy" else -1
    moves = [sign * (mark / price - 1) * 100 for mark in marks]
    flags = []
    audit = con.execute(
        "SELECT payload FROM execution_events WHERE intent_id=? AND state='LEDGER_AUDIT' ORDER BY id DESC LIMIT 1",
        (ident,),
    ).fetchone()
    if not audit or json.loads(audit[0]).get("status") != "MATCHED":
        flags.append("LEDGER_UNVERIFIED")
    if "PROTECTED" not in states:
        flags.append("PROTECTION_UNVERIFIED")
    if "RECOVERY_REQUIRED" in states:
        flags.append("RECOVERY_OBSERVED")
    if item.get("close_reason") in {
        "MISSING_PROTECTION",
        "POST_FILL_RISK",
        "DAILY_LOSS_LIMIT",
        "CROSS_MARGIN_USAGE",
        "EMERGENCY",
    }:
        flags.append(item["close_reason"])
    if Decimal(ledger["net_r"]) < -1:
        flags.append("LOSS_OVER_INITIAL_RISK")
    if states.count("SUBMITTING") > 1 or len(
        {a["link"] for a in item.get("close_attempts", [])}
    ) != len(item.get("close_attempts", [])):
        flags.append("REPEATED_SUBMISSION_STATE")
    return {
        "intent_id": ident,
        "decision_id": item["decision_id"],
        "symbol": item["symbol"],
        "side": item["side"],
        "ledger": ledger,
        "flags": flags,
        "states": states,
        "reviews": [
            r.get("review", {}).get("action", r.get("status")) for r in reviews
        ],
        "sample_count": len(moves),
        "sampled_mae_pct": min(Decimal(0), min(moves)) if len(moves) >= 2 else None,
        "sampled_mfe_pct": max(Decimal(0), max(moves)) if len(moves) >= 2 else None,
    }


def post_trade(settings, ident, *, ask_agent=False):
    from bybit_agent.agent.reflection import reflect

    path = settings.storage.database_path
    with database(path) as con:
        row = con.execute(
            "SELECT payload FROM execution_intents WHERE id=? AND state='CLOSED'",
            (ident,),
        ).fetchone()
        if not row:
            raise ValueError("Reflection requires a closed Demo intent")
        stored = con.execute(
            "SELECT payload FROM reflections WHERE intent_id=?", (ident,)
        ).fetchone()
        if stored:
            return json.loads(stored[0])
        item = json.loads(row[0])
        facts = trade_facts(con, item)
    if not ask_agent:
        return {"facts": facts, "opinion": None}
    # Do not send account balances, quantities or monetary amounts to the model.
    evidence = {
        "symbol": item["symbol"],
        "side": item["side"],
        "flags": facts["flags"],
        "thesis": item["original"]["thesis_summary"],
        "invalidation": item["original"]["invalidation_description"],
        "reviews": facts["reviews"],
        "outcome": {
            k: item["ledger"].get(k)
            for k in ("net_r", "exit_reason", "entry_slippage_bps", "holding_seconds")
        },
    }
    result = {"facts": facts, **asyncio.run(reflect(settings, evidence))}
    with database(path) as con:
        con.execute(
            "INSERT OR IGNORE INTO reflections VALUES(?,?)", (ident, encode(result))
        )
        return json.loads(
            con.execute(
                "SELECT payload FROM reflections WHERE intent_id=?", (ident,)
            ).fetchone()[0]
        )


def demo_performance(con, items):
    """Keep actual fills distinct from simulated trades and account-level samples."""
    closed = [trade_facts(con, i) for i in items if i["state"] == "CLOSED"]
    closed.sort(key=lambda f: f["ledger"].get("exit_at", ""))
    ledgers = [f["ledger"] for f in closed]
    samples = []
    for item in items:
        samples.extend(
            (at, Decimal(value))
            for at, value in con.execute(
                "SELECT at,equity FROM position_samples WHERE intent_id=? AND equity IS NOT NULL",
                (item["id"],),
            )
        )
        samples.append((item["created"], Decimal(item["risk"]["equity"])))
        ledger = item.get("ledger")
        if ledger and ledger.get("exit_at"):
            samples.append(
                (
                    ledger["exit_at"],
                    Decimal(item["risk"]["equity"]) + Decimal(ledger["net"]),
                )
            )
    peak = worst = Decimal(0)
    for at, value in sorted(samples, key=lambda s: datetime.fromisoformat(s[0])):
        peak = max(peak, value)
        if peak:
            worst = max(worst, (peak - value) / peak)
    pnl = [Decimal(t["net"]) for t in ledgers]
    loss = -sum(x for x in pnl if x < 0)
    equity_curve = []
    if closed:
        opening = Decimal(
            next(
                i["risk"]["equity"] for i in items if i["id"] == closed[0]["intent_id"]
            )
        )
        for trade in ledgers:
            opening += Decimal(trade["net"])
            equity_curve.append({"at": trade.get("exit_at"), "equity": opening})
    return {
        "intent_states": dict(Counter(i["state"] for i in items)),
        "closed_trades": len(closed),
        **{
            k: sum(Decimal(t[k]) for t in ledgers)
            for k in ("gross", "net", "fees", "funding")
        },
        "turnover": sum(Decimal(t["turnover"]) for t in ledgers)
        if ledgers and all("turnover" in t for t in ledgers)
        else None,
        "exposure_seconds": sum(t["holding_seconds"] for t in ledgers)
        if ledgers and all("holding_seconds" in t for t in ledgers)
        else None,
        "win_rate": sum(x > 0 for x in pnl) / len(pnl) if pnl else None,
        "profit_factor": sum(x for x in pnl if x > 0) / loss if loss else None,
        "expectancy_r": sum(Decimal(t["net_r"]) for t in ledgers) / len(pnl)
        if pnl
        else None,
        "sampled_equity_points": len(samples),
        "sampled_drawdown_fraction": worst if len(samples) > 1 else None,
        "closed_equity_curve": equity_curve,
        "trades": closed,
    }


def quality_report(settings, symbol):
    with database(settings.storage.database_path) as con:
        runs = [
            json.loads(r[0])
            for r in con.execute(
                """SELECT a.payload FROM analysis_runs a JOIN market_snapshots s ON a.snapshot_id=s.id
            WHERE ? IS NULL OR json_extract(s.payload,'$.symbol')=?""",
                (symbol, symbol),
            )
        ]
        actions = [
            r[0]
            for r in con.execute(
                "SELECT json_extract(payload,'$.action') FROM decisions WHERE ? IS NULL OR symbol=?",
                (symbol, symbol),
            )
        ]
        checks = [
            json.loads(r[0])["verdict"]
            for r in con.execute(
                "SELECT payload FROM risk_checks WHERE ? IS NULL OR json_extract(payload,'$.market.symbol')=?",
                (symbol, symbol),
            )
        ]
        by_model = {}
        for model in {r.get("model_id") for r in runs}:
            subset = [r for r in runs if r.get("model_id") == model]
            if model == settings.llm_model_id:
                by_model[model] = token_cost(subset, settings.pricing)
            else:
                by_model[model or "unknown"] = {
                    "records": len(subset),
                    "estimated_usd": None,
                }
        quality = decision_quality(runs, actions, checks, settings.pricing)
        quality.pop("analysis_cost")
        quality["analysis_cost_by_model"] = by_model
        return quality
