"""HTTP API for the hosted demo. The same app runs locally (uvicorn) and on Cloudflare."""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Awaitable, Callable, Protocol

import httpx
from fastapi import FastAPI, HTTPException, Query

from .agent import investigate
from .llm import LLMAnalyst
from .models import Report
from .render import to_markdown

TOOL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 .+#_-]{0,39}$")
CACHE_SECONDS = 24 * 60 * 60
logger = logging.getLogger(__name__)


class Cache(Protocol):
    async def get(self, key: str) -> tuple[str, float] | None: ...
    async def put(self, key: str, value: str, stamp: float) -> None: ...


class MemoryCache:
    def __init__(self):
        self.items: dict[str, tuple[str, float]] = {}

    async def get(self, key: str) -> tuple[str, float] | None:
        return self.items.get(key)

    async def put(self, key: str, value: str, stamp: float) -> None:
        self.items[key] = (value, stamp)


Investigate = Callable[[str], Awaitable[Report]]


def create_app(cache: Cache | None = None, run: Investigate | None = None,
               analyst_factory: Callable[[], LLMAnalyst] = LLMAnalyst) -> FastAPI:
    cache = cache or MemoryCache()
    run = run or (lambda tool: investigate(tool, analyst=analyst_factory()))
    app = FastAPI(title="DevPulse", version="1.0.0",
                  description="What do developers say about a tool? Pros and cons cited from Hacker News.")

    @app.get("/api/report")
    async def report(tool: str = Query(min_length=1, max_length=40)) -> dict:
        tool = tool.strip()
        if not TOOL_NAME.match(tool):
            raise HTTPException(422, "Use a tool or library name: letters, numbers, spaces and . + # _ -")
        key = tool.lower()
        now = time.time()
        cached = await cache.get(key)
        fresh = cached is not None and now - cached[1] < CACHE_SECONDS
        if fresh:
            result = Report.model_validate_json(cached[0])
        else:
            try:
                result = await run(tool)
            except (httpx.HTTPError, json.JSONDecodeError) as exc:
                logger.warning("Hacker News lookup failed: %s", exc)
                raise HTTPException(502, "Hacker News isn't answering right now. Please try again in a minute.") from None
            if result.pros or result.cons:  # don't cache empty results; the next try may do better
                await cache.put(key, result.model_dump_json(), now)
        return {"report": result.model_dump(), "markdown": to_markdown(result), "cached": fresh}

    @app.get("/api/health")
    async def health() -> dict:
        return {"ok": True}

    return app
