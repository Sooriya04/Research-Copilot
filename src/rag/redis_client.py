"""
src/rag/redis_client.py
File use: Recovering async Redis client pair (text + binary) guarded by a 10s circuit breaker.
- RecoveringRedisClient: Replaces permanent failure latches with closed -> open -> half_open -> closed recovery, logging state changes once.
- get_redis_manager: Process-wide singleton providing get_text_client(), get_binary_client(), breaker status, and graceful aclose().
"""

import time
from typing import Any, Callable, Dict, Optional

try:
    import redis.asyncio as aioredis
except ImportError:
    aioredis = None

from src.core.config import settings
from src.core.logger import logger


class RecoveringRedisClient:
    """Manages text (decode_responses=True) and binary (decode_responses=False) Redis clients with a circuit breaker."""

    def __init__(
        self,
        *,
        url: Optional[str] = None,
        enabled: Optional[bool] = None,
        breaker_open_seconds: Optional[float] = None,
        clock: Optional[Callable[[], float]] = None,
        text_client: Optional[Any] = None,
        binary_client: Optional[Any] = None,
    ) -> None:
        self.url = url or getattr(settings, "redis_url", "redis://localhost:6379")
        self.enabled = getattr(settings, "redis_enabled", True) if enabled is None else enabled
        self.breaker_open_seconds = float(
            breaker_open_seconds
            if breaker_open_seconds is not None
            else getattr(settings, "redis_breaker_open_seconds", 10.0)
        )
        self._clock = clock or time.monotonic
        self._custom_text = text_client
        self._custom_binary = binary_client
        self._text: Optional[Any] = None
        self._binary: Optional[Any] = None
        self._state: str = "closed"  # "closed" | "open" | "half_open"
        self._open_until: float = 0.0
        self._last_error: Optional[str] = None
        self._last_ping_at: float = 0.0
        self._last_ping_ok: bool = False

    def _set_state(self, new_state: str, detail: str = "") -> None:
        if new_state == self._state:
            return
        prev = self._state
        self._state = new_state
        if new_state == "open":
            logger.warning("[RedisClient] Circuit breaker OPEN (was %s) for %.0fs: %s", prev, self.breaker_open_seconds, detail)
        elif new_state == "closed":
            logger.info("[RedisClient] Circuit breaker CLOSED (recovered from %s).", prev)
        else:
            logger.debug("[RedisClient] Circuit breaker HALF_OPEN (probing).")

    def _allow_attempt(self) -> bool:
        if not self.enabled:
            return False
        if self._state == "open":
            if self._clock() >= self._open_until:
                self._set_state("half_open")
                return True
            return False
        return True

    def record_failure(self, exc: Any = "") -> None:
        self._open_until = self._clock() + self.breaker_open_seconds
        self._last_error = str(exc)[:180] if exc else "connection failed"
        self._last_ping_ok = False
        self._last_ping_at = self._clock()
        self._set_state("open", self._last_error)
        self._text = None
        self._binary = None

    def record_success(self) -> None:
        self._open_until = 0.0
        self._last_error = None
        self._last_ping_ok = True
        self._last_ping_at = self._clock()
        self._set_state("closed")

    async def ping_with_cache(self, ttl_s: float = 2.0) -> bool:
        """Real Redis PING through the breaker client, cached for ttl_s seconds."""
        if not self.enabled:
            self._last_error = "redis disabled"
            return False
        now = self._clock()
        if self._last_ping_at > 0.0 and (now - self._last_ping_at) < ttl_s:
            return self._last_ping_ok
        if self._custom_text is not None:
            try:
                ok = bool(await self._custom_text.ping())
                if ok:
                    self.record_success()
                else:
                    self.record_failure("ping returned falsy")
                return ok
            except Exception as exc:
                self.record_failure(exc)
                return False
        cli = await self.get_text_client()
        if cli is None:
            return False
        try:
            ok = bool(await cli.ping())
            if ok:
                self.record_success()
            else:
                self.record_failure("ping returned falsy")
            return ok
        except Exception as exc:
            self.record_failure(exc)
            return False

    async def get_text_client(self) -> Optional[Any]:
        if not self.enabled:
            return None
        if self._custom_text is not None:
            return self._custom_text
        if aioredis is None:
            return None
        if not self._allow_attempt():
            return None
        if self._text is not None:
            return self._text
        try:
            client = aioredis.from_url(
                self.url,
                encoding="utf-8",
                decode_responses=True,
                socket_timeout=1.5,
                socket_connect_timeout=1.5,
            )
            await client.ping()
            self._text = client
            self.record_success()
            return client
        except Exception as exc:
            self.record_failure(exc)
            return None

    async def get_binary_client(self) -> Optional[Any]:
        if not self.enabled:
            return None
        if self._custom_binary is not None:
            return self._custom_binary
        if aioredis is None:
            return None
        if not self._allow_attempt():
            return None
        if self._binary is not None:
            return self._binary
        try:
            client = aioredis.from_url(
                self.url,
                decode_responses=False,
                socket_timeout=1.5,
                socket_connect_timeout=1.5,
            )
            await client.ping()
            self._binary = client
            self.record_success()
            return client
        except Exception as exc:
            self.record_failure(exc)
            return None

    def get_status(self) -> Dict[str, Any]:
        # Reflect half-open if cooldown elapsed
        state = self._state
        if state == "open" and self._clock() >= self._open_until:
            state = "half_open"
        return {
            "available": self.enabled and state == "closed" and (
                self._last_ping_ok or self._custom_text is not None or self._custom_binary is not None
            ),
            "breaker": state,
            "last_error": self._last_error if not self._last_ping_ok else None,
        }

    async def aclose(self) -> None:
        for attr in ("_text", "_binary"):
            cli = getattr(self, attr, None)
            if cli is not None:
                try:
                    await cli.aclose()
                except Exception:
                    pass
                setattr(self, attr, None)


_redis_manager: Optional[RecoveringRedisClient] = None


def get_redis_manager() -> RecoveringRedisClient:
    global _redis_manager
    if _redis_manager is None:
        _redis_manager = RecoveringRedisClient()
    return _redis_manager
