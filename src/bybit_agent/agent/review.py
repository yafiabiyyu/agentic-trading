"""Reassess the original thesis with fresh, frozen evidence."""

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from bybit_agent.agent.analysis import quiet_provider_logs, validate_proposal
from bybit_agent.agent.factory import REVIEW_VERSION, build_agent, prompt_text
from bybit_agent.agent.schemas import PositionReview
from bybit_agent.agent.tools import SnapshotTools
from bybit_agent.exchange.bybit_ccxt import BybitReader
from bybit_agent.market.snapshots import collect_snapshot
from bybit_agent.storage.database import database, save_snapshot
from bybit_agent.storage.operations import encode


def review_position(settings, item):
    path = settings.storage.database_path
    sid = None
    result = {
        "status": "REVIEW_FAILED",
        "model": settings.llm_model_id,
        "prompt": REVIEW_VERSION,
        "original_decision_id": item["decision_id"],
        "prompt_hash": hashlib.sha256(prompt_text(REVIEW_VERSION).encode()).hexdigest(),
    }
    try:
        reader = BybitReader(settings)
        reader.market()
        snap = collect_snapshot(reader, path)
        if snap.symbol != item["symbol"]:
            raise ValueError("Review symbol mismatch")
        sid = save_snapshot(path, snap)
        expiry = snap.cutoff + timedelta(seconds=settings.analysis.plan_ttl_seconds)
        with database(path) as con:
            history = [
                json.loads(row[0]).get("review")
                for row in con.execute(
                    "SELECT payload FROM position_reviews WHERE intent_id=? ORDER BY rowid DESC LIMIT 3",
                    (item["id"],),
                )
            ]
        tools = SnapshotTools(path, sid, settings.analysis.max_tool_calls)
        with quiet_provider_logs():
            agent = build_agent(settings, tools, review=True)
            message = encode(
                {
                    "original_decision": item["original"],
                    "quantity": item["filled"],
                    "protection": item["risk"],
                    "recent_reviews": history,
                    "snapshot_id": sid,
                    "cutoff": snap.cutoff.isoformat(),
                }
            )

            async def run():
                return await asyncio.wait_for(
                    agent.arun(message, stream=False), settings.analysis.timeout_seconds
                )

            output = asyncio.run(run())
            proposal = validate_proposal(output, tools, PositionReview)
        result.update(
            verified_facts=tools.facts.model_dump(mode="json"),
            tool_calls=tools.calls,
            provider_requests=agent.model.requests,
            tool_errors=tools.errors,
        )
        if snap.collected_at <= datetime.now(UTC) < expiry:
            result.update(
                status="SUCCEEDED",
                review=proposal.model_dump(mode="json"),
                valid_until=expiry.isoformat(),
            )
    except Exception as exc:  # noqa: BLE001 - redact all provider errors
        result["error_type"] = type(exc).__name__
    result["created_at"] = datetime.now(UTC).isoformat()
    with database(path) as con:
        con.execute(
            "INSERT INTO position_reviews VALUES(?,?,?,?)",
            (str(uuid4()), item["id"], sid, encode(result)),
        )
    return result
