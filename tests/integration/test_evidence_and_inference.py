import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_analysis import proposal, setup_run
from test_forward import plan, save_signal
from test_forward import settings as forward_settings

from bybit_agent.agent.analysis import (
    AnalysisError,
    analyze_snapshot,
    scan_request,
    validate_proposal,
)
from bybit_agent.agent.tools import SnapshotTools
from bybit_agent.domain.trading import Quote
from bybit_agent.evaluation.experiment import DAY, register
from bybit_agent.evaluation.forward import experiment_report
from bybit_agent.evaluation.inference import inference
from bybit_agent.storage.backup import backup
from bybit_agent.storage.database import database, load_snapshot, save_snapshot

settings = forward_settings


def test_prefetch_checks_every_id_and_exact_entry(tmp_path):
    settings, sid = setup_run(tmp_path)
    path = settings.storage.database_path
    snap = load_snapshot(path, sid)
    snap.market_context = Quote(bid=100, ask=101, mark=100, observed_at=snap.cutoff)
    sid = save_snapshot(path, snap)
    tools = SnapshotTools(path, sid, 4)
    evidence = scan_request(snap, sid, tools)["evidence"]
    ids = [e["evidence_id"] for e in evidence.values()]
    output = SimpleNamespace(content=proposal("LONG", ids[:1]))
    with pytest.raises(AnalysisError, match="INCOMPLETE_EVIDENCE"):
        validate_proposal(output, tools, prefetched=True)
    output.content["evidence_ids"] = ids
    with pytest.raises(AnalysisError, match="ENTRY_QUOTE_MISMATCH"):
        validate_proposal(output, tools, prefetched=True)
    output.content["entry_reference"] = 101
    assert validate_proposal(output, tools, prefetched=True).action == "LONG"
    snap.market_context.observed_at -= timedelta(seconds=10)
    stale = save_snapshot(path, snap)
    with pytest.raises(AnalysisError, match="STALE_SNAPSHOT_QUOTE"):
        asyncio.run(analyze_snapshot(settings, stale, prefetch=True))


def test_future_account_rejected_and_tamper_detected(tmp_path):
    settings, sid = setup_run(tmp_path)
    path = settings.storage.database_path
    snap = load_snapshot(path, sid)
    snap.account_state = {"observed_at": datetime.now(UTC).isoformat()}
    with pytest.raises(ValueError, match="future"):
        save_snapshot(path, snap)
    with database(path) as con:
        con.execute("UPDATE market_snapshots SET payload=payload||' '")
    with pytest.raises(ValueError, match="checksum"):
        load_snapshot(path, sid)


def test_online_backup_never_overwrites(tmp_path):
    settings, sid = setup_run(tmp_path)
    path = settings.storage.database_path
    dst = tmp_path / "backups" / "agent.sqlite3"
    assert backup(path, dst)["status"] == "VERIFIED"
    assert load_snapshot(dst, sid) == load_snapshot(path, sid)
    for dest in (path, dst):
        with pytest.raises(ValueError, match="new file"):
            backup(path, dest)


def test_block_resampling_counts_days_not_correlated_pairs(settings):
    m = register(settings, plan(trials=2), now_ms=DAY)
    rows = [
        {"close_ms": i * DAY, "agent": Decimal(1 + i % 3), "ema": Decimal(-1)}
        for i in range(32)
    ]
    assert inference(rows[:2] * 1000, m)["status"] == "INSUFFICIENT_DAYS"
    res = inference(rows, m)
    assert res["status"] == "PASS" and res["per_test_alpha"] == 0.05 / 8
    assert res == inference(rows * 3, m)
    assert (
        inference([{**row, "agent": Decimal(-2)} for row in rows], m)["status"]
        == "INCONCLUSIVE"
    )


def test_forward_freezes_market_and_failures_do_not_imply_edge(settings, monkeypatch):
    m = register(settings, plan(), now_ms=DAY)
    start = m["start_ms"]
    save_signal(settings, start, "chosen")
    client = SimpleNamespace(
        load_markets=lambda: None,
        fetch_time=lambda: m["end_ms"],
        market=Mock(side_effect=AssertionError("live rules used")),
        fetch_ohlcv=lambda sym, tf, since, limit, params: [
            [since + i * 60000, 100, 105, 99, 102, 10] for i in range(limit)
        ],
    )
    result = experiment_report(settings, "test", refresh=True, client=client)
    assert result["holdout"]["paper_selected"]["net"] == 5
    assert result["holdout"]["slot_coverage"] == 1 / 96
    assert {
        "LOW_SLOT_COVERAGE",
        "INSUFFICIENT_TRADES",
        "NO_STATISTICAL_SUPPORT",
    } <= set(result["holdout"]["assessment"]["flags"])
    path = settings.storage.database_path
    with database(path) as con:
        row = con.execute(
            "SELECT payload FROM events WHERE kind='ranking_preview'"
        ).fetchone()
        data = json.loads(row[0])
        data["selected_at"] = datetime.fromtimestamp(start / 1000, UTC).isoformat()
        con.execute(
            "UPDATE events SET payload=? WHERE kind='ranking_preview'",
            (json.dumps(data),),
        )
    with pytest.raises(ValueError, match="precedes"):
        experiment_report(settings, "test", now_ms=m["end_ms"])


def test_comparison_budget_balances_across_repeated_reports(settings, monkeypatch):
    m = register(settings, plan(previous_model="previous"), now_ms=DAY)
    sid_a = save_signal(settings, m["start_ms"], "first")
    sid_b = save_signal(settings, m["forward_ms"], "second")
    calls = []

    async def shadow(cfg, sid, model):
        calls.append(sid)
        return {"status": "FAILED"}

    monkeypatch.setattr("bybit_agent.evaluation.forward.compare_snapshot", shadow)
    for _ in range(3):
        experiment_report(settings, "test", now_ms=m["end_ms"], compare=1)
    assert calls == [sid_a, sid_b]
