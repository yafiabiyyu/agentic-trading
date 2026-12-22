"""Private Demo notifications only wake the supervisor. REST remains authoritative."""

import asyncio
import hmac
import threading
import time
from contextlib import contextmanager

import aiohttp

from bybit_agent.storage.control import beat, private_pause

URL = "wss://stream-demo.bybit.com/v5/private"
TOPICS = ["order", "execution", "position"]


def relevant(event, symbol):
    return event.get("topic") in TOPICS and any(
        row.get("symbol") == symbol for row in event.get("data", [])
    )


async def consume(settings, symbol, wake, stop):
    path = settings.storage.database_path
    delay = 1
    async with aiohttp.ClientSession(
        trust_env=False, timeout=aiohttp.ClientTimeout(total=8)
    ) as client:
        while not stop.is_set():
            if private_pause(path):
                await asyncio.sleep(1)
                continue
            try:
                async with client.ws_connect(URL, max_msg_size=2**20) as ws:
                    if str(ws._response.url) != URL:
                        raise ValueError("Unexpected private stream endpoint")
                    expires = int(time.time() * 1000) + 5000
                    signature = hmac.digest(
                        settings.api_secret.get_secret_value().encode(),
                        f"GET/realtime{expires}".encode(),
                        "sha256",
                    ).hex()
                    await ws.send_json(
                        {
                            "op": "auth",
                            "args": [
                                settings.api_key.get_secret_value(),
                                expires,
                                signature,
                            ],
                        }
                    )
                    auth = await ws.receive_json(timeout=6)
                    if auth.get("op") != "auth" or auth.get("success") is not True:
                        raise ValueError("Private authentication failed")
                    await ws.send_json({"op": "subscribe", "args": TOPICS})
                    last = time.monotonic()
                    ping = last
                    subscribed = False
                    while not stop.is_set():
                        if private_pause(path):
                            break
                        now = time.monotonic()
                        if now - last > 40 or (not subscribed and now - last > 10):
                            raise TimeoutError
                        if now - ping >= 15:
                            await ws.send_json({"op": "ping"})
                            ping = now
                        try:
                            event = await ws.receive_json(timeout=1)
                        except TimeoutError:
                            continue
                        last = time.monotonic()
                        if event.get("op") == "subscribe":
                            if event.get("success") is not True:
                                raise ValueError("Subscription failed")
                            subscribed = True
                            delay = 1
                            wake.set()
                        if event.get("op") in {"subscribe", "ping", "pong"}:
                            beat(path, "stream", state="CONNECTED")
                        if subscribed and relevant(event, symbol):
                            wake.set()
            except Exception as exc:  # noqa: BLE001 - REST fallback, no sensitive detail
                beat(path, "stream", state="REST_FALLBACK", error=type(exc).__name__)
                wake.set()
                if (
                    isinstance(exc, aiohttp.WSServerHandshakeError)
                    and exc.status == 403
                ):
                    delay = 610
                for _ in range(delay):
                    if stop.is_set():
                        return
                    await asyncio.sleep(1)
                delay = min(60, delay * 2)


@contextmanager
def notifications(settings, venue, *, sleep=time.sleep):
    if not (
        settings.execution.private_stream
        and settings.api_key
        and settings.api_secret
        and hasattr(venue, "params")
    ):
        yield sleep
        return
    wake, stop = threading.Event(), threading.Event()

    def run():
        asyncio.run(consume(settings, venue.params["symbol"], wake, stop))

    thread = threading.Thread(target=run, daemon=True, name="demo-private-stream")
    thread.start()

    def wait(seconds):
        # Coalesce duplicate notifications, including a cancel/fill race.
        time.sleep(min(0.3, seconds))
        wake.wait(max(0, seconds - 0.3))
        wake.clear()

    try:
        yield wait
    finally:
        stop.set()
        thread.join(timeout=2)
