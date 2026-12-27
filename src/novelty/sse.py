"""
src/novelty/sse.py
File use: Shared safe event-callback emitter and SSE EventSourceResponse wrapper
for novelty routes and services.
"""

import asyncio
import json
from typing import Any, Awaitable, Callable, Dict, Optional, Tuple

from sse_starlette.sse import EventSourceResponse

from src.core.logger import logger

EventCallback = Callable[[str, Dict[str, Any]], Awaitable[None]]


async def safe_emit(
    on_event: Optional[EventCallback],
    stage: str,
    payload: Dict[str, Any],
    *,
    tag: str = "Novelty",
) -> None:
    if on_event is None:
        return
    try:
        res = on_event(stage, payload)
        if asyncio.iscoroutine(res):
            await res
    except Exception as exc:
        logger.debug("[%s] event callback failed for stage=%s (%s)", tag, stage, type(exc).__name__)


def sse_response(
    queue: "asyncio.Queue[Optional[Tuple[str, dict]]]",
    runner: Callable[[], Awaitable[None]],
) -> EventSourceResponse:
    """Wrap an async producer pushing `(event, data)` pairs into `queue` as an SSE response."""

    async def _gen():
        task = asyncio.create_task(runner())
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                ev_name, ev_data = item
                yield {"event": ev_name, "data": json.dumps(ev_data)}
        except asyncio.CancelledError:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            raise
        finally:
            if not task.done():
                task.cancel()

    return EventSourceResponse(_gen())
