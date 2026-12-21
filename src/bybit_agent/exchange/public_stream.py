"""Public Bybit linear klines. No credentials, private topics or order methods."""

import asyncio
import json
import time
from decimal import Decimal
from typing import Literal

import aiohttp
from pydantic import BaseModel, Field, StrictBool, ValidationError

URL = "wss://stream.bybit.com/v5/public/linear"
PERIOD_MS = 900_000


class Kline(BaseModel):
    """Only the fields used from a public V5 kline update."""

    start: int = Field(ge=0, multiple_of=PERIOD_MS)
    end: int
    interval: Literal["15"]
    open: Decimal = Field(gt=0, allow_inf_nan=False)
    close: Decimal = Field(gt=0, allow_inf_nan=False)
    confirm: StrictBool


async def consume(ws, watchlist):
    subscribed = set()
    pending = {}
    last_message = last_ping = time.monotonic()
    sequence = 0
    while True:
        now = time.monotonic()
        wanted = set(watchlist.topics)
        for op, topics in (
            ("unsubscribe", subscribed - wanted),
            ("subscribe", wanted - subscribed),
        ):
            if topics:
                sequence += 1
                req_id = str(sequence)
                await ws.send_json({"op": op, "args": sorted(topics), "req_id": req_id})
                pending[req_id] = now
        subscribed = wanted
        if now - last_message > 45 or any(now - sent > 15 for sent in pending.values()):
            raise TimeoutError
        if now - last_ping >= 20:
            await ws.send_json({"op": "ping"})
            last_ping = now
        try:
            msg = await ws.receive(timeout=1)
        except TimeoutError:
            continue
        if msg.type != aiohttp.WSMsgType.TEXT:
            raise ConnectionError
        last_message = time.monotonic()
        data = json.loads(msg.data)
        if not isinstance(data, dict):
            continue
        if data.get("op") in ("subscribe", "unsubscribe"):
            if data.get("success") is not True:
                raise ConnectionError
            pending.pop(str(data.get("req_id")), None)
            continue
        topic = data.get("topic")
        if (
            not isinstance(topic, str)
            or topic not in subscribed
            or data.get("type") != "snapshot"
            or not isinstance(data.get("data"), list)
        ):
            continue
        for row in data["data"]:
            try:
                candle = Kline.model_validate(row)
            except ValidationError:
                continue
            if candle.end + 1 == candle.start + PERIOD_MS:
                watchlist.update(topic, candle, data.get("ts"))


async def stream(watchlist, emit):
    delay = 1
    async with aiohttp.ClientSession() as session:
        while True:
            if not watchlist.topics:
                await asyncio.sleep(0.25)
                continue
            started = time.monotonic()
            try:
                async with asyncio.timeout(15):
                    ws = await session.ws_connect(URL)
                async with ws:
                    await consume(ws, watchlist)
            except (aiohttp.ClientError, OSError, json.JSONDecodeError) as exc:
                if time.monotonic() - started > 60:
                    delay = 1
                watchlist.latest.clear()
                emit(
                    {
                        "status": "RECONNECTING",
                        "error_type": type(exc).__name__,
                        "seconds": delay,
                    }
                )
                await asyncio.sleep(delay)
                delay = min(30, 2 * delay)
