"""Paired signal comparisons. Resample entire adjacent days, never individual trades."""

from collections import defaultdict
from math import ceil
from random import Random

from bybit_agent.evaluation.experiment import DAY


def inference(pairs, manifest):
    spec = manifest.get("inference")
    if not spec:
        return {"status": "UNREGISTERED"}
    groups = defaultdict(list)
    for row in pairs:
        groups[row["close_ms"] // DAY].append(row)
    result = {
        "populated_days": len(groups),
        "comparisons": {},
        "status": "INSUFFICIENT_DAYS",
    }
    if len(groups) < spec["min_days"]:
        return result
    days = range(min(groups), max(groups) + 1)
    # Aggregate sufficient statistics so a symbol cluster is always drawn together.
    n = len(days)
    count = spec["replicates"]
    width = spec["days_per_block"]
    alpha = spec["family_alpha"] / spec["tests"]
    result.update(status="PASS", per_test_alpha=alpha)
    for benchmark in ("ema", "flat"):
        rng = Random(spec["seed"])
        daily = [
            (
                sum(float(p["agent"] - p.get(benchmark, 0)) for p in groups[day]),
                len(groups[day]),
            )
            for day in days
        ]
        delta = sum(movement for movement, _ in daily) / len(pairs)
        draws = []
        for _ in range(count):
            total = weight = 0
            for i in range(0, n, width):
                start = rng.randrange(n)
                for offset in range(min(width, n - i)):
                    value, size = daily[(start + offset) % n]
                    total += value
                    weight += size
            if weight:
                draws.append(total / weight)
        draws.sort()
        tail = max(0, ceil(len(draws) * alpha / 2) - 1)
        lo, hi = draws[tail], draws[-tail - 1]
        p = (1 + sum(abs(x - delta) >= abs(delta) for x in draws)) / (len(draws) + 1)
        result["comparisons"][benchmark] = {
            "mean_delta_pct": delta,
            "adjusted_interval_pct": [lo, hi],
            "adjusted_p": min(1, p * spec["tests"]),
        }
        if (
            lo <= manifest["min_effect_bps"] / 100
            or hi <= lo
            or p >= alpha
            or len(draws) < count * 0.99
        ):
            result["status"] = "INCONCLUSIVE"
    return result
