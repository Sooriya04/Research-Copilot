"""
src/novelty/sources/cache.py
File use: SQLite cache (`novelty_search_cache`) with per-key single-flight coalescing
and lazy hourly expiration purge for prior-art searches.
"""

import asyncio
import hashlib
import json
import os
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

import aiosqlite

from src.core.database import get_sqlite_db_path

from src.core.config import settings
from src.core.logger import logger
from src.novelty.sources.schemas import SourcePaper

EMPTY_TTL_S = 3600.0  # 1 hour for empty result sets
PURGE_INTERVAL_S = 3600.0  # Run purge lazily at most once per hour


def make_search_cache_key(
    source: str,
    query: str,
    limit: int,
    year_from: Optional[int],
) -> str:
    norm_q = " ".join((query or "").strip().lower().split())
    raw = f"{source.strip().lower()}|{norm_q}|{int(limit)}|{year_from if year_from is not None else ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class NoveltySearchCache:
    """SQLite-backed prior-art search cache with single-flight request deduplication."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or get_sqlite_db_path()
        self._initialized = False
        self._last_purge_ts: float = 0.0
        self._in_flight: Dict[str, asyncio.Task[List[SourcePaper]]] = {}

    async def _ensure_table(self) -> None:
        if self._initialized:
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS novelty_search_cache (
                    key TEXT PRIMARY KEY,
                    source TEXT NOT NULL,
                    query TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    response_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                """
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_novelty_search_cache_exp ON novelty_search_cache(expires_at);"
            )
            await db.commit()
        self._initialized = True

    async def get(self, key: str) -> Optional[List[SourcePaper]]:
        try:
            await self._ensure_table()
            now = time.time()
            async with aiosqlite.connect(self.db_path) as db:
                async with db.execute(
                    "SELECT response_json, expires_at FROM novelty_search_cache WHERE key = ?",
                    (key,),
                ) as cur:
                    row = await cur.fetchone()
            if not row:
                return None
            raw_json, expires_at = row
            if float(expires_at or 0.0) <= now:
                return None
            data = json.loads(raw_json)
            if not isinstance(data, list):
                return None
            return [SourcePaper(**item) for item in data]
        except Exception as exc:
            logger.warning("[PriorArtCache] Read failed (%s); continuing without cache", type(exc).__name__)
            return None

    async def set(
        self,
        key: str,
        *,
        source: str,
        query: str,
        params: Dict[str, Any],
        items: List[SourcePaper],
    ) -> None:
        try:
            await self._ensure_table()
            await self._maybe_purge()
            now = time.time()
            result_ttl = float(getattr(settings, "prior_art_cache_ttl_h", 24.0)) * 3600.0
            ttl = result_ttl if items else EMPTY_TTL_S
            payload = json.dumps([it.model_dump() for it in items])
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    """
                    INSERT INTO novelty_search_cache
                        (key, source, query, params_json, response_json, created_at, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        response_json = excluded.response_json,
                        created_at = excluded.created_at,
                        expires_at = excluded.expires_at;
                    """,
                    (key, source, query, json.dumps(params), payload, now, now + ttl),
                )
                await db.commit()
        except Exception as exc:
            logger.warning("[PriorArtCache] Write failed (%s); ignoring", type(exc).__name__)

    async def purge_expired(self, now: Optional[float] = None) -> int:
        try:
            await self._ensure_table()
            cutoff = now if now is not None else time.time()
            async with aiosqlite.connect(self.db_path) as db:
                cur = await db.execute(
                    "DELETE FROM novelty_search_cache WHERE expires_at <= ?",
                    (cutoff,),
                )
                await db.commit()
                self._last_purge_ts = time.monotonic()
                return int(cur.rowcount or 0)
        except Exception as exc:
            logger.warning("[PriorArtCache] Purge failed (%s)", type(exc).__name__)
            return 0

    async def _maybe_purge(self) -> None:
        now = time.monotonic()
        if self._last_purge_ts == 0.0 or (now - self._last_purge_ts) >= PURGE_INTERVAL_S:
            await self.purge_expired()

    async def get_or_fetch(
        self,
        key: str,
        *,
        source: str,
        query: str,
        params: Dict[str, Any],
        fetcher: Callable[[], Awaitable[List[SourcePaper]]],
    ) -> tuple[List[SourcePaper], bool]:
        """Return (items, cached). Coalesces concurrent identical calls via single-flight."""
        cached = await self.get(key)
        if cached is not None:
            return cached, True

        existing_task = self._in_flight.get(key)
        if existing_task is not None:
            items = await asyncio.shield(existing_task)
            return list(items), True

        async def _run() -> List[SourcePaper]:
            try:
                items = await fetcher()
                await self.set(key, source=source, query=query, params=params, items=items)
                return items
            finally:
                self._in_flight.pop(key, None)

        task = asyncio.create_task(_run())
        self._in_flight[key] = task
        items = await asyncio.shield(task)
        return list(items), False
