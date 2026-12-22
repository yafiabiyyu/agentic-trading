"""Non-entry CLI operations. Order submission is only available in explicit Demo commands."""

import argparse
import json
import sys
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
        ("diagnose", "Inspect Bybit market, Demo account or LLM route"),
        ("snapshot", "Collect closed candles without LLM"),
        ("analyze-once", "Analyze a symbol or saved snapshot without orders"),
        ("size", "Preview linear USDT sizing using public instrument metadata"),
        ("evaluate", "Replay stored decisions with closed 1m candles"),
        ("report", "Show portfolio, signal and version metrics"),
        (
            "reflect",
            "Inspect facts or request a post-trade opinion for a closed Demo intent",
        ),
        ("experiment-init", "Freeze upcoming holdout and forward windows"),
        (
            "experiment-report",
            "Inspect a registered experiment, optionally refresh public data",
        ),
        ("backup", "Create a verified local SQLite backup"),
        ("health", "Inspect local heartbeat, incidents and position"),
        ("control", "Set persistent local operating mode"),
        ("audit-ledger", "Compare closed intent to Demo account transactions"),
        ("watchdog", "Watch local health, optionally resume abandoned intents"),
        ("recover", "Mark interrupted analysis runs"),
        ("scan", "Rank liquid USDT perpetual candidates without LLM"),
        ("watch", "Scan and stream multiple USDT perpetual pairs without orders"),
        ("history", "Inspect recent scheduler events and rejection reasons offline"),
        ("schedule", "Analyze the last closed 15m bar per symbol"),
        ("preflight", "Check Demo account and trading limits without submitting"),
        ("run-demo", "Analyze and manage a Demo position until flat"),
        ("reconcile", "Inspect or resume an active Demo intent"),
    ):
        parser = actions.add_parser(name, help=help_text)
        parser.add_argument("--config", type=Path)
        if name not in (
            "backup",
            "health",
            "control",
            "watchdog",
            "audit-ledger",
            "recover",
            "scan",
            "watch",
            "reconcile",
            "reflect",
            "experiment-init",
            "experiment-report",
        ):
            parser.add_argument("--symbol")
        if name == "health":
            parser.add_argument(
                "--prometheus",
                action="store_true",
                help="Print numeric metrics in Prometheus text format",
            )
        if name == "backup":
            parser.add_argument("--to", type=Path, required=True)
        if name == "control":
            from bybit_agent.storage.control import MODES

            parser.add_argument("--mode", choices=MODES, required=True)
        if name == "audit-ledger":
            parser.add_argument("--intent-id", required=True)
        if name.startswith("experiment-"):
            parser.add_argument("--name", required=True)
        if name == "experiment-init":
            parser.add_argument("--mode", choices=["preview", "demo"], required=True)
            for param in ("holdout-days", "forward-days", "min-trades"):
                parser.add_argument("--" + param, type=int, required=True)
            parser.add_argument("--previous-model")
            parser.add_argument("--trials", type=int, default=1)
            parser.add_argument("--min-effect-bps", type=float, default=0)
            parser.add_argument("--horizon-minutes", type=int, default=60)
        if name == "experiment-report":
            parser.add_argument(
                "--refresh",
                action="store_true",
                help="Download missing closed public candles",
            )
            parser.add_argument(
                "--compare-previous",
                type=int,
                choices=range(1, 101),
                metavar="N",
                help="Request up to N paired opinions from the registered previous model",
            )
        if name == "reflect":
            parser.add_argument("--intent-id", required=True)
            parser.add_argument(
                "--llm",
                action="store_true",
                help="Request and store a read-only opinion",
            )
        if name in ("scan", "watch", "schedule", "run-demo"):
            parser.add_argument(
                "--top", type=int, choices=range(1, 11), help="Number of candidates"
            )
        if name == "watch":
            parser.add_argument(
                "--json",
                action="store_true",
                help="Print price updates as JSON instead of a terminal table",
            )
            parser.add_argument(
                "--analyze",
                action="store_true",
                help="Run Agno on confirmed 15m closes",
            )
            parser.add_argument(
                "--seconds",
                type=int,
                help="Stop after N seconds (default: until Ctrl+C)",
            )
        if name == "history":
            parser.add_argument(
                "--limit", type=int, default=10, help="Show the latest 1 to 100 events"
            )
        if name in ("diagnose", "snapshot", "analyze-once"):
            parser.add_argument(
                "--account", action="store_true", help="Read private Demo account"
            )
        if name == "diagnose":
            parser.add_argument(
                "--llm",
                action="store_true",
                help="Test a small JSON reply without Bybit or storage",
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
        if name == "run-demo":
            parser.add_argument(
                "--experiment", help="Use a registered time window and configuration"
            )
            parser.add_argument(
                "--dry-run",
                action="store_true",
                help="Preview --scan ranking with Demo account reads only",
            )
        if name in ("run-demo", "reconcile", "watchdog", "control"):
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
    if args.command == "diagnose" and args.llm and (args.account or args.symbol):
        root.error("--llm cannot be combined with --account or --symbol")
    if getattr(args, "snapshot_id", None) is not None and (
        args.account or args.symbol or not args.snapshot_id
    ):
        root.error("--snapshot-id cannot be combined with --account or --symbol")
    if getattr(args, "scan", False) and args.symbol:
        root.error("Choose --scan or --symbol")
    if getattr(args, "experiment", None) is not None and (
        not args.experiment.strip() or not args.scan
    ):
        root.error("--experiment requires a name and --scan")
    if args.command in ("run-demo", "schedule") and args.top and not args.scan:
        root.error("--top requires --scan")
    if getattr(args, "dry_run", False) and (not args.scan or args.confirm_demo):
        root.error(
            "--dry-run requires --scan and cannot be combined with --confirm-demo"
        )
    if args.command == "watch" and args.seconds is not None and args.seconds <= 0:
        root.error("--seconds must be positive")
    if args.command == "history" and not 1 <= args.limit <= 100:
        root.error("--limit must be between 1 and 100")
    return args


def emit(result):
    print(json.dumps(result, indent=2, default=str, allow_nan=False), flush=True)


def emit_watch(result):
    if result.get("status") != "WATCHING":
        emit(result)
        return
    lines = [f"{'PAIR':<23} {'LAST':>16} {'15M':>10}   {'UTC':<8}  STATUS"]
    for pair in result["pairs"]:
        price = str(pair.get("last", "-"))
        change = f"{pair['change_15m_pct']:+.2f}%" if "last" in pair else "-"
        clock = pair["updated_at"][11:19] if "updated_at" in pair else "-"
        lines.append(
            f"{pair['symbol']:<23} {price:>16} {change:>10}   {clock:<8}  {pair['status']}"
        )
    print("\n".join(lines), flush=True)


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
    if cmd == "backup":
        from bybit_agent.storage.backup import backup

        return backup(path, args.to)
    if cmd == "health":
        from bybit_agent.storage.control import health

        result = health(settings)
        if args.prometheus:
            from bybit_agent.storage.control import prometheus

            print(prometheus(result), flush=True)
            if result["status"] != "HEALTHY":
                raise SystemExit(2)
            return None
        if result["status"] != "HEALTHY":
            emit(result)
            raise SystemExit(2)
        return result
    if cmd == "control":
        from bybit_agent.storage.control import set_mode

        if (
            args.mode in ("CLOSE_ONLY", "EMERGENCY", "RUNNING")
            and not args.confirm_demo
        ):
            raise ValueError("CLOSE_ONLY, EMERGENCY or RUNNING requires --confirm-demo")
        if not path.is_file():
            raise ValueError("Journal does not exist")
        return set_mode(path, args.mode)
    if cmd == "watchdog":
        from bybit_agent.execution.watchdog import watchdog

        return watchdog(settings, args.confirm_demo, emit)
    if cmd == "audit-ledger":
        from bybit_agent.execution.audit import audit_closed

        result = audit_closed(settings, args.intent_id)
        if result["status"] != "MATCHED":
            emit(result)
            raise SystemExit(2)
        return result
    if cmd == "size":
        return preview(settings, args)
    if cmd == "reflect":
        from bybit_agent.evaluation.quality import post_trade

        return post_trade(settings, args.intent_id, ask_agent=args.llm)
    if cmd == "experiment-init":
        from bybit_agent.evaluation.experiment import Plan, register

        return register(
            settings,
            Plan(
                name=args.name,
                mode=args.mode,
                holdout_days=args.holdout_days,
                forward_days=args.forward_days,
                min_trades=args.min_trades,
                previous_model=args.previous_model,
                trials=args.trials,
                min_effect_bps=args.min_effect_bps,
                horizon_minutes=args.horizon_minutes,
            ),
        )
    if cmd == "experiment-report":
        from bybit_agent.evaluation.forward import experiment_report

        return experiment_report(
            settings,
            args.name,
            refresh=args.refresh,
            compare=args.compare_previous or 0,
        )
    if cmd == "history":
        from bybit_agent.storage.operations import history

        return history(path, args.symbol, args.limit)
    if getattr(args, "top", None):
        settings.schedule.candidates = args.top
    if cmd == "watch":
        import asyncio

        from bybit_agent.watch import watch

        output = emit if args.json or not sys.stdout.isatty() else emit_watch
        return asyncio.run(
            watch(settings, analyze=args.analyze, seconds=args.seconds, emit=output)
        )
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
            account, _ = DemoReader(settings).account_quote()
            return {
                "state": "UNTRACKED_EXPOSURE"
                if account.positions or account.orders
                else "IDLE",
                "positions": account.positions,
                "orders": account.orders,
            }
        scoped = for_symbol(settings, item["symbol"])
        if args.confirm_demo:
            result = resume(
                scoped,
                DemoBroker(
                    scoped,
                    confirmed=True,
                    recovery=item if item.get("market") else None,
                ),
                emit,
            )
            if result["state"] == "RECOVERY_REQUIRED":
                emit(result)
                raise SystemExit(1)
            return result
        reader = DemoReader(scoped, recovery=item if item.get("market") else None)
        order = reader.order("bae" + item["id"])
        position = reader.position()
        return {
            **summary(item),
            "exchange_status": order["orderStatus"] if order else "UNKNOWN",
            "position_size": position["size"],
            "protection_verified": bool(
                Decimal(position["size"]) > 0
                and position["side"] == item["side"]
                and Decimal(position.get("stopLoss") or 0)
                == Decimal(item["risk"]["stop"])
                and Decimal(position.get("takeProfit") or 0)
                == Decimal(item["risk"]["target"])
                and reader.protection("bae" + item["id"], position)
            ),
            "stop": position["stopLoss"],
            "target": position["takeProfit"],
        }
    if cmd in ("schedule", "run-demo"):
        from bybit_agent.scheduler import schedule

        preview_ranking = getattr(args, "dry_run", False)
        events = schedule(
            settings,
            scanner=args.scan,
            demo=cmd == "run-demo" and not preview_ranking,
            preview_ranking=preview_ranking,
            continuous=args.continuous,
            confirmed=getattr(args, "confirm_demo", False),
            paper=getattr(args, "paper", False),
            experiment=getattr(args, "experiment", None),
            emit=emit,
        )
        # A rejected alternative must not turn a successful selection into a CLI error.
        outcome = [e for e in events if e.get("symbol") == "*"] or events
        if any(
            e.get("status") in ("FAILED", "BLOCKED", "RECOVERY_REQUIRED")
            or e.get("execution", {}).get("state")
            in ("REJECTED", "CANCELLED", "EXPIRED", "RECOVERY_REQUIRED", "UNKNOWN")
            for e in outcome
        ):
            raise SystemExit(1)
        return None
    raise ValueError("Unsupported command")
