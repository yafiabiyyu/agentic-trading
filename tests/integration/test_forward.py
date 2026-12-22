import json
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from bybit_agent import cli, scheduler
from bybit_agent.agent.factory import SCAN_VERSION
from bybit_agent.config import Settings
from bybit_agent.domain.models import Candle, Frame, Snapshot, TrendContext
from bybit_agent.domain.trading import Decision, Instrument, Quote
from bybit_agent.evaluation.experiment import (
    BAR,
    Plan,
    load,
    phase,
    register,
    validate_cycle,
)
from bybit_agent.evaluation.forward import experiment_report, net_move
from bybit_agent.evaluation.quality import token_cost
from bybit_agent.storage.database import (
    database,
    finish_analysis_run,
    save_snapshot,
    start_analysis_run,
)
from bybit_agent.storage.operations import claim, finish_event, history

SYMBOL = "SUI/USDT:USDT"


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        storage={"database_path": tmp_path / "journal.sqlite3"},
        llm_provider="openai_like",
        llm_api_key="test-secret",
        llm_model_id="current",
        llm_base_url="https://gateway.invalid/v1",
        risk={"fee_bps": 0, "slippage_bps": 0},
    )


def plan(**kw):
    return Plan(
        name="test", holdout_days=1, forward_days=1, min_trades=1, mode="preview", **kw
    )


def test_register_cli_is_prospective_and_immutable(settings, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_settings", lambda *a, **kw: settings)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "bybit-agent",
            "experiment-init",
            "--name",
            "test",
            "--mode",
            "preview",
            "--holdout-days",
            "1",
            "--forward-days",
            "1",
            "--min-trades",
            "1",
        ],
    )
    cli.main()
    result = capsys.readouterr().out
    assert "test-secret" not in result and "gateway.invalid" not in result
    m = json.loads(result)
    assert load(settings, "test") == m
    assert m["registered_ms"] < m["start_ms"] <= m["registered_ms"] + BAR
    assert [
        phase(m, m[key])
        for key in ("registered_ms", "start_ms", "forward_ms", "end_ms")
    ] == ["PENDING", "HOLDOUT", "FORWARD", "FINISHED"]
    with pytest.raises(ValueError, match="already"):
        register(settings, plan())
    with pytest.raises(ValueError, match="mode"):
        validate_cycle(settings, m, False)
    with pytest.raises(ValueError, match="changed"):
        validate_cycle(settings.model_copy(update={"llm_temperature": 0.2}), m, True)
    settings.risk.fee_bps = D(10)
    with pytest.raises(ValueError, match="changed"):
        validate_cycle(settings, m, True)
    with pytest.raises(ValidationError):
        plan(previous_model="")


def test_bounded_loop_and_closing_window(settings, monkeypatch):
    m = register(settings, plan(), now_ms=0)
    times = iter([m["start_ms"] + 5000, m["end_ms"], m["end_ms"]])
    client = SimpleNamespace(fetch_time=lambda: next(times))
    monkeypatch.setattr(
        scheduler, "BybitReader", lambda s: SimpleNamespace(client=client)
    )
    monkeypatch.setattr(scheduler, "scan", lambda *_: [])
    monkeypatch.setattr(scheduler, "time", SimpleNamespace(sleep=lambda _: None))
    monkeypatch.setattr(
        scheduler, "DemoBroker", lambda *a, **k: pytest.fail("unexpected write")
    )
    output = []
    scheduler.schedule(
        settings,
        scanner=True,
        continuous=True,
        preview_ranking=True,
        experiment="test",
        emit=output.append,
    )
    assert output[-1]["status"] == "FINISHED"
    events = history(settings.storage.database_path)["events"]
    assert len(events) == 1 and events[0]["experiment"] == "test"
    assert events[0]["status"] == "WAIT"


def test_preview_manifest_cannot_resume_an_active_demo(settings, monkeypatch):
    register(settings, plan())
    settings.execution.demo_enabled = True
    monkeypatch.setattr(scheduler, "active", lambda path: {"symbol": SYMBOL})
    monkeypatch.setattr(
        scheduler, "DemoBroker", lambda *a, **k: pytest.fail("preview reached broker")
    )
    with pytest.raises(ValueError, match="mode"):
        scheduler.schedule(
            settings, scanner=True, demo=True, confirmed=True, experiment="test"
        )


def test_v4_upgrade_preserves_event_and_lock(settings):
    path = settings.storage.database_path
    assert claim(path, "entry", SYMBOL, 100 * BAR)
    with database(path) as con:
        for table in (
            "experiments",
            "experiment_results",
            "reflections",
            "position_samples",
        ):
            con.execute(f"DROP TABLE {table}")
        con.execute("PRAGMA user_version=4")
    assert history(path)["events"][0]["status"] == "RUNNING"
    register(settings, plan())
    assert not claim(path, "entry", SYMBOL, 100 * BAR)
    with database(path) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 5
        assert con.execute("SELECT count(*) FROM events").fetchone()[0] == 1


def save_signal(settings, close_ms, ident, *, winner=True, tag="test"):
    path = settings.storage.database_path
    when = datetime.fromtimestamp(close_ms / 1000, UTC)
    frame = Frame(
        candles=[
            Candle(timestamp_ms=0, open=99, high=102, low=97, close=100, volume=10)
        ],
        indicators={"ema_20": 99, "ema_200": 101, "rsi_14": 50, "atr_14": 1},
        trend=TrendContext(
            price_vs_ema200="below",
            distance_pct=-1,
            ema200_change_pct=0,
            price_ema_crosses=1,
        ),
    )
    snap = Snapshot(
        symbol=SYMBOL,
        instrument=Instrument(
            symbol=SYMBOL,
            contract_size=1,
            tick=".01",
            step=".01",
            minimum=".01",
            min_notional=1,
            maximum=100,
            max_leverage=100,
            min_leverage=1,
            leverage_step=1,
            tiers=[(10000, 100)],
        ),
        cutoff=when,
        collected_at=when + timedelta(seconds=1),
        frames={tf: frame for tf in ("15m", "1h", "4h")},
    )
    sid = save_snapshot(path, snap)
    decision = Decision(
        decision_id=ident,
        snapshot_id=sid,
        symbol=SYMBOL,
        created_at=when + timedelta(seconds=20),
        valid_until=when + timedelta(seconds=150),
        max_holding_until=when + timedelta(minutes=30),
        action="LONG",
        entry_reference=100,
        stop_loss=98,
        take_profit=104,
        max_holding_minutes=30,
        thesis_summary="Uji",
        invalidation_description="Batal",
        evidence_ids=["e"],
        model_id="current",
        prompt_version=SCAN_VERSION,
        analysis_only=True,
        schema_version=1,
    )
    start_analysis_run(path, ident, sid, {})
    finish_analysis_run(
        path,
        ident,
        "SUCCEEDED",
        {"status": "SUCCEEDED"},
        decision.model_dump(mode="json"),
    )
    assert claim(path, "preview", SYMBOL, close_ms)
    finish_event(
        path,
        "preview",
        SYMBOL,
        close_ms,
        {
            "symbol": SYMBOL,
            "decision_id": ident,
            "status": "SUCCEEDED",
            "experiment": tag,
        },
    )
    assert claim(path, "ranking_preview", "*", close_ms)
    finish_event(
        path,
        "ranking_preview",
        "*",
        close_ms,
        {
            "experiment": tag,
            "status": "SELECTED" if winner else "WAIT",
            "selected_at": (when + timedelta(seconds=65)).isoformat()
            if winner
            else None,
            "decision_id": ident if winner else None,
        },
    )
    return sid


def test_same_event_comparison_and_winner_after_selection(settings, monkeypatch):
    m = register(settings, plan(previous_model="previous"), now_ms=100 * BAR)
    start = m["start_ms"]
    sid = save_signal(settings, start, "chosen")
    save_signal(settings, start + BAR, "not-chosen", winner=False)
    save_signal(settings, start + 2 * BAR, "unrelated", tag="other")
    save_signal(settings, m["forward_ms"], "second")
    save_signal(settings, m["end_ms"] - BAR, "truncated")
    calls = []

    async def shadow(s, snapshot_id, model_id):
        calls.append((snapshot_id, model_id))
        return {
            "status": "SUCCEEDED",
            "snapshot_id": snapshot_id,
            "proposal": {"action": "SHORT"},
        }

    monkeypatch.setattr("bybit_agent.evaluation.forward.compare_snapshot", shadow)
    market = Instrument(
        symbol=SYMBOL,
        contract_size=1,
        tick=".01",
        step=".01",
        minimum=".01",
        min_notional=1,
        maximum=100,
        max_leverage=100,
        min_leverage=1,
        leverage_step=1,
        tiers=[(10000, 100)],
    )
    monkeypatch.setattr("bybit_agent.evaluation.replay.instrument", lambda *_: market)
    starts = []

    def fetch(sym, tf, since, limit, params):
        starts.append(since)
        return [[since + i * 60000, 100, 105, 99, 102, 10] for i in range(limit)]

    client = SimpleNamespace(
        load_markets=lambda: None,
        market=lambda s: None,
        fetch_time=lambda: m["end_ms"],
        fetch_ohlcv=fetch,
    )
    report = experiment_report(settings, "test", refresh=True, compare=1, client=client)
    assert calls == [(sid, "previous")]
    assert starts[0] == start + 120000
    assert max(starts) < m["end_ms"]
    h = report["holdout"]
    assert h["paper_selected"]["trades"] == 1
    assert h["paper_selected"]["net"] == 5
    assert h["paired_signals"]["paired_with_ema"] == 2
    assert h["paired_signals"]["agent_mean_pct"] == 2
    assert h["paired_signals"]["ema200_mean_pct"] == -2
    assert h["paired_signals"]["previous_mean_pct"] == -2
    assert h["assessment"]["status"] == "INCONCLUSIVE"
    assert report["forward"]["coverage_gaps"] == {
        "incomplete_horizon": 1,
        "holding_crosses_boundary": 1,
    }
    assert report["forward"]["paper_selected"]["trades"] == 1
    settings.risk.fee_bps = D(99)
    offline = experiment_report(settings, "test", now_ms=m["end_ms"])
    assert offline == report
    assert len(calls) == 1
    with database(settings.storage.database_path) as con:
        assert con.execute("SELECT count(*) FROM decisions").fetchone()[0] == 5
        assert con.execute("SELECT count(*) FROM execution_intents").fetchone()[0] == 0


def test_price_and_fee_accounting(settings):
    settings.risk.fee_bps = D(10)
    settings.paper.funding_bps_per_8h = D(2)
    assert net_move(settings, "WAIT", D(100), D(98), 480) == 0
    assert net_move(settings, "SHORT", D(100), D(98), 480) == D("1.822")
    assert net_move(settings, "LONG", D(100), D(98), 480) == D("-2.218")
    usage = [
        {"usage": {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200}},
        {},
    ]
    assert token_cost(usage, settings.pricing)["estimated_usd"] is None
    settings.pricing.input_usd_per_million = D(2)
    settings.pricing.output_usd_per_million = D(5)
    price = token_cost(usage, settings.pricing)
    assert price["estimated_usd"] == D("0.003") and not price["complete"]


def test_incomplete_provider_result_is_distinct_from_wait(settings):
    from bybit_agent.agent.analysis import provider_details
    from bybit_agent.evaluation.quality import decision_quality

    agent = SimpleNamespace(
        model=SimpleNamespace(requests=[{"finish_reason": "length"}])
    )
    run = {
        "status": "FAILED",
        "error_code": "INVALID_OUTPUT",
        **provider_details(agent),
    }
    quality = decision_quality([run], [], [], settings.pricing)
    assert quality["provider_failures"] == {"OUTPUT_TOKEN_LIMIT": 1}
    assert quality["valid_fraction"] == 0 and quality["wait_fraction"] is None


def test_frozen_market_tool_and_cutoff(settings):
    from bybit_agent.agent.analysis import scan_request
    from bybit_agent.agent.tools import SnapshotTools
    from bybit_agent.storage.database import load_snapshot

    sid = save_signal(settings, 100 * BAR, "test")
    path = settings.storage.database_path
    snap = load_snapshot(path, sid)
    snap.market_context = Quote(
        bid=99, ask=100, mark=100, observed_at=snap.cutoff, funding_rate="0.0004"
    )
    sid = save_snapshot(path, snap)
    tools = SnapshotTools(path, sid, 7)
    message = scan_request(snap, sid, tools)
    assert message["evidence"]["get_market_context"]["data"]["funding_rate"] == "0.0004"
    assert len(tools.calls) == 7
    assert "account" not in str(message)
    snap.market_context.observed_at += timedelta(seconds=1)
    with pytest.raises(ValidationError):
        Snapshot.model_validate(snap.model_dump())
