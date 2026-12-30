"""
src/novelty/sources/base.py
File use: Abstract SearchSource interface plus reusable FIFO min-interval rate limiter,
per-source circuit breaker, and HTTP retry helper for prior-art adapters.
"""

import abc
import asyncio
from collections import deque
import time
from typing import Any, Callable, Dict, List, Optional

import httpx

from src.novelty.sources.schemas import SourceError, SourcePaper

DEFAULT_TIMEOUT = httpx.Timeout(connect=5.0, read=15.0, write=5.0, pool=5.0)
MAX_RETRY_AFTER_S = 10.0


class MinIntervalLimiter:
    """Strict FIFO async limiter enforcing concurrency cap and minimum interval between request starts."""

    def __init__(
        self,
        min_interval_s: float = 0.0,
        concurrency: int = 1,
        clock: Optional[Callable[[], float]] = None,
        sleeper: Optional[Callable[[float], Any]] = None,
    ) -> None:
        self.min_interval_s = max(0.0, float(min_interval_s))
        self.concurrency = max(1, int(concurrency))
        self._clock = clock or time.monotonic
        self._sleep = sleeper or asyncio.sleep
        self._in_flight = 0
        self._last_start: Optional[float] = None
        self._waiters: deque[asyncio.Future[None]] = deque()
        self._pace_lock = asyncio.Lock()

    async def acquire(self) -> None:
        if self._in_flight < self.concurrency and not self._waiters:
            self._in_flight += 1
        else:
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

        async with self._pace_lock:
            now = self._clock()
            if self._last_start is not None and self.min_interval_s > 0:
                wait = self.min_interval_s - (now - self._last_start)
                if wait > 0:
                    await self._sleep(wait)
                    now = self._clock()
            self._last_start = now

    def release(self) -> None:
        while self._waiters:
            nxt = self._waiters.popleft()
            if not nxt.done():
                nxt.set_result(None)
                return
        if self._in_flight > 0:
            self._in_flight -= 1

    async def __aenter__(self) -> "MinIntervalLimiter":
        await self.acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        self.release()


class SourceCircuitBreaker:
    """Per-source circuit breaker: opens after `threshold` consecutive failures for `open_seconds`."""

    def __init__(
        self,
        threshold: int = 3,
        open_seconds: float = 30.0,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        self.threshold = max(1, int(threshold))
        self.open_seconds = max(0.1, float(open_seconds))
        self._clock = clock or time.monotonic
        self._failures = 0
        self._open_until: float = 0.0
        self._half_open = False
        self._half_open_in_flight = False

    def state(self) -> str:
        now = self._clock()
        if self._open_until > 0:
            if now < self._open_until:
                return "open"
            return "half_open"
        return "closed"

    def allow_request(self) -> bool:
        st = self.state()
        if st == "open":
            return False
        if st == "half_open":
            if self._half_open_in_flight:
                return False
            self._half_open = True
            self._half_open_in_flight = True
        return True

    def record_success(self) -> None:
        self._failures = 0
        self._open_until = 0.0
        self._half_open = False
        self._half_open_in_flight = False

    def record_failure(self) -> None:
        now = self._clock()
        if self._half_open:
            self._open_until = now + self.open_seconds
            self._half_open = False
            self._half_open_in_flight = False
            return
        self._failures += 1
        if self._failures >= self.threshold:
            self._open_until = now + self.open_seconds


def parse_retry_after(header_value: Optional[str], cap_s: float = MAX_RETRY_AFTER_S) -> float:
    """Parse numeric Retry-After seconds header, capped to [0.0, cap_s]."""
    if not header_value:
        return min(1.0, cap_s)
    try:
        val = float(header_value.strip())
        return max(0.0, min(val, cap_s))
    except (ValueError, TypeError):
        return min(1.0, cap_s)


async def _request_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    limiter: Optional[MinIntervalLimiter] = None,
    max_429_retries: int = 2,
    max_5xx_retries: int = 1,
    sleeper: Optional[Callable[[float], Any]] = None,
    redact_values: Optional[List[str]] = None,
    source_label: str = "source",
) -> httpx.Response:
    """GET with rate limiting, Retry-After handling (429), single 5xx retry, and safe errors."""
    sleep_fn = sleeper or asyncio.sleep
    retries_429 = 0
    retries_5xx = 0

    def _safe(msg: str) -> str:
        out = msg
        for sec in redact_values or []:
            if sec:
                out = out.replace(sec, "***")
        return out[:200]

    while True:
        try:
            if limiter is not None:
                async with limiter:
                    resp = await client.get(url, params=params, headers=headers)
            else:
                resp = await client.get(url, params=params, headers=headers)
        except httpx.TimeoutException as exc:
            raise SourceError(
                "timeout",
                _safe(f"{source_label} request timed out ({type(exc).__name__})"),
                retryable=True,
                status_kind="error",
            ) from exc
        except httpx.HTTPError as exc:
            raise SourceError(
                "network_error",
                _safe(f"{source_label} network error ({type(exc).__name__})"),
                retryable=True,
                status_kind="error",
            ) from exc

        if resp.status_code == 200:
            return resp

        if resp.status_code == 429:
            if retries_429 < max_429_retries:
                retries_429 += 1
                delay = parse_retry_after(resp.headers.get("Retry-After"))
                await sleep_fn(delay)
                continue
            raise SourceError(
                "rate_limited",
                f"{source_label} rate limit exceeded (HTTP 429)",
                retryable=True,
                status_kind="rate_limited",
            )

        if resp.status_code in (401, 403) and any(redact_values or []):
            raise SourceError(
                "invalid_api_key",
                f"{source_label} API key rejected (HTTP {resp.status_code})",
                retryable=False,
                status_kind="error",
            )

        if 500 <= resp.status_code < 600:
            if retries_5xx < max_5xx_retries:
                retries_5xx += 1
                await sleep_fn(0.5)
                continue
            raise SourceError(
                f"http_{resp.status_code}",
                f"{source_label} server error (HTTP {resp.status_code})",
                retryable=True,
                status_kind="error",
            )

        raise SourceError(
            f"http_{resp.status_code}",
            f"{source_label} error (HTTP {resp.status_code})",
            retryable=False,
            status_kind="error",
        )


async def fetch_json_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    limiter: Optional[MinIntervalLimiter] = None,
    max_429_retries: int = 2,
    max_5xx_retries: int = 1,
    sleeper: Optional[Callable[[float], Any]] = None,
    redact_values: Optional[List[str]] = None,
    source_label: str = "source",
) -> Dict[str, Any]:
    """GET JSON using shared retry/limiter handling."""
    resp = await _request_with_retries(
        client,
        url,
        params=params,
        headers=headers,
        limiter=limiter,
        max_429_retries=max_429_retries,
        max_5xx_retries=max_5xx_retries,
        sleeper=sleeper,
        redact_values=redact_values,
        source_label=source_label,
    )
    try:
        data = resp.json()
        return data if isinstance(data, dict) else {"results": data}
    except Exception as exc:
        raise SourceError(
            "invalid_json",
            f"{source_label} returned invalid JSON",
            retryable=False,
            status_kind="error",
        ) from exc


async def fetch_text_with_retries(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    headers: Optional[Dict[str, str]] = None,
    limiter: Optional[MinIntervalLimiter] = None,
    max_429_retries: int = 2,
    max_5xx_retries: int = 1,
    sleeper: Optional[Callable[[float], Any]] = None,
    redact_values: Optional[List[str]] = None,
    source_label: str = "source",
) -> str:
    """GET text/XML using shared retry/limiter handling."""
    resp = await _request_with_retries(
        client,
        url,
        params=params,
        headers=headers,
        limiter=limiter,
        max_429_retries=max_429_retries,
        max_5xx_retries=max_5xx_retries,
        sleeper=sleeper,
        redact_values=redact_values,
        source_label=source_label,
    )
    return resp.text or ""


class SearchSource(abc.ABC):
    """Abstract interface for prior-art search sources."""

    name: str = ""
    configured: bool = True
    enabled: bool = True
    note: Optional[str] = None

    @abc.abstractmethod
    async def search(
        self,
        query: str,
        *,
        limit: int = 10,
        year_from: Optional[int] = None,
        from_date: Optional[str] = None,
    ) -> List[SourcePaper]:
        """Search this source for `query` and return normalized SourcePaper objects."""
        pass
