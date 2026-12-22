"""Compare time-ordered scan decisions without mixing dry runs, winners or versions."""

import asyncio
import json
from collections import Counter
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from bybit_agent.agent.comparison import compare_snapshot
from bybit_agent.domain.trading import Decision
from bybit_agent.evaluation.experiment import (
    BAR,
    fingerprint,
    load,
    phase,
    validate_cycle,
)
from bybit_agent.evaluation.inference import inference
from bybit_agent.evaluation.quality import (
    decision_quality,
    demo_performance,
    token_cost,
)
from bybit_agent.evaluation.replay import Portfolio, inputs, metrics
from bybit_agent.evaluation.simulator import MINUTE, window
from bybit_agent.exchange.bybit_ccxt import BybitReader
from bybit_agent.storage.database import database, load_snapshot
from bybit_agent.storage.operations import encode


def period_data(path, m, begin, end):
    preview = m["mode"] == "preview"
    kind = "preview" if preview else "entry"
    batch = "ranking_preview" if preview else "ranking"
    with database(path) as con:
        rows = con.execute(
            """SELECT kind,status,close_ms,payload FROM events
            WHERE kind IN (?,?) AND close_ms>=? AND close_ms<?
            AND json_extract(payload,'$.experiment')=? ORDER BY close_ms,symbol""",
            (kind, batch, begin, end, m["name"]),
        ).fetchall()
        events = []
        batches = {}
        audits = []
        checks = []
        intents = []
        decisions = []
        reviews = []
        crossing = []
        for k, status, ms, raw in rows:
            event = {**json.loads(raw), "status": status}
            if k == batch:
                batches[ms] = event
                continue
            events.append(event)
            rid = event.get("decision_id") or event.get("run_id")
            if not rid:
                continue
            row = con.execute(
                """SELECT a.payload,d.payload FROM analysis_runs a
                LEFT JOIN decisions d ON a.id=d.id WHERE a.id=?""",
                (rid,),
            ).fetchone()
            if not row:
                raise ValueError("Experiment is missing an analysis record")
            audit = json.loads(row[0])
            audits.append(
                {
                    k: audit[k]
                    for k in (
                        "status",
                        "error_code",
                        "duration_seconds",
                        "usage",
                        "provider_failure",
                    )
                    if k in audit
                }
            )
            if not row[1]:
                continue
            decision = Decision.model_validate_json(row[1])
            if decision.decision_id != rid or decision.symbol != event["symbol"]:
                raise ValueError("Mismatched experiment decision")
            decisions.append((ms, decision))
            checks.extend(
                json.loads(r[0])["verdict"]
                for r in con.execute(
                    "SELECT payload FROM risk_checks WHERE decision_id=?", (rid,)
                )
            )
            if not preview:
                item = con.execute(
                    "SELECT payload FROM execution_intents WHERE decision_id=?", (rid,)
                ).fetchone()
                if item:
                    intent = json.loads(item[0])
                    if int(
                        datetime.fromisoformat(intent["created"]).timestamp() * 1000
                    ) >= end or (
                        intent.get("ledger")
                        and int(
                            datetime.fromisoformat(
                                intent["ledger"]["exit_at"]
                            ).timestamp()
                            * 1000
                        )
                        >= end
                    ):
                        crossing.append(intent["id"])
                        continue
                    intents.append(intent)
                    reviews.extend(
                        json.loads(r[0])
                        for r in con.execute(
                            "SELECT payload FROM position_reviews WHERE intent_id=?",
                            (intent["id"],),
                        )
                    )
        demo = demo_performance(con, intents)
        demo["boundary_excluded"] = len(crossing)
    return batches, events, decisions, audits, checks, demo, reviews


def net_move(settings, action, entry, exit, minutes):
    """Fixed-notional, fixed-horizon directional return in percent, no position sizing."""
    if action == "WAIT":
        return Decimal(0)
    sign = 1 if action == "LONG" else -1
    slip = settings.risk.slippage_bps / 10000
    fee = settings.risk.fee_bps / 10000
    start = entry * (1 + sign * slip)
    end = exit * (1 - sign * slip)
    carry = sign * start * settings.paper.funding_bps_per_8h * minutes / (480 * 10000)
    return 100 * (sign * (end - start) - (end + start) * fee - carry) / start


def paired_summary(pairs):
    def mean(rows, key):
        return sum(p[key] for p in rows) / len(rows) if rows else None

    both = [p for p in pairs if "previous" in p]
    return {
        "paired_with_ema": len(pairs),
        "agent_mean_pct": mean(pairs, "agent"),
        "ema200_mean_pct": mean(pairs, "ema"),
        "paired_with_previous": len(both),
        "matched_agent_mean_pct": mean(both, "agent"),
        "previous_mean_pct": mean(both, "previous"),
    }


def shadow(settings, manifest, d, remaining):
    path = settings.storage.database_path
    key = (manifest["name"], d.decision_id)
    with database(path) as con:
        row = con.execute(
            "SELECT payload FROM experiment_results WHERE name=? AND decision_id=?", key
        ).fetchone()
    if row:
        return json.loads(row[0])
    if not remaining[0]:
        return None
    remaining[0] -= 1
    result = asyncio.run(
        compare_snapshot(settings, d.snapshot_id, manifest["previous_model"])
    )
    with database(path) as con:
        con.execute(
            "INSERT OR IGNORE INTO experiment_results VALUES(?,?,?)",
            (*key, encode(result)),
        )
        return json.loads(
            con.execute(
                "SELECT payload FROM experiment_results WHERE name=? AND decision_id=?",
                key,
            ).fetchone()[0]
        )


def paired_replay(settings, m, batches, decisions, end, client, now_ms, remaining):
    path = settings.storage.database_path
    portfolio = Portfolio(settings)
    paper = []
    pairs = []
    pending = Counter()
    comparisons = Counter()
    horizon = m["horizon_minutes"]
    missing_winner = False
    for ms, d in decisions:
        batch = batches.get(ms, {})
        snapshot = load_snapshot(path, d.snapshot_id)
        if (
            snapshot.symbol != d.symbol
            or snapshot.collected_at > d.created_at
            or int(snapshot.cutoff.timestamp() * 1000) // BAR * BAR != ms
            or d.model_id != m["version"]["model"]
            or d.prompt_version not in m["version"]["prompts"]
        ):
            raise ValueError("Experiment source, event or version mismatch")
        if not snapshot.instrument:
            pending["unverified_instrument"] += 1
            missing_winner |= batch.get("decision_id") == d.decision_id
            continue
        selected = batch.get("decision_id") == d.decision_id and bool(
            batch.get("selected_at")
        )
        if selected:
            selected_at = datetime.fromisoformat(batch["selected_at"])
            if (
                selected_at >= d.valid_until
                or int(selected_at.timestamp() * 1000) >= ms + BAR
            ):
                raise ValueError("Selection after expiry or candle rollover")
            if selected_at < d.created_at:
                raise ValueError("Selection precedes publication")
            d = d.model_copy(update={"created_at": selected_at})
        start, until = window(d, settings)
        paired_end = start + timedelta(minutes=horizon)
        # The input cache must start at the first full minute following selection.
        cache_key = f"exp:{m['name']}:{d.decision_id}:{int(start.timestamp())}"
        previous = (
            shadow(settings, m, d, remaining) if m.get("previous_model") else None
        )
        if previous:
            comparisons[previous["status"]] += 1
        market, bars = inputs(
            path,
            settings,
            d,
            client,
            min(now_ms, end),
            cache_key=cache_key,
            frozen_market=snapshot.instrument,
            end_at=max(until, paired_end) if selected else paired_end,
        )
        bars = [b for b in bars if b.timestamp_ms + MINUTE <= min(now_ms, end)]
        if not market or not bars:
            if int(start.timestamp() * 1000) >= end:
                pending["entry_crosses_boundary"] += 1
                continue
            pending["missing_minutes"] += 1
            missing_winner |= selected
            continue
        if any(
            b.timestamp_ms != int(start.timestamp() * 1000) + i * MINUTE
            for i, b in enumerate(bars)
        ):
            raise ValueError("Inconsistent cached experiment minutes")
        if selected:
            if missing_winner:
                pending["earlier_selection_missing"] += 1
            elif int(until.timestamp() * 1000) > end:
                pending["holding_crosses_boundary"] += 1
            else:
                paper.append(portfolio.apply(d, market, bars))
        if len(bars) < horizon:
            pending["incomplete_horizon"] += 1
            continue
        ema = snapshot.frames["15m"].trend.price_vs_ema200

        def score(action, first=bars[0].open, last=bars[horizon - 1].close):
            return net_move(settings, action, first, last, horizon)

        row = {
            "close_ms": ms,
            "selected": selected,
            "symbol": d.symbol,
            "regime": "aligned"
            if len({frame.trend.price_vs_ema200 for frame in snapshot.frames.values()})
            == 1
            else "mixed",
            "agent": score(d.action),
            "ema": score({"above": "LONG", "below": "SHORT", "at": "WAIT"}[ema]),
        }
        if (
            previous
            and previous["status"] == "SUCCEEDED"
            and previous["snapshot_id"] == d.snapshot_id
        ):
            row["previous"] = score(previous["proposal"]["action"])
        pairs.append(row)
    return {
        "paper_selected": metrics(paper, settings.paper.initial_equity),
        "paired_signals": paired_summary(pairs),
        "selected_signals": paired_summary([p for p in pairs if p["selected"]]),
        "regimes_exploratory": {
            r: paired_summary([p for p in pairs if p["regime"] == r])
            for r in ("aligned", "mixed")
        },
        "inference": inference(pairs, m),
        "selection_count": sum(bool(b.get("selected_at")) for b in batches.values()),
        "failed_after_selection": sum(
            bool(b.get("selected_at"))
            and (
                b.get("status") != "SELECTED"
                or b.get("execution", {}).get("state")
                in {"REJECTED", "UNKNOWN", "RECOVERY_REQUIRED", "EXPIRED", "CANCELLED"}
            )
            for b in batches.values()
        ),
        "previous_runs": dict(comparisons),
        "coverage_gaps": dict(pending),
    }


def assessment(m, demo, results, finished):
    trades = (
        demo["closed_trades"]
        if m["mode"] == "demo"
        else results["paper_selected"]["trades"]
    )
    unresolved = sum(
        n
        for state, n in demo["intent_states"].items()
        if state not in {"CLOSED", "REJECTED", "CANCELLED", "EXPIRED"}
    )
    alerts = Counter(flag for f in demo["trades"] for flag in f["flags"])
    full_cycles = sum(
        "PROTECTED" in f["states"] and any(a in ("HOLD", "CLOSE") for a in f["reviews"])
        for f in demo["trades"]
    )
    flags = []
    if not finished:
        flags.append("WINDOW_OPEN")
    spec = m.get("inference", {})
    if not results["implementation_match"]:
        flags.append("IMPLEMENTATION_CHANGED")
    if results["inference"]["status"] != "PASS":
        flags.append("NO_STATISTICAL_SUPPORT")
    if results["slot_coverage"] < spec.get("min_coverage", 1):
        flags.append("LOW_SLOT_COVERAGE")
    if results["valid_fraction"] < spec.get("min_valid_fraction", 1):
        flags.append("LOW_VALID_FRACTION")
    if results["coverage_gaps"].get("unverified_instrument"):
        flags.append("UNVERIFIED_INSTRUMENT")
    if demo.get("boundary_excluded"):
        flags.append("DEMO_BOUNDARY_EXCLUDED")
    if results["failed_after_selection"]:
        flags.append("EXECUTION_FAILURES")
    if (demo if m["mode"] == "demo" else results["paper_selected"])["net"] <= 0:
        flags.append("NONPOSITIVE_NET")
    if trades < max(m["min_trades"], spec.get("min_closed", 100)):
        flags.append("INSUFFICIENT_TRADES")
    if not results["paired_signals"]["paired_with_ema"]:
        flags.append("NO_PAIRED_BASELINE")
    if results["coverage_gaps"].get("missing_minutes") or results["coverage_gaps"].get(
        "earlier_selection_missing"
    ):
        flags.append("MISSING_EVALUATION_DATA")
    if (
        m.get("previous_model")
        and results["paired_signals"]["paired_with_previous"]
        < results["paired_signals"]["paired_with_ema"]
    ):
        flags.append("INCOMPLETE_PREVIOUS_COMPARISON")
    if m["mode"] == "demo":
        if unresolved:
            flags.append("UNRESOLVED_POSITION")
        if not full_cycles:
            flags.append("NO_VERIFIED_REVIEW_CYCLE")
        flags.extend(
            f
            for f in (
                "PROTECTION_UNVERIFIED",
                "REPEATED_SUBMISSION_STATE",
                "MISSING_PROTECTION",
                "LEDGER_UNVERIFIED",
                "RECOVERY_OBSERVED",
                "LOSS_OVER_INITIAL_RISK",
                "POST_FILL_RISK",
                "DAILY_LOSS_LIMIT",
                "CROSS_MARGIN_USAGE",
                "EMERGENCY",
            )
            if alerts[f]
        )
    return {
        "sample": trades,
        "completed_review_cycles": full_cycles,
        "flags": flags,
        "status": "INCONCLUSIVE" if flags else "READY_FOR_REVIEW",
        "observed_alerts": dict(alerts),
    }


def experiment_report(
    settings, name, *, refresh=False, compare=0, client=None, now_ms=None
):
    m = load(settings, name)
    if compare:
        if not m.get("previous_model"):
            raise ValueError("Register a previous model before the experiment")
        validate_cycle(settings, m, m["mode"] == "preview")
    if refresh:
        client = client or BybitReader(settings).client
        client.load_markets()
        now_ms = client.fetch_time()
    else:
        client = None
    if now_ms is None:
        now_ms = int(datetime.now(UTC).timestamp() * 1000)
    # Reports always use registered costs, irrespective of subsequent local changes.
    scoped = settings.model_copy(
        update={
            key: type(getattr(settings, key)).model_validate(value)
            for key, value in m["version"]["settings"].items()
        }
    )
    current = fingerprint(scoped)
    report = {
        "manifest": m,
        "phase": phase(m, now_ms),
        "as_of": datetime.fromtimestamp(now_ms / 1000, UTC).isoformat(),
    }
    # One global request budget. Prefer the less represented period on odd requests.
    budgets = {"holdout": 0, "forward": 0}
    if compare:
        if now_ms < m["forward_ms"]:
            budgets["holdout"] = compare
        else:
            with database(settings.storage.database_path) as con:
                covered = Counter(
                    "holdout" if stamp < m["forward_ms"] else "forward"
                    for (stamp,) in con.execute(
                        """SELECT e.close_ms FROM events e JOIN experiment_results r
                       ON json_extract(e.payload,'$.decision_id')=r.decision_id
                       WHERE r.name=? AND json_extract(e.payload,'$.experiment')=r.name
                       AND e.kind IN ('entry','preview')""",
                        (name,),
                    )
                )
            for _ in range(compare):
                target = min(budgets, key=lambda k: covered[k] + budgets[k])
                budgets[target] += 1
    for label, begin, end in (
        ("holdout", m["start_ms"], m["forward_ms"]),
        ("forward", m["forward_ms"], m["end_ms"]),
    ):
        batches, events, decisions, audits, checks, demo, reviews = period_data(
            settings.storage.database_path, m, begin, min(end, now_ms + 1)
        )
        remaining = [budgets[label]]
        results = paired_replay(
            scoped, m, batches, decisions, end, client, now_ms, remaining
        )
        results["implementation_match"] = all(
            current[k] == m["version"][k] for k in ("implementation", "prompts", "lock")
        )
        if label == "holdout":
            budgets["forward"] += remaining[0]
        slots = max(0, (min(now_ms + BAR, end) - begin) // BAR)
        completed = sum(b["status"] in {"WAIT", "SELECTED"} for b in batches.values())
        busy = set()
        for trade in demo["trades"]:
            opened = int(
                datetime.fromisoformat(trade["ledger"]["opened_at"]).timestamp() * 1000
            )
            closed = int(
                datetime.fromisoformat(trade["ledger"]["exit_at"]).timestamp() * 1000
            )
            busy.update(
                range(max(begin, (opened // BAR + 1) * BAR), min(closed, end), BAR)
            )
        results["busy_slots"] = len(busy - set(batches))
        results["raw_slot_coverage"] = completed / max(1, slots)
        results["slot_coverage"] = completed / max(1, slots - results["busy_slots"])
        results["valid_fraction"] = len(decisions) / max(1, len(events))
        results["previous_comparison"] = (
            "RETROSPECTIVE_ONLY" if m.get("previous_model") else None
        )
        report[label] = {
            "window_elapsed_slots": slots,
            "cycles": dict(Counter(b["status"] for b in batches.values())),
            "candidate_status": dict(Counter(e["status"] for e in events)),
            "failures": dict(
                Counter(
                    e.get("error_code")
                    or e.get("error_type")
                    or e.get("reason", "UNKNOWN")
                    for e in [*batches.values(), *events]
                    if e["status"] == "FAILED"
                )
            ),
            "quality": decision_quality(
                audits, [d.action for _, d in decisions], checks, scoped.pricing
            ),
            "ranking_cost": token_cost(
                [b for b in batches.values() if "prompt_hash" in b], scoped.pricing
            ),
            "review_cost": token_cost(reviews, scoped.pricing),
            "demo": demo,
            **results,
            "assessment": assessment(m, demo, results, now_ms >= end),
        }
    return report
