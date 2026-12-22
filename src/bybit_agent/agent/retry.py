"""Bounded retry for transient provider failures inside one shared deadline."""

import asyncio

from agno.exceptions import ModelProviderError
from openai import APIConnectionError, APIStatusError, APITimeoutError

TRANSIENT_FAILURES = {
    "TIMEOUT",
    "CONNECTION",
    "RATE_LIMIT",
    "GATEWAY",
    "UNAVAILABLE",
    "GATEWAY_TIMEOUT",
}
TRANSIENT_HTTP = {408, 409, 425, 429, 500, 502, 503, 504}


def transient_error(exc: Exception) -> bool:
    """Classify an exception raised by the provider client as transient."""
    cause = exc.__cause__
    if isinstance(cause, (APITimeoutError, APIConnectionError)):
        return True
    return isinstance(cause, APIStatusError) and cause.status_code in TRANSIENT_HTTP


def transient_failure(model) -> bool:
    """Read the sanitized failure record kept by EvidenceFirstChat."""
    requests = getattr(model, "requests", [])
    last = requests[-1] if requests else {}
    failure = last.get("failure")
    if failure in TRANSIENT_FAILURES:
        return True
    return failure == "HTTP_ERROR" and last.get("http_status") in TRANSIENT_HTTP


async def complete(
    agent,
    message,
    *,
    remaining,
    retries=1,
    delay=1.0,
    sleep=asyncio.sleep,
):
    """Run ``agent.arun`` once plus at most ``retries`` transient retries.

    ``remaining`` returns the seconds left in the caller's shared budget; a retry
    is skipped when the backoff pause would not fit in that budget. Returns
    ``(output, used)`` where ``used`` counts the retries performed. A returned
    output can still carry a non-COMPLETED status; callers keep their own checks.
    """
    attempt = 0
    while True:
        left = remaining()
        if left <= 0:
            raise TimeoutError
        try:
            output = await asyncio.wait_for(
                agent.arun(message, stream=False), timeout=left
            )
        except ModelProviderError as exc:
            if attempt >= retries or not transient_error(exc):
                raise
            pause = delay * 2**attempt
            if remaining() <= pause:
                raise
            attempt += 1
            if pause > 0:
                await sleep(pause)
            continue
        if getattr(output, "status", "COMPLETED") == "COMPLETED":
            return output, attempt
        if attempt >= retries or not transient_failure(getattr(agent, "model", agent)):
            return output, attempt
        pause = delay * 2**attempt
        if remaining() <= pause:
            return output, attempt
        attempt += 1
        if pause > 0:
            await sleep(pause)
