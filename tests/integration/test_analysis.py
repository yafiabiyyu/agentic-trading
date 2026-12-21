import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from openai import AsyncOpenAI
from pydantic import ValidationError

from bybit_agent.agent.analysis import (
    AnalysisError,
    analyze_snapshot,
    validate_proposal,
)
from bybit_agent.agent.factory import EvidenceFirstChat, build_agent
from bybit_agent.agent.facts import Measurements
from bybit_agent.agent.schemas import EntryDecision, PositionReview
from bybit_agent.agent.tools import SnapshotTools
from bybit_agent.config import Settings
from bybit_agent.domain.models import Candle, Frame, Snapshot, TrendContext
from bybit_agent.storage.database import database, load_snapshot, save_snapshot


def setup_run(tmp_path):
    settings = Settings(
        _env_file=None,
        llm_provider="omniroute",
        llm_base_url="http://localhost:20128/v1",
        llm_model_id="test/model",
        llm_api_key="test-secret-never-log",
        storage={"database_path": tmp_path / "demo.db"},
    )
    now = datetime.now(UTC)
    frame = Frame(
        candles=[
            Candle(timestamp_ms=0, open=100, high=102, low=99, close=101, volume=100)
        ],
        indicators={"ema_20": 100, "ema_200": 99, "rsi_14": 55, "atr_14": 2},
        trend=TrendContext(
            price_vs_ema200="above",
            distance_pct=2,
            ema200_change_pct=1,
            price_ema_crosses=0,
        ),
    )
    snapshot = Snapshot(
        symbol="BTC/USDT:USDT",
        cutoff=now - timedelta(seconds=2),
        collected_at=now - timedelta(seconds=1),
        frames={tf: frame for tf in ("15m", "1h", "4h")},
    )
    sid = save_snapshot(settings.storage.database_path, snapshot)
    return settings, sid


def proposal(action, evidence):
    return {
        "ema_checks": {
            f"{tf}_ema{length}": "above"
            for tf in ("m15", "h1", "h4")
            for length in (20, 200)
        },
        "action": action,
        "thesis_summary": "Analisis fixture berbasis tools.",
        "evidence_ids": evidence,
        "invalidation_description": "Struktur berubah.",
        "entry_reference": "100" if action != "WAIT" else None,
        "stop_loss": "95" if action == "LONG" else "105" if action == "SHORT" else None,
        "take_profit": "110"
        if action == "LONG"
        else "90"
        if action == "SHORT"
        else None,
        "max_holding_minutes": 120 if action != "WAIT" else None,
    }


def test_openai_like_uses_configured_gateway_for_entry_and_review(tmp_path):
    settings, sid = setup_run(tmp_path)
    tools = SnapshotTools(settings.storage.database_path, sid)
    for provider in ("omniroute", "openai_like", "openai_compatible"):
        settings.llm_provider = provider
        for review in (False, True):
            model = build_agent(settings, tools, review=review).model
            assert isinstance(model, EvidenceFirstChat)
            assert model.id == settings.llm_model_id
            assert model.base_url == settings.llm_base_url


@pytest.mark.parametrize("action", ["LONG", "SHORT", "WAIT"])
@pytest.mark.parametrize("native_schema", [False, True])
def test_actual_agno_tools_and_chat_protocol(tmp_path, action, native_schema):
    settings, sid = setup_run(tmp_path)
    settings.llm_structured_outputs = native_schema
    requests = []

    async def run():
        def handler(request):
            body = json.loads(request.content)
            requests.append(body)
            assert request.url.path == "/v1/chat/completions"
            registered = {item["function"]["name"] for item in body["tools"]}
            for item in body["tools"]:
                if item["function"]["name"] == "get_trend_context":
                    assert item["function"]["parameters"] == {
                        "type": "object",
                        "properties": {},
                        "required": [],
                        "additionalProperties": False,
                    }
            assert registered <= {
                "get_trend_context",
                "get_candles",
                "get_indicators",
                "get_account_state",
                "get_recent_decisions",
            }
            evidence = []
            for message in body["messages"]:
                if message["role"] == "tool":
                    evidence.append(json.loads(message["content"])["evidence_id"])
            if not evidence:
                assert body["tool_choice"] == "required"
                assert "response_format" not in body
                message = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": f"call_{index}",
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                        for index, (name, args) in enumerate(
                            [
                                (
                                    "get_trend_context",
                                    {"timeframe": "15m"} if action == "SHORT" else {},
                                ),
                                ("get_candles", {"timeframe": "15m", "limit": 1}),
                                ("get_indicators", {"timeframe": "15m"}),
                            ]
                        )
                    ],
                }
                reason = "tool_calls"
            else:
                assert body["response_format"]["type"] == (
                    "json_schema" if native_schema else "json_object"
                )
                message = {
                    "role": "assistant",
                    "content": json.dumps(proposal(action, evidence)),
                }
                reason = "stop"
            return httpx.Response(
                200,
                json={
                    "id": "chat-test",
                    "object": "chat.completion",
                    "created": 1700000000,
                    "model": "test/model",
                    "choices": [
                        {"index": 0, "message": message, "finish_reason": reason}
                    ],
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 50,
                        "total_tokens": 150,
                    },
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client = AsyncOpenAI(
                api_key="mock",
                base_url="https://gateway.invalid/v1",
                http_client=http,
                max_retries=0,
            )

            def factory(config, tools):
                model = EvidenceFirstChat(
                    id="test/model",
                    async_client=client,
                    supports_native_structured_outputs=native_schema,
                    snapshot_tools=tools,
                )
                return build_agent(config, tools, model=model)

            return await analyze_snapshot(settings, sid, agent_factory=factory)

    result = asyncio.run(run())
    assert result["decision"]["action"] == action
    assert result["analysis_only"]
    assert result["tool_calls"] == 3
    assert len(requests) == 2
    assert result["verified_facts"]["ema_checks"]["m15_ema20"] == "above"
    assert "di atas EMA20" in result["decision"]["thesis_summary"]
    with database(settings.storage.database_path) as con:
        assert con.execute("SELECT count(*) FROM decisions").fetchone()[0] == 1
        status, audit = con.execute(
            "SELECT status,payload FROM analysis_runs"
        ).fetchone()
        assert status == "SUCCEEDED"
        assert "test-secret-never-log" not in audit
        assert len(json.loads(audit)["tool_calls"]) == 3
        first_request = json.loads(audit)["provider_requests"][0]
        assert first_request.get("trend_args_normalized", False) == (action == "SHORT")


def test_watch_entry_rechecks_snapshot_and_never_submits(tmp_path, monkeypatch):
    from bybit_agent import scheduler, watch
    from bybit_agent.storage.operations import history

    settings, sid = setup_run(tmp_path)
    settings.execution.demo_enabled = True
    snap = load_snapshot(settings.storage.database_path, sid)
    symbol = snap.symbol
    book = watch.Watchlist(settings, True, lambda _: None)
    book.select(
        [{"symbol": symbol}], SimpleNamespace(market=lambda s: {"id": "BTCUSDT"})
    )
    book.pending[symbol] = (scheduler.PERIOD, 0)
    reader = SimpleNamespace(
        client=SimpleNamespace(read_retries=1), market=lambda: None
    )
    monkeypatch.setattr(scheduler, "BybitReader", lambda *a, **kw: reader)
    monkeypatch.setattr(scheduler, "collect_snapshot", lambda *args: snap)
    monkeypatch.setattr(
        scheduler, "DemoBroker", lambda *a, **kw: pytest.fail("Unexpected broker")
    )

    def factory(config, tools):
        async def arun(message, stream):
            evidence = [
                tools.get_trend_context()["evidence_id"],
                tools.get_candles("15m", 1)["evidence_id"],
                tools.get_indicators("15m")["evidence_id"],
            ]
            return SimpleNamespace(content=proposal("LONG", evidence))

        return SimpleNamespace(arun=arun)

    async def run():
        completed = asyncio.Event()
        book.emit = lambda event: completed.set()
        task = asyncio.create_task(watch.analyze_closes(book))
        await asyncio.wait_for(completed.wait(), 3)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    monkeypatch.setattr(
        scheduler,
        "analyze_snapshot",
        lambda s, key: analyze_snapshot(s, key, agent_factory=factory),
    )
    asyncio.run(run())
    event = history(settings.storage.database_path, symbol)["events"][0]
    assert event["mode"] == "watch" and event["action"] == "LONG"
    assert event["read_retries"] == 1 and event["status"] == "SUCCEEDED"
    with database(settings.storage.database_path) as con:
        assert con.execute("SELECT count(*) FROM execution_intents").fetchone()[0] == 0
        assert con.execute("SELECT count(*) FROM decisions").fetchone()[0] == 1


@pytest.mark.parametrize(
    "failure", ["bad_evidence", "invalid_plan", "no_tools", "timeout", "provider_error"]
)
def test_failure_never_publishes_decision(tmp_path, failure):
    settings, sid = setup_run(tmp_path)
    if failure == "timeout":
        settings.analysis.timeout_seconds = 1

    def factory(config, tools):
        async def arun(message, stream=False):
            if failure == "timeout":
                await asyncio.sleep(10)
            if failure == "provider_error":
                raise RuntimeError("sensitive-key-raw-response")
            evidence = []
            if failure != "no_tools":
                evidence = [
                    tools.get_trend_context()["evidence_id"],
                    tools.get_candles("15m", 1)["evidence_id"],
                    tools.get_indicators("15m")["evidence_id"],
                ]
            data = proposal("LONG", evidence or ["invented"])
            if failure == "bad_evidence":
                data["evidence_ids"] = ["invented"]
            if failure == "invalid_plan":
                data["stop_loss"] = "110"
            return SimpleNamespace(content=data)

        return SimpleNamespace(arun=arun)

    with pytest.raises(AnalysisError) as error:
        asyncio.run(analyze_snapshot(settings, sid, agent_factory=factory))
    assert "sensitive-key" not in str(error.value)
    with database(settings.storage.database_path) as con:
        assert con.execute("SELECT count(*) FROM decisions").fetchone()[0] == 0
        status, payload = con.execute(
            "SELECT status, payload FROM analysis_runs"
        ).fetchone()
        assert status in ("FAILED", "TIMEOUT")
        assert "sensitive-key" not in payload


def test_cancelled_analysis_finishes_audit_without_publishing(tmp_path):
    settings, sid = setup_run(tmp_path)

    async def cancelled(message, stream=False):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(
            analyze_snapshot(
                settings, sid, agent_factory=lambda *_: SimpleNamespace(arun=cancelled)
            )
        )
    with database(settings.storage.database_path) as con:
        status, payload = con.execute(
            "SELECT status, payload FROM analysis_runs"
        ).fetchone()
        assert status == "FAILED"
        assert json.loads(payload)["error_code"] == "INTERRUPTED"
        assert not con.execute("SELECT 1 FROM decisions").fetchone()


def test_stale_snapshot_and_bad_endpoint(tmp_path):
    settings, sid = setup_run(tmp_path)
    settings.analysis.plan_ttl_seconds = 1
    with pytest.raises(AnalysisError, match="stale"):
        asyncio.run(analyze_snapshot(settings, sid))
    for endpoint in (
        "https://user:secret@example.com/v1",
        "https://example.com/v1?key=secret",
        "https://example.com/v1/chat/completions",
    ):
        with pytest.raises(ValidationError):
            Settings(_env_file=None, llm_base_url=endpoint)


def test_provider_error_output_records_only_safe_diagnostics(tmp_path):
    settings, sid = setup_run(tmp_path)

    def factory(config, tools):
        async def arun(message, stream=False):
            return SimpleNamespace(
                status="ERROR",
                content="sensitive-key-raw-response: Provider returned error (HTTP 400)",
            )

        return SimpleNamespace(arun=arun)

    with pytest.raises(AnalysisError, match="provider_http=400") as error:
        asyncio.run(analyze_snapshot(settings, sid, agent_factory=factory))
    assert "sensitive-key" not in str(error.value)
    with database(settings.storage.database_path) as con:
        assert con.execute("SELECT count(*) FROM decisions").fetchone()[0] == 0
        payload = con.execute("SELECT payload FROM analysis_runs").fetchone()[0]
        assert "sensitive-key" not in payload
        audit = json.loads(payload)
        assert audit["provider_status"] == "ERROR"
        assert audit["provider_http_codes"] == [400]
        assert audit["error_code"] == "PROVIDER_RUN_INCOMPLETE"
        assert len(audit["attempts"]) == 1


def test_wait_has_no_plan():
    data = proposal("WAIT", ["evidence"])
    assert EntryDecision.model_validate(data).action == "WAIT"
    data["entry_reference"] = "100"
    with pytest.raises(ValidationError):
        EntryDecision.model_validate(data)


@pytest.mark.parametrize(
    "first_failure", ["schema", "evidence", "numeric_invalidation"]
)
def test_one_correction_uses_same_evidence(tmp_path, first_failure):
    settings, sid = setup_run(tmp_path)
    attempts = []

    def factory(config, tools):
        async def arun(message, stream=False):
            attempts.append(json.loads(message))
            if len(attempts) == 1:
                ids, _ = read_required(tools)
                if first_failure == "schema":
                    return SimpleNamespace(content=tools.calls[0]["result"])
                if first_failure == "evidence":
                    return SimpleNamespace(content=proposal("LONG", ["invented"]))
                data = proposal("LONG", ids)
                data["invalidation_description"] = "Harga menembus EMA20 di 100."
                return SimpleNamespace(content=data)
            correction = attempts[-1]
            assert correction["snapshot_id"] == sid
            assert len(correction["frozen_tool_results"]) == 3
            if first_failure == "numeric_invalidation":
                issue = correction["validation_issues"][0]
                assert issue["field"] == "invalidation_description"
            return SimpleNamespace(
                content=proposal("LONG", correction["allowed_evidence_ids"])
            )

        return SimpleNamespace(arun=arun)

    result = asyncio.run(analyze_snapshot(settings, sid, agent_factory=factory))
    assert result["decision"]["action"] == "LONG"
    assert len(attempts) == 2
    assert result["tool_calls"] == 3
    with database(settings.storage.database_path) as con:
        audit = json.loads(
            con.execute("SELECT payload FROM analysis_runs").fetchone()[0]
        )
        assert [a["status"] for a in audit["attempts"]] == ["INVALID", "VALID"]


@pytest.mark.parametrize(
    ("close", "ema", "expected"),
    [
        ("101", "101.00001", "di bawah EMA20 (101.00001)"),
        ("101", "100.99999", "di atas EMA20 (100.99999)"),
        ("101.001", "101.001", "sama dengan EMA20 (101.001)"),
        ("0.0003", "0.0001", "di atas EMA20 (0.0001)"),
    ],
)
def test_display_rounding_preserves_comparison(close, ema, expected):
    row = Measurements(close=close, ema20=ema, ema200=ema, rsi14=50, atr14=1)
    assert expected in row.describe()


def zec_snapshot(tmp_path):
    settings, sid = setup_run(tmp_path)
    path = settings.storage.database_path
    snapshot = load_snapshot(path, sid)
    snapshot.symbol = "ZEC/USDT:USDT"
    frame = snapshot.frames["15m"]
    frame.candles = [
        Candle(
            timestamp_ms=0, open="661", high="662", low="660", close="660.36", volume=10
        )
    ]
    frame.indicators.update(ema_20=661.0698840189426, ema_200=667.0639089003862)
    frame.trend.price_vs_ema200 = "below"
    snapshot.frames["1h"].indicators.update(ema_20=101.0)
    snapshot.frames["4h"].indicators.update(ema_20=101.00001)
    return settings, save_snapshot(path, snapshot)


def read_required(tools):
    trend = tools.get_trend_context()
    candles = tools.get_candles("15m", 1)
    indicators = tools.get_indicators("15m")
    return [x["evidence_id"] for x in (trend, candles, indicators)], trend["data"][
        "ema_checks"
    ]


@pytest.mark.parametrize("repair", [True, False])
def test_ema_mismatch_requires_reassessment_before_publication(tmp_path, repair):
    settings, sid = zec_snapshot(tmp_path)
    path = settings.storage.database_path
    attempts = []

    def factory(config, tools):
        async def arun(message, stream=False):
            msg = json.loads(message)
            attempts.append(msg)
            if len(attempts) == 1:
                ids, checks = read_required(tools)
                assert checks == {
                    "m15_ema20": "below",
                    "m15_ema200": "below",
                    "h1_ema20": "at",
                    "h1_ema200": "above",
                    "h4_ema20": "below",
                    "h4_ema200": "above",
                }
            else:
                assert msg["validation_issues"] == [{"type": "EMA_COMPARISON_MISMATCH"}]
                assert msg["snapshot_id"] == sid
                ids = msg["allowed_evidence_ids"]
                checks = msg["expected_ema_checks"]
            if not repair or len(attempts) == 1:
                checks["m15_ema20"] = "above"
            data = proposal("WAIT" if repair and len(attempts) > 1 else "LONG", ids)
            data["ema_checks"] = checks
            return SimpleNamespace(content=data)

        return SimpleNamespace(arun=arun)

    if repair:
        result = asyncio.run(analyze_snapshot(settings, sid, agent_factory=factory))
        assert result["decision"]["action"] == "WAIT"
        assert (
            "660.36 di bawah EMA20 (661.07) dan di bawah EMA200 (667.06)"
            in result["decision"]["thesis_summary"]
        )
    else:
        with pytest.raises(AnalysisError, match="EMA_COMPARISON_MISMATCH"):
            asyncio.run(analyze_snapshot(settings, sid, agent_factory=factory))
    assert len(attempts) == 2
    with database(path) as con:
        assert con.execute("SELECT count(*) FROM decisions").fetchone()[0] == int(
            repair
        )
        audit = json.loads(
            con.execute("SELECT payload FROM analysis_runs").fetchone()[0]
        )
        assert audit["verified_facts"]["ema_checks"]["m15_ema20"] == "below"
        assert audit["attempts"][0]["status"] == "INVALID"


@pytest.mark.parametrize(
    ("field", "text"),
    [
        (
            "thesis_summary",
            "Harga 660.36 masih di bawah EMA200 namun di atas EMA20 (661.07 tipis).",
        ),
        ("invalidation_description", "Harga 660,36 > 661,07."),
        ("thesis_summary", "Harga berada di atas EMA jangka pendek."),
        ("thesis_summary", "RSI menguat ke 99."),
    ],
)
def test_prose_cannot_override_measurements(tmp_path, field, text):
    settings, sid = zec_snapshot(tmp_path)
    tools = SnapshotTools(settings.storage.database_path, sid)
    ids, checks = read_required(tools)
    data = proposal("WAIT", ids)
    data["ema_checks"] = checks
    data[field] = text
    with pytest.raises(ValidationError, match="qualitative"):
        validate_proposal(SimpleNamespace(content=data), tools)


def test_close_requires_verified_trend_and_matching_timeframe(tmp_path):
    settings, sid = zec_snapshot(tmp_path)
    tools = SnapshotTools(settings.storage.database_path, sid)
    ids, checks = read_required(tools)
    review = {
        "action": "CLOSE",
        "thesis_status": "INVALID",
        "reason_summary": "Struktur berubah.",
        "evidence_ids": ids[1:],
        "ema_checks": checks,
    }
    with pytest.raises(AnalysisError, match="MISSING_TREND_EVIDENCE"):
        validate_proposal(SimpleNamespace(content=review), tools, PositionReview)
    review["evidence_ids"] = ids
    checks["h4_ema20"] = "at"
    with pytest.raises(AnalysisError, match="EMA_COMPARISON_MISMATCH"):
        validate_proposal(SimpleNamespace(content=review), tools, PositionReview)
