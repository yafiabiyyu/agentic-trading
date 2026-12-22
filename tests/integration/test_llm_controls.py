"""Transient retry, daily token budget and ranking correction controls."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from openai import AsyncOpenAI
from test_analysis import proposal, read_required, setup_run

from bybit_agent.agent.analysis import AnalysisError, analyze_snapshot
from bybit_agent.agent.factory import EvidenceFirstChat, build_agent
from bybit_agent.agent.facts import EmaChecks
from bybit_agent.agent.ranking import Opportunity, rank_opportunities
from bybit_agent.config import Settings
from bybit_agent.storage.database import database
from bybit_agent.storage.operations import add_llm_usage, llm_usage


def chat_completion(content):
    return httpx.Response(
        200,
        json={
            "id": "test",
            "object": "chat.completion",
            "created": 1700000000,
            "model": "test/model",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": json.dumps(content)},
                    "finish_reason": "stop",
                }
            ],
        },
    )


def prefetch_run(settings, sid, handler):
    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = AsyncOpenAI(
                api_key="mock",
                base_url="https://gateway.invalid/v1",
                http_client=http,
                max_retries=0,
            )

            def factory(config, tools, *, prefetched):
                model = EvidenceFirstChat(
                    id="test/model",
                    async_client=client,
                    supports_native_structured_outputs=config.llm_structured_outputs,
                    snapshot_tools=tools,
                )
                return build_agent(config, tools, model=model, prefetched=prefetched)

            return await analyze_snapshot(
                settings, sid, agent_factory=factory, prefetch=True
            )

    return run()


@pytest.mark.parametrize(
    ("retries", "expected_requests", "outcome"),
    [(1, 2, "SUCCEEDED"), (0, 1, "FAILED")],
)
def test_transient_provider_error_retries_within_budget(
    tmp_path, retries, expected_requests, outcome
):
    settings, sid = setup_run(tmp_path)
    settings.analysis.max_provider_retries = retries
    settings.analysis.provider_retry_delay_seconds = 0
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            return httpx.Response(503, json={"error": {"message": "sensitive-body"}})
        payload = json.loads(body["messages"][-1]["content"])
        evidence = payload["evidence"]
        return chat_completion(
            proposal("SHORT", [value["evidence_id"] for value in evidence.values()])
        )

    if outcome == "SUCCEEDED":
        result = asyncio.run(prefetch_run(settings, sid, handler))
        assert result["decision"]["action"] == "SHORT"
    else:
        with pytest.raises(AnalysisError) as error:
            asyncio.run(prefetch_run(settings, sid, handler))
        assert error.value.error_code == "PROVIDER_RUN_INCOMPLETE"
    assert len(requests) == expected_requests
    with database(settings.storage.database_path) as con:
        audit = json.loads(
            con.execute("SELECT payload FROM analysis_runs").fetchone()[0]
        )
    assert len(audit["provider_requests"]) == expected_requests
    assert audit.get("provider_retries", 0) == int(expected_requests == 2)
    if outcome == "SUCCEEDED":
        assert "provider_failure" not in audit and "provider_status" not in audit
    else:
        assert audit["provider_failure"] == "UNAVAILABLE"


def test_transient_retry_skipped_when_backoff_does_not_fit(tmp_path):
    settings, sid = setup_run(tmp_path)
    settings.analysis.timeout_seconds = 1
    settings.analysis.provider_retry_delay_seconds = 5
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(503, json={"error": {"message": "sensitive-body"}})

    with pytest.raises(AnalysisError) as error:
        asyncio.run(prefetch_run(settings, sid, handler))
    assert error.value.provider_details["provider_failure"] == "UNAVAILABLE"
    assert len(requests) == 1


def test_non_transient_failure_is_not_retried(tmp_path):
    settings, sid = setup_run(tmp_path)
    settings.analysis.provider_retry_delay_seconds = 0
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(400, json={"error": {"message": "sensitive-body"}})

    with pytest.raises(AnalysisError) as error:
        asyncio.run(prefetch_run(settings, sid, handler))
    assert error.value.provider_details["provider_failure"] == "HTTP_ERROR"
    assert len(requests) == 1


def test_daily_token_budget_blocks_new_flow_and_alerts(tmp_path):
    settings, sid = setup_run(tmp_path)
    settings.analysis.daily_token_budget = 100

    def seeded(config, tools):
        async def arun(message, stream=False):
            ids, _ = read_required(tools)
            return SimpleNamespace(
                content=proposal("WAIT", ids),
                metrics=SimpleNamespace(
                    input_tokens=60, output_tokens=60, total_tokens=120
                ),
            )

        return SimpleNamespace(arun=arun)

    result = asyncio.run(analyze_snapshot(settings, sid, agent_factory=seeded))
    assert result["decision"]["action"] == "WAIT"
    path = settings.storage.database_path
    with database(path) as con:
        assert con.execute("SELECT tokens FROM llm_usage").fetchone()[0] == 120
        alerts = con.execute("SELECT code,detail FROM alerts").fetchall()
    assert alerts == [("LLM_BUDGET_EXHAUSTED", "tokens=120 cap=100")]

    calls = []

    async def blocked(message, stream=False):
        calls.append(message)

    with pytest.raises(AnalysisError, match="LLM_BUDGET_EXHAUSTED"):
        asyncio.run(
            analyze_snapshot(
                settings,
                sid,
                agent_factory=lambda config, tools: SimpleNamespace(arun=blocked),
            )
        )
    assert not calls


def test_llm_usage_counts_per_utc_day(tmp_path):
    path = tmp_path / "usage.db"
    first = datetime(2026, 1, 1, 23, 0, tzinfo=UTC)
    second = datetime(2026, 1, 2, 1, 0, tzinfo=UTC)
    assert llm_usage(path, now=first) == 0
    assert add_llm_usage(path, 50, now=first) == 50
    assert add_llm_usage(path, 25, now=first) == 75
    assert add_llm_usage(path, 10, now=second) == 10
    assert llm_usage(path, now=first) == 75
    assert llm_usage(path, now=second) == 10
    assert add_llm_usage(path, 0, now=second) == 10


def opportunity(symbol):
    checks = {
        f"{tf}_ema{length}": "above"
        for tf in ("m15", "h1", "h4")
        for length in (20, 200)
    }
    return Opportunity(
        symbol=symbol,
        action="LONG",
        thesis="Struktur naik.",
        invalidation="Harga turun di bawah ayunan.",
        ema_checks=EmaChecks(**checks),
        rsi_15m="55",
        stop_atr="1.5",
        target_atr="3",
        net_reward_risk="1.8",
        cost_fraction_of_risk="0.1",
        entry_deviation_bps="2",
        spread_bps="1",
        turnover_usdt="20000000",
        range_pct="5",
    )


def ranking_settings(tmp_path):
    return Settings(
        _env_file=None,
        storage={"database_path": tmp_path / "ranking.db"},
    )


def test_ranking_gets_one_correction_with_identical_candidates(tmp_path):
    settings = ranking_settings(tmp_path)
    first, second = "AAA/USDT:USDT", "BBB/USDT:USDT"
    seen = []

    async def arun(message, stream=False):
        seen.append(json.loads(message))
        if len(seen) == 1:
            return SimpleNamespace(
                status="COMPLETED",
                content={
                    "action": "SELECT",
                    "ordered_symbols": [first],
                    "reason_summary": "Momentum lebih kuat.",
                },
            )
        return SimpleNamespace(
            status="COMPLETED",
            content={
                "action": "SELECT",
                "ordered_symbols": [first, second],
                "reason_summary": "Momentum lebih kuat.",
            },
        )

    result = asyncio.run(
        rank_opportunities(
            settings,
            [opportunity(first), opportunity(second)],
            agent_factory=lambda _: SimpleNamespace(arun=arun),
        )
    )
    assert result.action == "SELECT"
    assert result.ordered_symbols == [first, second]
    assert len(seen) == 2
    assert seen[1]["candidates"] == seen[0]["candidates"]
    assert "correction" in seen[1] and "output_schema" in seen[1]


def test_ranking_fails_after_two_invalid_outputs(tmp_path):
    settings = ranking_settings(tmp_path)
    calls = []

    async def arun(message, stream=False):
        calls.append(json.loads(message))
        return SimpleNamespace(
            status="COMPLETED",
            content={
                "action": "SELECT",
                "ordered_symbols": ["AAA/USDT:USDT"],
                "reason_summary": "Momentum lebih kuat.",
            },
        )

    with pytest.raises(AnalysisError) as error:
        asyncio.run(
            rank_opportunities(
                settings,
                [opportunity("AAA/USDT:USDT"), opportunity("BBB/USDT:USDT")],
                agent_factory=lambda _: SimpleNamespace(arun=arun),
            )
        )
    assert error.value.error_code == "INVALID_RANKING"
    assert len(calls) == 2


def test_ranking_factory_failure_is_redacted(tmp_path):
    settings = ranking_settings(tmp_path)

    def factory(_):
        raise RuntimeError("secret-provider-detail")

    with pytest.raises(AnalysisError) as error:
        asyncio.run(
            rank_opportunities(
                settings,
                [opportunity("AAA/USDT:USDT"), opportunity("BBB/USDT:USDT")],
                agent_factory=factory,
            )
        )
    assert error.value.error_code == "RANKING_PROVIDER_ERROR"
    assert "secret" not in str(error.value)


def test_ranking_correction_shares_the_timeout(tmp_path):
    settings = ranking_settings(tmp_path)
    calls = []

    async def arun(message, stream=False):
        calls.append(json.loads(message))
        if len(calls) == 1:
            return SimpleNamespace(
                status="COMPLETED",
                content={
                    "action": "SELECT",
                    "ordered_symbols": ["AAA/USDT:USDT"],
                    "reason_summary": "Momentum lebih kuat.",
                },
            )
        raise TimeoutError

    with pytest.raises(AnalysisError) as error:
        asyncio.run(
            rank_opportunities(
                settings,
                [opportunity("AAA/USDT:USDT"), opportunity("BBB/USDT:USDT")],
                agent_factory=lambda _: SimpleNamespace(arun=arun),
            )
        )
    assert error.value.error_code == "RANKING_TIMEOUT"
    assert len(calls) == 2


def test_complete_retries_raised_transient_error_with_backoff():
    from agno.exceptions import ModelProviderError
    from openai import APIConnectionError

    from bybit_agent.agent.retry import complete

    class FlakyAgent:
        model = SimpleNamespace(requests=[])

        def __init__(self):
            self.calls = 0

        async def arun(self, message, stream=False):
            self.calls += 1
            if self.calls == 1:
                error = ModelProviderError("sensitive-body")
                error.__cause__ = APIConnectionError(
                    request=httpx.Request("POST", "https://gateway.invalid/v1")
                )
                raise error
            return SimpleNamespace(status="COMPLETED", content="ok")

    agent = FlakyAgent()
    sleeps = []

    async def fake_sleep(seconds):
        sleeps.append(seconds)

    output, used = asyncio.run(
        complete(
            agent,
            "message",
            remaining=lambda: 10.0,
            retries=1,
            delay=0.5,
            sleep=fake_sleep,
        )
    )
    assert output.status == "COMPLETED" and used == 1
    assert agent.calls == 2 and sleeps == [0.5]


def test_complete_does_not_retry_non_transient_raised_error():
    from agno.exceptions import ModelProviderError

    from bybit_agent.agent.retry import complete

    class BrokenAgent:
        model = SimpleNamespace(requests=[])

        async def arun(self, message, stream=False):
            error = ModelProviderError("sensitive-body")
            error.__cause__ = ValueError("bad")
            raise error

    with pytest.raises(ModelProviderError) as error:
        asyncio.run(
            complete(BrokenAgent(), "message", remaining=lambda: 10.0, retries=2)
        )
    assert "sensitive" not in type(error.value).__name__


def test_complete_rejects_exhausted_remaining_budget():
    from bybit_agent.agent.retry import complete

    class NeverCalled:
        async def arun(self, message, stream=False):
            pytest.fail("provider must not be called without budget")

    with pytest.raises(TimeoutError):
        asyncio.run(
            complete(NeverCalled(), "message", remaining=lambda: 0.0, retries=2)
        )
