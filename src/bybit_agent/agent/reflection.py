"""Post-trade opinions are never read by the entry, risk or execution paths."""

import asyncio
import hashlib
from datetime import UTC, datetime

from agno.agent import Agent
from pydantic import Field

from bybit_agent.agent.analysis import AnalysisError, quiet_provider_logs, usage
from bybit_agent.agent.factory import (
    EvidenceFirstChat,
    model_options,
    prompt_text,
    validate_llm_settings,
)
from bybit_agent.agent.schemas import QualitativeText
from bybit_agent.config import Model
from bybit_agent.storage.operations import encode

VERSION = "reflection_v1"


class Opinion(Model):
    assessment: QualitativeText = Field(min_length=1, max_length=800)
    limitations: QualitativeText = Field(min_length=1, max_length=600)
    hypothesis: QualitativeText = Field(min_length=1, max_length=600)


async def reflect(settings, evidence):
    validate_llm_settings(settings)
    prompt = prompt_text(VERSION)
    with quiet_provider_logs():
        try:
            agent = Agent(
                name="DemoTradeReviewer",
                model=EvidenceFirstChat(**model_options(settings)),
                instructions=prompt,
                output_schema=Opinion,
                use_json_mode=not settings.llm_structured_outputs,
                retries=0,
                telemetry=False,
                debug_mode=False,
                markdown=False,
                add_history_to_context=False,
                add_datetime_to_context=False,
            )
            result = await asyncio.wait_for(
                agent.arun(encode(evidence), stream=False),
                settings.analysis.timeout_seconds,
            )
            if result.status != "COMPLETED":
                raise AnalysisError("REFLECTION_INCOMPLETE")
            content = result.content
            opinion = (
                Opinion.model_validate_json(content)
                if isinstance(content, str)
                else Opinion.model_validate(content)
            )
        except Exception:  # noqa: BLE001 - do not propagate raw gateway responses
            raise AnalysisError("REFLECTION_FAILED") from None
    return {
        "created_at": datetime.now(UTC).isoformat(),
        "model_id": settings.llm_model_id,
        "prompt": VERSION,
        "prompt_hash": hashlib.sha256(prompt.encode()).hexdigest(),
        "opinion": opinion.model_dump(mode="json"),
        "usage": usage(result),
    }
