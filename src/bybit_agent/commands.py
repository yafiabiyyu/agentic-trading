"""Non-entry CLI operations. Order submission is only available in explicit Demo commands."""

import argparse
import json
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from bybit_agent.exchange.bybit_ccxt import BybitReader


def positive(value):
    try:
        amount = Decimal(value)
        if amount.is_finite() and amount > 0:
            return amount
    except InvalidOperation:
        pass
    raise argparse.ArgumentTypeError("Expected a positive finite number")


def parse_args():
    root = argparse.ArgumentParser(
        description="Bybit USDT perpetual analysis, simulation and Demo"
    )
    actions = root.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("diagnose", "Inspect Bybit market or Demo account"),
        ("snapshot", "Collect closed candles without LLM"),
        ("analyze-once", "Analyze a symbol or saved snapshot without orders"),
        ("size", "Preview linear USDT sizing using public instrument metadata"),
        ("evaluate", "Replay stored decisions with closed 1m candles"),
        ("report", "Show portfolio, signal and version metrics"),
        ("recover", "Mark interrupted analysis runs"),
        ("scan", "Rank liquid USDT perpetual candidates without LLM"),
        ("schedule", "Analyze the last closed 15m bar per symbol"),
        ("preflight", "Check Demo account and trading limits without submitting"),
        ("run-demo", "Analyze and manage a Demo position until flat"),
        ("reconcile", "Inspect or resume an active Demo intent"),
    ):
        parser = actions.add_parser(name, help=help_text)
        parser.add_argument("--config", type=Path)
        if name not in ("recover", "scan", "reconcile"):
            parser.add_argument("--symbol")
        if name in ("diagnose", "snapshot", "analyze-once"):
            parser.add_argument(
                "--account", action="store_true", help="Read private Demo account"
            )
        if name == "analyze-once":
            parser.add_argument(
                "--snapshot-id", help="Use a fresh snapshot without Bybit requests"
            )
        if name == "evaluate":
            parser.add_argument(
                "--offline", action="store_true", help="Only replay cached minutes"
            )
        if name in ("schedule", "run-demo"):
            parser.add_argument(
                "--continuous",
                action="store_true",
                help="Repeat after each new 15m close",
            )
            parser.add_argument(
                "--scan",
                action="store_true",
                help="Use the configured bounded shortlist",
            )
        if name == "schedule":
            parser.add_argument(
                "--paper",
                action="store_true",
                help="Refresh the paper portfolio each cycle",
            )
        if name in ("run-demo", "reconcile"):
            parser.add_argument(
                "--confirm-demo",
                action="store_true",
                help="Enable Demo writes if configured",
            )
        if name == "size":
            for field in ("capital", "entry", "stop", "target"):
                parser.add_argument("--" + field, required=True, type=positive)
            parser.add_argument(
                "--risk-pct", type=positive, help="Risk as percentage points, e.g. 0.25"
            )
    args = root.parse_args()
    if getattr(args, "snapshot_id", None) is not None and (
        args.account or args.symbol or not args.snapshot_id
    ):
        root.error("--snapshot-id cannot be combined with --account or --symbol")
    if getattr(args, "scan", False) and args.symbol:
        root.error("Choose --scan or --symbol")
    return args


def emit(result):
    print(json.dumps(result, indent=2, default=str, allow_nan=False), flush=True)


def preview(settings, args):
    from bybit_agent.domain.trading import Account, Quote
    from bybit_agent.market.universe import instrument
    from bybit_agent.risk.engine import size

    if args.risk_pct is not None:
        settings.risk = type(settings.risk).model_validate(
            {
                **settings.risk.model_dump(),
                "per_trade_equity_fraction": args.risk_pct / 100,
            }
        )
    reader = BybitReader(settings)
    market = instrument(reader.market(), reader.client)
    now = datetime.now(UTC)
    account = Account(
        equity=args.capital,
        available=args.capital,
        observed_at=now,
        cross=True,
        one_way=True,
        positions=0,
        orders=0,
        daily_blocked=False,
    )
    quote = Quote(bid=args.entry, ask=args.entry, mark=args.entry, observed_at=now)
    verdict = size(
        settings,
        market,
        account,
        quote,
        now,
        args.stop < args.entry,
        args.entry,
        args.stop,
        args.target,
    )
    return {
        "preview_only": True,
        "symbol": market.symbol,
        "margin_mode": "cross",
        "instrument": market.model_dump(mode="json", exclude={"tiers"}),
        "risk": verdict.model_dump(mode="json"),
    }


def dispatch(settings, args):
    path = settings.storage.database_path
    cmd = args.command
    if cmd == "size":
        return preview(settings, args)
    if cmd == "scan":
        from bybit_agent.market.universe import scan

        return {"candidates": scan(settings, BybitReader(settings).client)}
    if cmd in ("evaluate", "report"):
        from bybit_agent.evaluation.replay import replay, report

        if cmd == "report":
            return report(settings, args.symbol)
        return replay(settings, args.symbol, args.offline)
    if cmd == "recover":
        from bybit_agent.storage.operations import recover

        return recover(path)
    if cmd == "preflight":
        from bybit_agent.exchange.demo import DemoReader
        from bybit_agent.execution.engine import preflight

        return preflight(settings, DemoReader(settings))
    if cmd == "reconcile":
        from bybit_agent.exchange.demo import DemoBroker, DemoReader
        from bybit_agent.execution.monitor import resume, summary
        from bybit_agent.scheduler import for_symbol
        from bybit_agent.storage.intents import active

        item = active(path)
        if not item:
            return {"state": "IDLE"}
        scoped = for_symbol(settings, item["symbol"])
        if args.confirm_demo:
            result = resume(scoped, DemoBroker(scoped, confirmed=True), emit)
            if result["state"] == "RECOVERY_REQUIRED":
                emit(result)
                raise SystemExit(1)
            return result
        reader = DemoReader(scoped)
        order = reader.order("bae" + item["id"])
        position = reader.position()
        return {
            **summary(item),
            "exchange_status": order["orderStatus"] if order else "UNKNOWN",
            "position_size": position["size"],
            "stop": position["stopLoss"],
            "target": position["takeProfit"],
        }
    if cmd in ("schedule", "run-demo"):
        from bybit_agent.scheduler import schedule

        events = schedule(
            settings,
            scanner=args.scan,
            demo=cmd == "run-demo",
            continuous=args.continuous,
            confirmed=getattr(args, "confirm_demo", False),
            paper=getattr(args, "paper", False),
            emit=emit,
        )
        if any(e.get("status") in ("FAILED", "BLOCKED") for e in events):
            raise SystemExit(1)
        return None
    raise ValueError("Unsupported command")
