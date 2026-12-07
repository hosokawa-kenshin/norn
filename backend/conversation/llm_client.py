from contextvars import ContextVar
from time import perf_counter
from typing import Any

import httpx


active_chat_timings: ContextVar[dict[str, float] | None] = ContextVar('active_chat_timings', default=None)


async def post_llm_request(client: httpx.AsyncClient, *args: Any, **kwargs: Any) -> httpx.Response:
    started_at = perf_counter()
    try:
        return await client.post(*args, **kwargs)
    finally:
        timings = active_chat_timings.get()
        if timings is not None:
            timings['llm_ms'] += (perf_counter() - started_at) * 1000
