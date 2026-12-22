import json
import sqlite3
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from bybit_agent.agent.tools import SnapshotTools, tool_output_schemas
from bybit_agent.domain.models import Snapshot
from bybit_agent.market.snapshots import INTERVALS, closed_frame, collect_snapshot
from bybit_agent.storage.database import (
    database,
    load_candles,
    load_snapshot,
    save_decision,
    save_snapshot,
)


def candle_rows(cutoff_ms, interval):
    start = cutoff_ms // interval * interval - 500 * interval
    return [
        [start + i * interval, 100 + i, 102 + i, 99 + i, 101 + i, 1000]
        for i in range(501)
    ]


def snapshot_at(cutoff=None):
    cutoff = cutoff or datetime(2026, 1, 10, tzinfo=UTC)
    ms = int(cutoff.timestamp() * 1000)
    return Snapshot(
        symbol="BTC/USDT:USDT",
        cutoff=cutoff,
        collected_at=cutoff + timedelta(seconds=1),
        frames={
            tf: closed_frame(candle_rows(ms, interval), tf, ms)
            for tf, interval in INTERVALS.items()
        },
    )


def test_upsert_and_immutable_snapshot(tmp_path):
    path = tmp_path / "demo.db"
    original = snapshot_at()
    first = save_snapshot(path, original)
    save_snapshot(path, original)
    revised = original.model_copy(deep=True)
    revised.collected_at += timedelta(seconds=1)
    revised.frames["15m"].candles[-1].volume += 1
    save_snapshot(path, revised)
    # Re-saving older data must not overwrite a newer correction.
    save_snapshot(path, original)
    with database(path) as con:
        assert con.execute("SELECT count(*) FROM candles").fetchone()[0] == 1500
        assert con.execute("SELECT count(*) FROM market_snapshots").fetchone()[0] == 2
    assert load_snapshot(path, first) == original
    cached = load_candles(
        path, "bybit", original.symbol, "15m", int(original.cutoff.timestamp() * 1000)
    )
    assert cached[-1].volume == 1001
    assert (
        load_candles(
            path,
            "bybit",
            "ETH/USDT:USDT",
            "15m",
            int(original.cutoff.timestamp() * 1000),
        )
        == []
    )


def test_schema_one_migration_preserves_payload(tmp_path):
    path = tmp_path / "legacy.db"
    payload = snapshot_at().model_dump(mode="json")
    payload["schema_version"] = 1
    for frame in payload["frames"].values():
        del frame["trend"]
    text = json.dumps(payload)
    with sqlite3.connect(path) as con:
        con.execute(
            "CREATE TABLE market_snapshots (id TEXT PRIMARY KEY, cutoff TEXT NOT NULL, payload TEXT NOT NULL)"
        )
        con.execute(
            "INSERT INTO market_snapshots VALUES (?, ?, ?)",
            ("old", payload["cutoff"], text),
        )
        con.execute("PRAGMA user_version=1")
    with database(path) as con:
        assert con.execute("PRAGMA user_version").fetchone()[0] == 5
        assert con.execute("SELECT payload FROM market_snapshots").fetchone()[0] == text
        assert con.execute("SELECT count(*) FROM candles").fetchone()[0] == 1500
    with pytest.raises(ValueError, match="Legacy"):
        load_snapshot(path, "old")


def test_incremental_fetch_uses_overlap(tmp_path):
    path = tmp_path / "demo.db"
    original = snapshot_at()
    save_snapshot(path, original)
    cutoff = int(original.cutoff.timestamp() * 1000)
    calls = []

    def fetch(symbol, timeframe, since, limit):
        calls.append((timeframe, since, limit))
        return [r for r in candle_rows(cutoff, INTERVALS[timeframe]) if r[0] >= since]

    reader = SimpleNamespace(
        symbol=original.symbol,
        client=SimpleNamespace(fetch_time=lambda: cutoff, fetch_ohlcv=fetch),
    )
    collected = collect_snapshot(reader, path)
    assert collected.frames == original.frames
    for tf, since, limit in calls:
        assert since == cutoff - 3 * INTERVALS[tf]
        assert limit == 501


def test_tools_frozen_bounded_and_no_future_history(tmp_path):
    path = tmp_path / "demo.db"
    current = snapshot_at()
    prior = snapshot_at(current.cutoff - timedelta(days=1))
    prior_id = save_snapshot(path, prior)
    save_decision(path, "past", prior_id, {"action": "WAIT"}, prior.collected_at)
    save_decision(
        path,
        "future",
        prior_id,
        {"action": "LONG"},
        current.cutoff + timedelta(seconds=2),
    )
    other = prior.model_copy(update={"symbol": "ETH/USDT:USDT"})
    other_id = save_snapshot(path, other)
    save_decision(
        path, "other-symbol", other_id, {"action": "SHORT"}, prior.collected_at
    )
    current_id = save_snapshot(path, current)
    tools = SnapshotTools(path, current_id)
    assert len(tools.as_agno_tools()) == 5
    first = tools.get_candles("15m", 5)
    assert len(first["data"]["candles"]) == 5
    assert first["snapshot_id"] == current_id
    assert first["cutoff"] == tools.get_indicators("1h")["cutoff"]
    assert tools.get_account_state()["data"]["status"] == "not_collected"
    history = tools.get_recent_decisions()["data"]["decisions"]
    assert [d["decision_id"] for d in history] == ["past"]
    # A new database record and changed returned object cannot alter bound tools.
    save_decision(path, "late-insert", prior_id, {"action": "WAIT"}, prior.collected_at)
    first["data"]["candles"].clear()
    assert len(tools.get_candles("15m", 5)["data"]["candles"]) == 5
    assert tools.get_recent_decisions()["data"]["decisions"] == history
    revised = current.model_copy(deep=True)
    revised.collected_at += timedelta(seconds=2)
    revised.frames["15m"].candles[-1].volume += 10
    save_snapshot(path, revised)
    assert tools.get_candles("15m", 1)["data"]["candles"][-1]["volume"] == "1000"
    assert (
        tools.get_indicators("15m")["evidence_id"]
        == tools.get_indicators("15m")["evidence_id"]
    )
    for args in [("1m", 5), ("15m", 0), ("15m", 101), ("15m", "5"), ("15m", True)]:
        with pytest.raises(ValidationError):
            tools.get_candles(*args)
    with pytest.raises(ValidationError):
        tools.get_recent_decisions(21)
    with pytest.raises(ValidationError):
        tools.get_candles("15m", symbol="ETH/USDT:USDT")
    assert set(tool_output_schemas()) == {
        tool.__name__ for tool in tools.as_agno_tools()
    }


def test_account_state_and_forming_rejection(tmp_path):
    path = tmp_path / "demo.db"
    snapshot = snapshot_at()
    snapshot.account_state = {
        "read_only": True,
        "active_positions": 0,
        "observed_at": snapshot.cutoff.isoformat(),
    }
    sid = save_snapshot(path, snapshot)
    assert (
        SnapshotTools(path, sid).get_account_state()["data"]["state"]
        == snapshot.account_state
    )
    snapshot.frames["15m"].candles[-1].timestamp_ms += INTERVALS["15m"]
    with pytest.raises(ValueError, match="forming"):
        save_snapshot(path, snapshot)
