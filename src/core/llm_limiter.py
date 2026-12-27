"""
src/core/llm_limiter.py
File use: Shared FIFO per-provider async LLM concurrency limiter.
- Counts LLM calls (not papers/ideas), queuing fairly in FIFO order.
- Returns queue wait time in milliseconds from acquire() so callers exclude queue time from call latency.
- Env override: ANALYSIS_CONCURRENCY_<PROVIDER>.
"""

import asyncio
from collections import deque
import os
import re
import time
from typing import Dict

from src.core.config import settings

_PROVIDER_LIMITERS: Dict[str, "_ProviderLimiter"] = {}

_DEFAULT_CONCURRENCY_MAP: Dict[str, int] = {
    "agy": 2,
    "antigravity": 2,
    "ollama": 1,
    "local": 1,
    "local-openai": 1,
    "vllm": 1,
    "lmstudio": 1,
    "localai": 1,
    "default": 4,
}


class _ProviderLimiter:
    """Strict FIFO async concurrency limiter that measures queue wait time in milliseconds."""

    def __init__(self, limit: int) -> None:
        self.limit = max(1, int(limit))
        self._in_flight = 0
        self._waiters: deque[asyncio.Future[None]] = deque()

    @property
    def in_flight(self) -> int:
        return self._in_flight

    async def acquire(self) -> float:
        t_wait = time.perf_counter()
        if self._in_flight < self.limit and not self._waiters:
            self._in_flight += 1
            return 0.0
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        self._waiters.append(fut)
        try:
            await fut
        except asyncio.CancelledError:
            if fut in self._waiters:
                self._waiters.remove(fut)
            elif not fut.cancelled():
                self.release()
            raise
        return round((time.perf_counter() - t_wait) * 1000.0, 2)

    def release(self) -> None:
        while self._waiters:
            nxt = self._waiters.popleft()
            if not nxt.done():
                nxt.set_result(None)
                return
        if self._in_flight > 0:
            self._in_flight -= 1


def get_provider_concurrency_limit(provider_id: str) -> int:
    """Resolve concurrency cap for a provider (env ANALYSIS_CONCURRENCY_<PROVIDER> > settings > defaults)."""
    p_low = (provider_id or "default").strip().lower()
    env_key = "ANALYSIS_CONCURRENCY_" + re.sub(r"[^A-Za-z0-9]+", "_", p_low).upper()
    env_val = (os.environ.get(env_key) or "").strip()
    if env_val:
        try:
            parsed = int(env_val)
            if parsed >= 1:
                return parsed
        except ValueError:
            pass
    cfg_map = getattr(settings, "analysis_concurrency", None) or _DEFAULT_CONCURRENCY_MAP
    if p_low in cfg_map:
        return max(1, int(cfg_map[p_low]))
    if p_low in _DEFAULT_CONCURRENCY_MAP:
        return _DEFAULT_CONCURRENCY_MAP[p_low]
    return max(1, int(cfg_map.get("default", 4)))


def get_provider_limiter(provider_id: str) -> _ProviderLimiter:
    """Return the shared FIFO limiter for the given provider_id."""
    key = (provider_id or "default").strip().lower()
    limit = get_provider_concurrency_limit(key)
    limiter = _PROVIDER_LIMITERS.get(key)
    if limiter is None or limiter.limit != limit:
        limiter = _ProviderLimiter(limit)
        _PROVIDER_LIMITERS[key] = limiter
    return limiter


def reset_provider_limiters() -> None:
    """Clear all shared per-provider limiters (for tests)."""
    _PROVIDER_LIMITERS.clear()
