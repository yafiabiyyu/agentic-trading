"""Register prospective, immutable experiment windows before observing decisions."""

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import Field

from bybit_agent.agent.analysis import PREFETCH_CALLS
from bybit_agent.agent.factory import (
    RANKING_VERSION,
    REVIEW_VERSION,
    SCAN_VERSION,
    prompt_text,
    validate_llm_settings,
)
from bybit_agent.config import Model
from bybit_agent.storage.database import database
from bybit_agent.storage.operations import encode

DAY = 86_400_000
BAR = 900_000


class Plan(Model):
    name: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    mode: Literal["preview", "demo"]
    holdout_days: int = Field(ge=1, le=365)
    forward_days: int = Field(ge=1, le=365)
    min_trades: int = Field(ge=1, le=1_000_000)
    previous_model: str | None = Field(default=None, min_length=1, max_length=200)
    horizon_minutes: int = Field(default=60, ge=1, le=1440)
    trials: int = Field(default=1, ge=1, le=20)
    min_effect_bps: float = Field(default=0, ge=0, le=1000)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(settings):
    # Pin code and dependencies as well as effective parameters. Never store a URL or a key.
    root = Path(__file__).resolve().parents[1]
    lock = root.parents[1] / "uv.lock"
    source = hashlib.sha256()
    for file in sorted(root.rglob("*.py")):
        source.update(file.relative_to(root).as_posix().encode())
        source.update(file.read_bytes().replace(b"\r\n", b"\n"))
    return {
        "implementation": source.hexdigest(),
        "lock": digest(lock.read_bytes()) if lock.exists() else None,
        "prompts": {
            v: digest(prompt_text(v).encode())
            for v in (SCAN_VERSION, RANKING_VERSION, REVIEW_VERSION)
        },
        "model": settings.llm_model_id,
        "provider": settings.llm_provider,
        "endpoint_hash": digest((settings.llm_base_url or "").encode()),
        "structured": settings.llm_structured_outputs,
        "generation": settings.generation_options(),
        "settings": settings.model_dump(
            mode="json",
            include={"analysis", "risk", "paper", "schedule", "pricing", "execution"},
            exclude={"execution": {"demo_enabled"}},
        ),
    }


def register(settings, plan: Plan, now_ms=None):
    validate_llm_settings(settings)
    if not settings.schedule.prefetch_evidence:
        raise ValueError("Experiments require frozen scan evidence")
    if settings.analysis.max_tool_calls < PREFETCH_CALLS + 1:
        raise ValueError(f"Experiments require {PREFETCH_CALLS + 1} snapshot tools")
    if plan.previous_model and (
        not plan.previous_model.strip()
        or plan.previous_model.strip() == settings.llm_model_id
    ):
        raise ValueError("Choose a distinct previous model")
    if now_ms is None:
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
    start = (now_ms // BAR + 1) * BAR
    split = start + plan.holdout_days * DAY
    manifest = {
        **plan.model_dump(mode="json"),
        "registered_ms": now_ms,
        "start_ms": start,
        "forward_ms": split,
        "end_ms": split + plan.forward_days * DAY,
        "version": fingerprint(settings),
        "baseline": "EMA200_15M",
        "inference": {
            "method": "paired_circular_day_blocks_v1",
            "days_per_block": 2,
            "min_days": 30,
            "replicates": 10000,
            "seed": 817,
            "family_alpha": 0.05,
            "tests": 4 * plan.trials,
            "primary": "all_signals_minus_ema200_and_flat",
            "min_coverage": 0.90,
            "min_valid_fraction": 0.90,
            "min_closed": 100,
        },
        "criteria": {
            "duplicate_submissions": 0,
            "unresolved_positions": 0,
            "unverified_protection": 0,
        },
    }
    manifest["hash"] = digest(encode(manifest).encode())
    with database(settings.storage.database_path) as con:
        try:
            con.execute(
                "INSERT INTO experiments VALUES(?,?)", (plan.name, encode(manifest))
            )
        except sqlite3.IntegrityError:
            raise ValueError("Experiment name already registered") from None
    return manifest


def load(settings, name):
    with database(settings.storage.database_path) as con:
        row = con.execute(
            "SELECT payload FROM experiments WHERE name=?", (name,)
        ).fetchone()
    if not row:
        raise ValueError("Unknown experiment")
    manifest = json.loads(row[0])
    checksum = manifest.pop("hash")
    if digest(encode(manifest).encode()) != checksum:
        raise ValueError("Experiment manifest is inconsistent")
    return {**manifest, "hash": checksum}


def phase(manifest, close_ms):
    if close_ms < manifest["start_ms"]:
        return "PENDING"
    if close_ms < manifest["forward_ms"]:
        return "HOLDOUT"
    return "FORWARD" if close_ms < manifest["end_ms"] else "FINISHED"


def validate_cycle(settings, manifest, preview):
    if manifest["mode"] != ("preview" if preview else "demo"):
        raise ValueError("Experiment mode mismatch")
    if fingerprint(settings) != manifest["version"]:
        raise ValueError("Experiment settings, model, prompt or code changed")
