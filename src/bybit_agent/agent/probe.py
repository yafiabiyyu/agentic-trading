"""Check one configured model route independently of the exchange and journal."""

import asyncio
from time import monotonic
from typing import Literal

from agno.agent import Agent
from pydantic import ValidationError

from bybit_agent.agent.analysis import provider_details, quiet_provider_logs
from bybit_agent.agent.factory import (
    EvidenceFirstChat,
    model_options,
    validate_llm_settings,
)
from bybit_agent.config import Model, Settings


class ProbeReply(Model):
    status: Literal["OK"]


async def probe_llm(settings: Settings, *, model=None) -> dict:
    validate_llm_settings(settings)
    agent = Agent(
        name="BybitRouteProbe",
        model=model or EvidenceFirstChat(**model_options(settings)),
        output_schema=ProbeReply,
        use_json_mode=not settings.llm_structured_outputs,
        retries=0,
        telemetry=False,
        debug_mode=False,
        markdown=False,
        add_history_to_context=False,
        add_datetime_to_context=False,
    )
    result = {
        "status": "FAILED",
        "model_id": settings.llm_model_id,
        "generation": settings.generation_options(),
        "timeout_seconds": settings.analysis.timeout_seconds,
        "ranking_timeout_seconds": settings.schedule.ranking_timeout_seconds,
    }
    start = monotonic()
    try:
        with quiet_provider_logs():
            output = await asyncio.wait_for(
                agent.arun(
                    'Return only the JSON object {"status":"OK"}.', stream=False
                ),
                timeout=settings.analysis.timeout_seconds,
            )
        if output.status != "COMPLETED":
            result.update(
                error_code="PROVIDER_RUN_INCOMPLETE", **provider_details(agent, output)
            )
        else:
            if isinstance(output.content, str):
                ProbeReply.model_validate_json(output.content)
            else:
                ProbeReply.model_validate(output.content)
            result["status"] = "SUCCEEDED"
    except TimeoutError:
        result.update(status="TIMEOUT", error_code="ANALYSIS_TIMEOUT")
    except ValidationError:
        result["error_code"] = "INVALID_OUTPUT"
    except Exception:  # noqa: BLE001 - never return raw provider errors
        result.update(error_code="PROVIDER_OR_RUNTIME_ERROR", **provider_details(agent))
    result["duration_seconds"] = round(monotonic() - start, 3)
    result["provider_request_count"] = len(agent.model.requests)
    return result
