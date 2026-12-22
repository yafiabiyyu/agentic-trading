import asyncio
import json
import sqlite3

import ccxt
from pydantic import ValidationError

from bybit_agent.commands import dispatch, emit, parse_args
from bybit_agent.config import load_settings
from bybit_agent.diagnostics import error_details
from bybit_agent.exchange.bybit_ccxt import BybitReader, BybitReadLimit


def main():
    args = parse_args()
    settings = None
    try:
        settings = load_settings(
            args.config,
            **(
                {"exchange": {"symbol": args.symbol}}
                if getattr(args, "symbol", None)
                else {}
            ),
        )
        if args.command not in ("snapshot", "diagnose", "analyze-once"):
            if (
                args.command in ("run-demo", "reconcile")
                and args.confirm_demo
                and settings.execution.demo_enabled
            ):
                from bybit_agent.storage.control import exclusive_writer

                with exclusive_writer(settings):
                    output = dispatch(settings, args)
            else:
                output = dispatch(settings, args)
            if output is not None:
                emit(output)
            return
        if args.command == "diagnose" and args.llm:
            from bybit_agent.agent.probe import probe_llm

            result = asyncio.run(probe_llm(settings))
            emit(result)
            if result["status"] != "SUCCEEDED":
                raise SystemExit(1)
            return
        if args.account and not (settings.api_key and settings.api_secret):
            raise ValueError(
                "Set BYBIT_DEMO_API_KEY and BYBIT_DEMO_API_SECRET locally for --account"
            )
        if args.command == "analyze-once":
            from bybit_agent.agent.analysis import analyze_snapshot
            from bybit_agent.agent.factory import validate_llm_settings
            from bybit_agent.market.snapshots import collect_snapshot
            from bybit_agent.storage.database import save_snapshot

            validate_llm_settings(settings)
            snapshot_id = args.snapshot_id
            if snapshot_id is None:
                reader = BybitReader(settings)
                reader.market()
                snapshot_id = save_snapshot(
                    settings.storage.database_path,
                    collect_snapshot(
                        reader,
                        settings.storage.database_path,
                        include_account=args.account,
                    ),
                )
            print(
                json.dumps(
                    asyncio.run(analyze_snapshot(settings, snapshot_id)), indent=2
                )
            )
            return
        reader = BybitReader(settings)
        market = reader.market()
        result = {
            "environment": "demo",
            "read_only": True,
            "symbol": market["symbol"],
            "contract_size": market["contractSize"],
            "precision": market["precision"],
            "limits": market["limits"],
            "private_account": "not_checked",
        }
        if args.command == "snapshot":
            from bybit_agent.market.snapshots import collect_snapshot
            from bybit_agent.storage.database import save_snapshot

            snapshot = collect_snapshot(
                reader, settings.storage.database_path, include_account=args.account
            )
            result.update(
                snapshot_id=save_snapshot(settings.storage.database_path, snapshot),
                cutoff=snapshot.cutoff.isoformat(),
                frames={
                    k: {
                        "candles": len(v.candles),
                        "indicators": v.indicators,
                        "trend": v.trend.model_dump(),
                    }
                    for k, v in snapshot.frames.items()
                },
            )
        elif args.account:
            result["private_account"] = reader.account()
        print(json.dumps(result, indent=2, default=str))
    except KeyboardInterrupt:
        result = {"status": "STOPPED", "reason": "CTRL_C", "command": args.command}
        if (args.command == "run-demo" and not args.dry_run) or (
            args.command in ("reconcile", "watchdog") and args.confirm_demo
        ):
            result["hint"] = (
                "Pemantauan berhenti. Ctrl+C tidak menutup posisi atau membatalkan "
                "order. Periksa dengan uv run bybit-agent reconcile."
            )
        emit(result)
        if args.command != "watch" and not getattr(args, "continuous", False):
            raise SystemExit(130) from None
    except ValidationError as exc:
        message = "Invalid configuration" if settings is None else "Invalid data"
        emit({"error": message, **error_details(exc)})
        raise SystemExit(1) from None
    except BybitReadLimit as exc:
        emit({"error": "RateLimitExceeded", **exc.details()})
        raise SystemExit(1) from None
    except ccxt.BaseError as exc:
        # Exchange errors can contain request details; output only the type.
        print(
            json.dumps(
                {
                    "error": type(exc).__name__,
                    "hint": "Check connectivity, region availability and demo credentials; no raw response logged",
                }
            )
        )
        raise SystemExit(1) from None
    except (KeyError, RuntimeError, ArithmeticError, OSError, sqlite3.Error) as exc:
        emit({"error": type(exc).__name__})
        raise SystemExit(1) from None
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
