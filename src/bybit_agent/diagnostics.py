"""Safe error metadata shared by CLI and scheduled jobs."""

from pydantic import ValidationError

from bybit_agent.exchange.bybit_ccxt import BybitReadLimit


def error_details(exc: Exception) -> dict:
    if isinstance(exc, BybitReadLimit):
        return exc.details()
    data = {"error_type": type(exc).__name__}
    if isinstance(exc, ValidationError):
        # User-supplied mapping keys, validation messages and inputs may be sensitive.
        issues = exc.errors(
            include_input=False, include_context=False, include_url=False
        )
        data["schema"] = exc.title
        depth = 2 if exc.title in {"Settings", "FileSettings"} else 1
        data["fields"] = sorted(
            {
                ".".join(map(str, e["loc"][:depth]))
                if e["loc"] and e["type"] != "extra_forbidden"
                else "$"
                for e in issues
            }
        )
        data["validation_types"] = sorted({e["type"] for e in issues})
    return data
