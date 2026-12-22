"""Agno configuration for OmniRoute/OpenAI-compatible chat endpoints."""

import hashlib
import json
from dataclasses import dataclass, field
from importlib.resources import files
from time import monotonic

from agno.agent import Agent
from agno.exceptions import ModelProviderError
from agno.models.openai.like import OpenAILike
from openai import APIConnectionError, APIStatusError, APITimeoutError

from bybit_agent.agent.schemas import EntryDecision, OpportunityRanking, PositionReview
from bybit_agent.agent.tools import SnapshotTools
from bybit_agent.config import Settings

PROMPT_VERSION = "entry_v3"
SCAN_VERSION = "entry_scan_v3"
REVIEW_VERSION = "review_v4"
RANKING_VERSION = "ranking_v1"


def provider_failure(exc: ModelProviderError) -> dict:
    """Keep only verified transport metadata, never gateway text or headers."""
    cause = exc.__cause__
    if isinstance(cause, APITimeoutError):
        return {"failure": "TIMEOUT"}
    if isinstance(cause, APIConnectionError):
        return {"failure": "CONNECTION"}
    if not isinstance(cause, APIStatusError):
        return {"failure": "PROVIDER_ERROR"}
    code = cause.status_code
    category = {
        401: "AUTHENTICATION",
        403: "ACCESS_DENIED",
        429: "RATE_LIMIT",
        502: "GATEWAY",
        503: "UNAVAILABLE",
        504: "GATEWAY_TIMEOUT",
    }.get(code, "HTTP_ERROR")
    if code == 400:
        message = str(cause).casefold()
        if "response_format" in message and any(
            phrase in message
            for phrase in (
                "unsupported",
                "not support",
                "doesn't support",
                "unknown parameter",
            )
        ):
            category = "UNSUPPORTED_RESPONSE_FORMAT"
    return {"failure": category, "http_status": code}


@dataclass
class EvidenceFirstChat(OpenAILike):
    snapshot_tools: SnapshotTools | None = field(default=None, repr=False)
    requests: list[dict] = field(default_factory=list, repr=False)
    _omit_json_mode: bool = field(default=False, init=False)
    _sent_json_mode: bool = field(default=False, init=False)

    def _parse_provider_response(self, response, response_format=None):
        parsed = super()._parse_provider_response(response, response_format)
        choices = getattr(response, "choices", None) or []
        reason = choices[0].finish_reason if choices else None
        if reason in {"length", "stop", "tool_calls", "content_filter"} and (
            parsed.provider_data is not None
        ):
            parsed.provider_data["finish_reason"] = reason
        return parsed

    async def ainvoke(self, *args, **kwargs):
        try:
            return await self._recorded_invoke(*args, **kwargs)
        except ModelProviderError:
            if (
                not self._sent_json_mode
                or self.supports_native_structured_outputs
                or self.requests[-1].get("failure") != "UNSUPPORTED_RESPONSE_FORMAT"
            ):
                raise
            # Retry a rejected JSON-mode parameter once within the same deadline.
            # The output schema and all local validations remain mandatory.
            self._omit_json_mode = True
            return await self._recorded_invoke(*args, **kwargs)

    async def _recorded_invoke(self, *args, **kwargs):
        start = monotonic()
        record = {"completed": False}
        self._sent_json_mode = False
        try:
            if (
                self.snapshot_tools
                and len(self.requests) >= self.snapshot_tools.request_limit
            ):
                raise ValueError("Provider request budget exhausted")
            response = await super().ainvoke(*args, **kwargs)
            meta = response.provider_data or {}
            if meta.get("finish_reason"):
                record["finish_reason"] = meta["finish_reason"]
            if isinstance(meta.get("id"), str):
                record["response_id_hash"] = hashlib.sha256(
                    meta["id"].encode()
                ).hexdigest()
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
        except ModelProviderError as exc:
            record.update(provider_failure(exc))
            raise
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
        if self._omit_json_mode:
            params.pop("response_format", None)
        self._sent_json_mode = params.get("response_format") == {"type": "json_object"}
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
        **settings.generation_options(),
    }


def build_ranker(settings: Settings, *, model=None) -> Agent:
    validate_llm_settings(settings)
    return Agent(
        name="BybitOpportunityRanker",
        model=model or EvidenceFirstChat(**model_options(settings)),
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
    settings: Settings,
    tools: SnapshotTools,
    *,
    model=None,
    review=False,
    prefetched=False,
) -> Agent:
    validate_llm_settings(settings)
    options = model_options(settings)
    if review:
        options["max_tokens"] = settings.analysis.max_review_output_tokens
    model = model or EvidenceFirstChat(**options, snapshot_tools=tools)
    return Agent(
        name="BybitDemoAnalyst",
        model=model,
        tools=None if prefetched else tools.as_agno_tools(),
        output_schema=PositionReview if review else EntryDecision,
        instructions=prompt_text(
            REVIEW_VERSION if review else SCAN_VERSION if prefetched else PROMPT_VERSION
        ),
        use_json_mode=not settings.llm_structured_outputs,
        tool_call_limit=settings.analysis.max_tool_calls,
        retries=0,
        telemetry=False,
        debug_mode=False,
        markdown=False,
        add_history_to_context=False,
        add_datetime_to_context=False,
    )
