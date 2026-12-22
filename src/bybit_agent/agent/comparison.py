"""Retrospective opinion on the same frozen scan inputs. Never publish a Decision."""

import asyncio
import json
import time

from bybit_agent.agent.analysis import (
    quiet_provider_logs,
    scan_request,
    usage,
    validate_proposal,
)
from bybit_agent.agent.budget import ensure_budget, record_usage
from bybit_agent.agent.factory import build_agent
from bybit_agent.agent.retry import complete
from bybit_agent.agent.tools import SnapshotTools
from bybit_agent.storage.database import load_snapshot


async def compare_snapshot(settings, sid, model_id):
    scoped = settings.model_copy(update={"llm_model_id": model_id})
    path = settings.storage.database_path
    snapshot = load_snapshot(path, sid)
    tools = SnapshotTools(path, sid, settings.analysis.max_tool_calls)
    message = json.dumps(
        scan_request(snapshot, sid, tools), separators=(",", ":"), allow_nan=False
    )
    with quiet_provider_logs():
        try:
            ensure_budget(settings)
            agent = build_agent(scoped, tools, prefetched=True)
            from pydantic import ValidationError

            from bybit_agent.agent.analysis import AnalysisError

            costs = {}
            deadline = time.monotonic() + settings.analysis.timeout_seconds
            async with asyncio.timeout(settings.analysis.timeout_seconds):
                for attempt in range(2):
                    output, _ = await complete(
                        agent,
                        message,
                        remaining=lambda: deadline - time.monotonic(),
                        retries=settings.analysis.max_provider_retries,
                        delay=settings.analysis.provider_retry_delay_seconds,
                    )
                    measured = usage(output)
                    record_usage(settings, measured)
                    for k, v in measured.items():
                        costs[k] = costs.get(k, 0) + v
                    try:
                        validated = validate_proposal(output, tools, prefetched=True)
                        break
                    except (ValidationError, AnalysisError) as exc:
                        if attempt or (
                            isinstance(exc, AnalysisError)
                            and str(exc)
                            not in {
                                "UNKNOWN_EVIDENCE",
                                "INCOMPLETE_EVIDENCE",
                                "MISSING_TREND_EVIDENCE",
                                "EMA_COMPARISON_MISMATCH",
                                "ENTRY_QUOTE_MISMATCH",
                            }
                        ):
                            raise
                        message = json.dumps(
                            {
                                **json.loads(message),
                                "correction": "Return complete JSON. Copy all IDs, EMA checks and observed entry quote exactly.",
                            }
                        )
            return {
                "status": "SUCCEEDED",
                "model": model_id,
                "snapshot_id": sid,
                "proposal": validated.model_dump(mode="json"),
                "usage": costs,
                "correction": bool(attempt),
            }
        except Exception as exc:  # noqa: BLE001 - sanitized comparison failure, never substitute WAIT
            return {
                "status": "FAILED",
                "model": model_id,
                "snapshot_id": sid,
                "error_type": type(exc).__name__,
            }
