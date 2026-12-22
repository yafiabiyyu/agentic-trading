"""Daily LLM token budget shared by every paid model flow."""

from bybit_agent.storage.control import alert
from bybit_agent.storage.operations import add_llm_usage, llm_usage


class BudgetExceeded(ValueError):
    """Daily LLM token budget is exhausted; no new model flow may start."""


def usage_tokens(metrics) -> int:
    """Reported token total for one provider response; zero when unavailable."""
    if not isinstance(metrics, dict):
        return 0
    total = metrics.get("total_tokens")
    if isinstance(total, int) and total > 0:
        return total
    parts = [metrics.get("input_tokens"), metrics.get("output_tokens")]
    if all(isinstance(value, int) and value >= 0 for value in parts):
        return sum(parts)
    return 0


def ensure_budget(settings) -> None:
    """Reject a new model flow once today's recorded tokens reached the cap."""
    cap = settings.analysis.daily_token_budget
    if cap is None:
        return
    if llm_usage(settings.storage.database_path) >= cap:
        raise BudgetExceeded("Daily LLM token budget exhausted")


def record_usage(settings, metrics) -> None:
    """Add reported tokens to today's total and alert when the cap is crossed."""
    tokens = usage_tokens(metrics)
    if tokens <= 0:
        return
    path = settings.storage.database_path
    cap = settings.analysis.daily_token_budget
    total = add_llm_usage(path, tokens)
    if cap is not None and total - tokens < cap <= total:
        alert(path, "LLM_BUDGET_EXHAUSTED", detail=f"tokens={total} cap={cap}")
