"""Reassess the original thesis with fresh, frozen evidence."""

import asyncio
import hashlib
import json
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from pydantic import ValidationError

from bybit_agent.agent.analysis import (
    AnalysisError,
    quiet_provider_logs,
    scan_request,
    usage,
    validate_proposal,
)
from bybit_agent.agent.budget import BudgetExceeded, ensure_budget, record_usage
from bybit_agent.agent.factory import REVIEW_VERSION, build_agent, prompt_text
from bybit_agent.agent.retry import complete
from bybit_agent.agent.schemas import PositionReview
from bybit_agent.agent.tools import SnapshotTools
from bybit_agent.exchange.demo import DemoReader
from bybit_agent.market.snapshots import collect_snapshot
from bybit_agent.storage.database import database, save_snapshot
from bybit_agent.storage.operations import encode


def review_position(settings, item):
    path = settings.storage.database_path
    sid = None
    agent = tools = None
    result = {
        "status": "REVIEW_FAILED",
        "model": settings.llm_model_id,
        "prompt": REVIEW_VERSION,
        "original_decision_id": item["decision_id"],
        "prompt_hash": hashlib.sha256(prompt_text(REVIEW_VERSION).encode()).hexdigest(),
    }
    try:
        ensure_budget(settings)
        reader = DemoReader(settings)
        reader.last_quote = reader.market_quote()
        snap = collect_snapshot(reader, path)
        if (
            "review_close_ms" in item
            and int(snap.cutoff.timestamp() * 1000) // 900000 * 900000
            != item["review_close_ms"]
        ):
            raise ValueError("Review candle changed")
        if (
            snap.market_context
            and (snap.cutoff - snap.market_context.observed_at).total_seconds()
            > settings.analysis.max_quote_age_seconds
        ):
            raise ValueError("Review quote stale")
        if snap.symbol != item["symbol"]:
            raise ValueError("Review symbol mismatch")
        sid = save_snapshot(path, snap)
        expiry = snap.cutoff + timedelta(seconds=settings.analysis.plan_ttl_seconds)
        with database(path) as con:
            history = [
                {
                    key: json.loads(row[0])["review"][key]
                    for key in ("action", "thesis_status")
                }
                for row in con.execute(
                    """SELECT payload FROM position_reviews WHERE intent_id=?
                        AND json_extract(payload,'$.status')='SUCCEEDED'
                        AND json_extract(payload,'$.created_at')<=?
                        ORDER BY json_extract(payload,'$.created_at') DESC LIMIT 3""",
                    (item["id"], snap.cutoff.astimezone(UTC).isoformat()),
                )
            ]
        tools = SnapshotTools(path, sid, settings.analysis.max_tool_calls)
        with quiet_provider_logs():
            agent = build_agent(settings, tools, review=True, prefetched=True)
            request = {
                "original_decision": {
                    k: item["original"].get(k)
                    for k in (
                        "action",
                        "entry_reference",
                        "max_holding_until",
                        "thesis_summary",
                        "invalidation_description",
                    )
                },
                "actual_entry_vwap": item.get("actual", {}).get("vwap"),
                "protection": {k: item["risk"][k] for k in ("stop", "target")},
                "recent_reviews": history,
                "snapshot_id": sid,
                "cutoff": snap.cutoff.isoformat(),
                "evidence": scan_request(snap, sid, tools)["evidence"],
            }

            async def run():
                result["usage"] = {}
                timeout = min(
                    settings.analysis.timeout_seconds,
                    (expiry - datetime.now(UTC)).total_seconds(),
                )
                deadline = time.monotonic() + max(0.0, timeout)
                async with asyncio.timeout(timeout):
                    for attempt in range(2):
                        output, retried = await complete(
                            agent,
                            encode(request),
                            remaining=lambda: deadline - time.monotonic(),
                            retries=settings.analysis.max_provider_retries,
                            delay=settings.analysis.provider_retry_delay_seconds,
                        )
                        if retried:
                            result["provider_retries"] = (
                                result.get("provider_retries", 0) + retried
                            )
                        measured = usage(output)
                        for key, value in measured.items():
                            result["usage"][key] = result["usage"].get(key, 0) + value
                        try:
                            return validate_proposal(
                                output, tools, PositionReview, prefetched=True
                            )
                        except (ValidationError, AnalysisError) as exc:
                            if attempt or (
                                isinstance(exc, AnalysisError)
                                and str(exc)
                                not in {
                                    "UNKNOWN_EVIDENCE",
                                    "INCOMPLETE_EVIDENCE",
                                    "MISSING_TREND_EVIDENCE",
                                    "EMA_COMPARISON_MISMATCH",
                                }
                            ):
                                raise
                            request["correction"] = {
                                "task": "Return complete PositionReview JSON. Copy the supplied ema_checks and cite all supplied evidence IDs exactly once. Indonesian words only in reason_summary.",
                                "ema_checks": tools.facts.ema_checks.model_dump(),
                                "trend_id": request["evidence"]["get_trend_context"][
                                    "evidence_id"
                                ],
                            }
                            result["correction"] = True

            proposal = asyncio.run(run())
        result["verified_facts"] = tools.facts.model_dump(mode="json")
        if snap.collected_at <= datetime.now(UTC) < expiry:
            result.update(
                status="SUCCEEDED",
                review=proposal.model_dump(mode="json"),
                valid_until=expiry.isoformat(),
            )
    except BudgetExceeded:
        result["error_code"] = "LLM_BUDGET_EXHAUSTED"
        result["error_type"] = "BudgetExceeded"
    except Exception as exc:  # noqa: BLE001 - redact all provider errors
        result["error_type"] = type(exc).__name__
    record_usage(settings, result.get("usage"))
    if tools:
        result.update(tool_calls=tools.calls, tool_errors=tools.errors)
    if agent:
        result["provider_requests"] = getattr(
            getattr(agent, "model", None), "requests", []
        )
    result["created_at"] = datetime.now(UTC).isoformat()
    with database(path) as con:
        con.execute(
            "INSERT INTO position_reviews VALUES(?,?,?,?)",
            (str(uuid4()), item["id"], sid, encode(result)),
        )
    return result
