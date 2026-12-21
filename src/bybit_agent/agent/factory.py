"""Agno configuration for OmniRoute/OpenAI-compatible chat endpoints."""

import json
from dataclasses import dataclass, field
from importlib.resources import files
from time import monotonic

from agno.agent import Agent
from agno.models.openai.like import OpenAILike

from bybit_agent.agent.schemas import EntryDecision, OpportunityRanking, PositionReview
from bybit_agent.agent.tools import SnapshotTools
from bybit_agent.config import Settings

PROMPT_VERSION = "entry_v3"
REVIEW_VERSION = "review_v2"
RANKING_VERSION = "ranking_v1"


@dataclass
class EvidenceFirstChat(OpenAILike):
    snapshot_tools: SnapshotTools | None = field(default=None, repr=False)
    requests: list[dict] = field(default_factory=list, repr=False)

    async def ainvoke(self, *args, **kwargs):
        start = monotonic()
        record = {"completed": False}
        try:
            if (
                self.snapshot_tools
                and len(self.requests) >= self.snapshot_tools.request_limit
            ):
                raise ValueError("Provider request budget exhausted")
            response = await super().ainvoke(*args, **kwargs)
            # Some OpenAI-compatible models add arguments to a zero-argument
            # tool. This one always reads all frames of the bound snapshot.
            # Drop the object before Agno dispatch; never forward its contents.
            for call in response.tool_calls or []:
                function = call.get("function") or {}
                if function.get("name") != "get_trend_context":
                    continue
                try:
                    supplied = json.loads(function.get("arguments"))
                except (ValueError, TypeError):
                    continue
                if isinstance(supplied, dict) and supplied:
                    function["arguments"] = "{}"
                    record["trend_args_normalized"] = True
            record["completed"] = True
            return response
        finally:
            record["duration_seconds"] = monotonic() - start
            self.requests.append(record)

    def get_request_params(
        self, response_format=None, tools=None, tool_choice=None, run_response=None
    ):
        params = super().get_request_params(
            response_format, tools, tool_choice, run_response
        )
        for tool in params.get("tools") or []:
            function = tool.get("function", {})
            if function.get("name") == "get_trend_context":
                function["parameters"] = {
                    "type": "object",
                    "properties": {},
                    "required": [],
                    "additionalProperties": False,
                }
        calls = self.snapshot_tools.calls if self.snapshot_tools else []
        missing = {"get_trend_context", "get_candles", "get_indicators"} - {
            c["tool"]
            for c in calls
            if c["tool"] == "get_trend_context"
            or c["result"]["data"].get("timeframe") == "15m"
        }
        if missing and params.get("tools") and params.get("tool_choice") != "none":
            params["tools"] = [
                t
                for t in params["tools"]
                if t.get("function", {}).get("name") in missing
            ]
            params["tool_choice"] = "required"
            # Some gateways prioritize JSON text over tool use when both are requested.
            params.pop("response_format", None)
        return params


def validate_llm_settings(settings: Settings) -> None:
    if settings.llm_provider not in (
        "omniroute",
        "openai_like",
        "openai_compatible",
        "openai",
    ):
        raise ValueError(
            "Set LLM_PROVIDER to omniroute, openai_like, openai_compatible or openai"
        )
    if (
        not settings.llm_api_key
        or not settings.llm_model_id
        or not settings.llm_model_id.strip()
    ):
        raise ValueError("Set LLM_MODEL_ID and LLM_API_KEY locally before analysis")
    if settings.llm_provider != "openai" and not settings.llm_base_url:
        raise ValueError(
            "Set LLM_BASE_URL to your gateway API root, usually ending in /v1"
        )


def prompt_text(version=PROMPT_VERSION) -> str:
    return (
        files("bybit_agent.agent")
        .joinpath(f"prompts/{version}.md")
        .read_text(encoding="utf-8")
    )


def model_options(settings: Settings):
    return {
        "id": settings.llm_model_id,
        "api_key": settings.llm_api_key.get_secret_value(),
        "base_url": settings.llm_base_url or "https://api.openai.com/v1",
        "timeout": float(settings.analysis.timeout_seconds),
        "max_retries": 0,
        "retries": 0,
        "retry_with_guidance": False,
        "max_tokens": settings.analysis.max_output_tokens,
        "supports_native_structured_outputs": settings.llm_structured_outputs,
    }


def build_ranker(settings: Settings, *, model=None) -> Agent:
    validate_llm_settings(settings)
    return Agent(
        name="BybitOpportunityRanker",
        model=model or OpenAILike(**model_options(settings)),
        output_schema=OpportunityRanking,
        instructions=prompt_text(RANKING_VERSION),
        use_json_mode=not settings.llm_structured_outputs,
        retries=0,
        telemetry=False,
        debug_mode=False,
        markdown=False,
        add_history_to_context=False,
        add_datetime_to_context=False,
    )


def build_agent(
    settings: Settings, tools: SnapshotTools, *, model=None, review=False
) -> Agent:
    validate_llm_settings(settings)
    model = model or EvidenceFirstChat(**model_options(settings), snapshot_tools=tools)
    return Agent(
        name="BybitDemoAnalyst",
        model=model,
        tools=tools.as_agno_tools(),
        output_schema=PositionReview if review else EntryDecision,
        instructions=prompt_text(REVIEW_VERSION if review else PROMPT_VERSION),
        use_json_mode=not settings.llm_structured_outputs,
        tool_call_limit=settings.analysis.max_tool_calls,
        retries=0,
        telemetry=False,
        debug_mode=False,
        markdown=False,
        add_history_to_context=False,
        add_datetime_to_context=False,
    )
