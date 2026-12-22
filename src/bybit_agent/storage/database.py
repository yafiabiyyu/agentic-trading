"""Versioned SQLite storage: mutable candle cache and immutable snapshots."""

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path

from bybit_agent.domain.models import Candle, Snapshot


@contextmanager
def database(path: Path):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=15)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1, 2, 3, 4, 5):
            raise ValueError("Unsupported database schema version")
        if version == 0:
            connection.execute(
                "CREATE TABLE market_snapshots (id TEXT PRIMARY KEY, cutoff TEXT NOT NULL, payload TEXT NOT NULL)"
            )
        if version < 2:
            connection.execute("""CREATE TABLE candles (
                exchange TEXT NOT NULL, symbol TEXT NOT NULL, timeframe TEXT NOT NULL,
                timestamp_ms INTEGER NOT NULL, open TEXT NOT NULL, high TEXT NOT NULL,
                low TEXT NOT NULL, close TEXT NOT NULL, volume TEXT NOT NULL,
                observed_at TEXT NOT NULL,
                PRIMARY KEY(exchange, symbol, timeframe, timestamp_ms))""")
            connection.execute("""CREATE TABLE decisions (
                id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL, symbol TEXT NOT NULL,
                available_at TEXT NOT NULL, payload TEXT NOT NULL)""")
            connection.execute(
                "CREATE INDEX decisions_lookup ON decisions(symbol, available_at)"
            )
            for (payload,) in connection.execute(
                "SELECT payload FROM market_snapshots"
            ).fetchall():
                data = json.loads(payload)
                for timeframe, frame in data["frames"].items():
                    _upsert_candles(
                        connection,
                        data.get("exchange", "bybit"),
                        data["symbol"],
                        timeframe,
                        [Candle.model_validate(c) for c in frame["candles"]],
                        datetime.fromisoformat(data["collected_at"])
                        .astimezone(UTC)
                        .isoformat(),
                    )
            connection.execute("PRAGMA user_version = 2")
        if version < 3:
            connection.execute("""CREATE TABLE analysis_runs (
                id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL,
                status TEXT NOT NULL, payload TEXT NOT NULL)""")
            connection.execute("PRAGMA user_version = 3")
        if version < 4:
            from bybit_agent.storage.operations import migrate

            migrate(connection)
            connection.execute("PRAGMA user_version = 4")
        if version < 5:
            connection.execute("""CREATE TABLE experiments (
                name TEXT PRIMARY KEY, payload TEXT NOT NULL)""")
            connection.execute("""CREATE TABLE experiment_results (
                name TEXT NOT NULL, decision_id TEXT NOT NULL, payload TEXT NOT NULL,
                PRIMARY KEY(name,decision_id))""")
            connection.execute("""CREATE TABLE reflections (
                intent_id TEXT PRIMARY KEY, payload TEXT NOT NULL)""")
            connection.execute("""CREATE TABLE position_samples (
                intent_id TEXT, at TEXT, mark TEXT, equity TEXT,
                PRIMARY KEY(intent_id,at))""")
            connection.execute("PRAGMA user_version = 5")
        yield connection


def _upsert_candles(connection, exchange, symbol, timeframe, candles, observed_at):
    connection.executemany(
        """INSERT INTO candles VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(exchange, symbol, timeframe, timestamp_ms) DO UPDATE SET
        open=excluded.open, high=excluded.high, low=excluded.low,
        close=excluded.close, volume=excluded.volume, observed_at=excluded.observed_at
        WHERE excluded.observed_at >= candles.observed_at""",
        [
            (
                exchange,
                symbol,
                timeframe,
                c.timestamp_ms,
                str(c.open),
                str(c.high),
                str(c.low),
                str(c.close),
                str(c.volume),
                observed_at,
            )
            for c in candles
        ],
    )


def save_snapshot(path: Path, snapshot: Snapshot) -> str:
    from bybit_agent.market.snapshots import INTERVALS

    if snapshot.account_state and (
        not snapshot.account_state.get("observed_at")
        or datetime.fromisoformat(snapshot.account_state["observed_at"])
        > snapshot.cutoff
    ):
        raise ValueError("Snapshot contains future or undated account")
    if (
        snapshot.market_context
        and snapshot.market_context.observed_at > snapshot.cutoff
    ):
        raise ValueError("Snapshot contains future quote")
    for timeframe, frame in snapshot.frames.items():
        if timeframe not in INTERVALS:
            raise ValueError("Unsupported snapshot timeframe")
        if any(
            c.timestamp_ms + INTERVALS[timeframe]
            > int(snapshot.cutoff.timestamp() * 1000)
            for c in frame.candles
        ):
            raise ValueError("Snapshot contains forming/future candle")
    payload = snapshot.model_dump_json()
    digest = hashlib.sha256(payload.encode()).hexdigest()
    with database(path) as connection:
        connection.execute(
            "INSERT OR IGNORE INTO market_snapshots VALUES (?, ?, ?)",
            (digest, snapshot.cutoff.astimezone(UTC).isoformat(), payload),
        )
        for timeframe, frame in snapshot.frames.items():
            _upsert_candles(
                connection,
                snapshot.exchange,
                snapshot.symbol,
                timeframe,
                frame.candles,
                snapshot.collected_at.astimezone(UTC).isoformat(),
            )
    return digest


def load_snapshot(path: Path, snapshot_id: str) -> Snapshot:
    with database(path) as connection:
        row = connection.execute(
            "SELECT payload FROM market_snapshots WHERE id = ?", (snapshot_id,)
        ).fetchone()
    if row is None:
        raise ValueError("Snapshot not found")
    payload = json.loads(row[0])
    if payload.get("schema_version", 1) not in (2, 3):
        raise ValueError("Legacy snapshot requires recollection before tool use")
    if hashlib.sha256(row[0].encode()).hexdigest() != snapshot_id:
        raise ValueError("Snapshot checksum mismatch")
    snap = Snapshot.model_validate(payload)
    if snap.account_state and (
        not snap.account_state.get("observed_at")
        or datetime.fromisoformat(snap.account_state["observed_at"]) > snap.cutoff
    ):
        raise ValueError("Recollect snapshot with account observed before cutoff")
    return snap


def load_candles(
    path: Path,
    exchange: str,
    symbol: str,
    timeframe: str,
    cutoff_ms: int,
    limit: int = 500,
) -> list[Candle]:
    from bybit_agent.market.snapshots import INTERVALS

    if timeframe not in INTERVALS or not 1 <= limit <= 500:
        raise ValueError("Unsupported candle query")
    with database(path) as connection:
        rows = connection.execute(
            """SELECT timestamp_ms, open, high, low, close, volume
            FROM candles WHERE exchange=? AND symbol=? AND timeframe=? AND timestamp_ms <= ?
            ORDER BY timestamp_ms DESC LIMIT ?""",
            (exchange, symbol, timeframe, cutoff_ms - INTERVALS[timeframe], limit),
        ).fetchall()
    names = ("timestamp_ms", "open", "high", "low", "close", "volume")
    return [
        Candle.model_validate(dict(zip(names, row, strict=True)))
        for row in reversed(rows)
    ]


def save_decision(
    path: Path,
    decision_id: str,
    snapshot_id: str,
    payload: dict,
    available_at: datetime,
) -> None:
    """Journal a decision summary with explicit availability time."""
    if available_at.utcoffset() is None:
        raise ValueError("Decision availability must be timezone-aware")
    snapshot = load_snapshot(path, snapshot_id)
    if available_at < snapshot.collected_at:
        raise ValueError("Decision cannot precede snapshot collection")
    with database(path) as connection:
        connection.execute(
            "INSERT INTO decisions VALUES (?, ?, ?, ?, ?)",
            (
                decision_id,
                snapshot_id,
                snapshot.symbol,
                available_at.astimezone(UTC).isoformat(),
                json.dumps(payload, allow_nan=False),
            ),
        )


def recent_decisions(
    path: Path, symbol: str, as_of: datetime, limit: int
) -> list[dict]:
    if as_of.utcoffset() is None or not 1 <= limit <= 20:
        raise ValueError("Invalid decision history query")
    with database(path) as connection:
        rows = connection.execute(
            """SELECT id, snapshot_id, available_at, payload FROM decisions
            WHERE symbol=? AND available_at<=? ORDER BY available_at DESC, id DESC LIMIT ?""",
            (symbol, as_of.astimezone(UTC).isoformat(), limit),
        ).fetchall()
    return [
        {
            "decision_id": row[0],
            "snapshot_id": row[1],
            "available_at": row[2],
            "summary": json.loads(row[3]),
        }
        for row in rows
    ]


def start_analysis_run(
    path: Path, run_id: str, snapshot_id: str, payload: dict
) -> None:
    with database(path) as connection:
        connection.execute(
            "INSERT INTO analysis_runs VALUES (?, ?, ?, ?)",
            (run_id, snapshot_id, "RUNNING", json.dumps(payload, allow_nan=False)),
        )


def finish_analysis_run(
    path: Path, run_id: str, status: str, payload: dict, decision: dict | None = None
) -> None:
    """Atomically finalize the audit and publish only a valid completed decision."""
    with database(path) as connection:
        row = connection.execute(
            "SELECT snapshot_id, status FROM analysis_runs WHERE id=?", (run_id,)
        ).fetchone()
        if row is None or row[1] != "RUNNING":
            raise ValueError("Analysis run missing or already finalized")
        if decision is not None:
            if status != "SUCCEEDED":
                raise ValueError("Failed runs cannot publish decisions")
            connection.execute(
                "INSERT INTO decisions VALUES (?, ?, ?, ?, ?)",
                (
                    decision["decision_id"],
                    row[0],
                    decision["symbol"],
                    decision["created_at"],
                    json.dumps(decision, allow_nan=False),
                ),
            )
        connection.execute(
            "UPDATE analysis_runs SET status=?, payload=? WHERE id=?",
            (status, json.dumps(payload, allow_nan=False), run_id),
        )
