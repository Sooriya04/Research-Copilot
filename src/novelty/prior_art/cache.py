"""
src/novelty/prior_art/cache.py
File use: SQLite cache (`novelty_prior_art_cache`) with 3-day TTL and single-flight coalescing.
Never caches judge failures. Cache errors never break checks.
"""

import asyncio
import hashlib
import json
import os
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

import aiosqlite

from src.core.database import get_sqlite_db_path

from src.core.logger import logger
from src.novelty.prior_art.schemas import IdeaInput, PROMPT_VERSION

PRIOR_ART_TTL_S = 3 * 24 * 3600.0  # 3 days


def make_prior_art_cache_key(
    idea: IdeaInput,
    candidate_keys: List[str],
    *,
    provider: str,
    model: str,
    recent_months: int,
) -> str:
    norm_idea = " ".join(
        f"{idea.title}|{idea.summary}|{idea.problem or ''}|{idea.mechanism or ''}|{idea.setting or ''}"
        .lower()
        .split()
    )
    cand_part = ",".join(sorted(str(k) for k in candidate_keys))
    raw = (
        f"{norm_idea}|{cand_part}|{(provider or '').lower()}|"
        f"{(model or '').lower()}|{PROMPT_VERSION}|{int(recent_months)}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class PriorArtCheckCache:
    """SQLite cache for prior-art verdicts with per-key single-flight."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or get_sqlite_db_path()
        self._initialized = False
        self._in_flight: Dict[str, asyncio.Task[Dict[str, Any]]] = {}

    async def _ensure_table(self) -> None:
        if self._initialized:
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS novelty_prior_art_cache (
                    key TEXT PRIMARY KEY,
                    response_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );
                """
            )
            await db.commit()
        self._initialized = True

    async def get(self, key: str) -> Optional[Dict[str, Any]]:
        try:
            await self._ensure_table()
            now = time.time()
            async with aiosqlite.connect(self.db_path) as db:
                async with db.execute(
                    "SELECT response_json, expires_at FROM novelty_prior_art_cache WHERE key = ?",
                    (key,),
                ) as cur:
                    row = await cur.fetchone()
            if not row:
                return None
            raw_json, expires_at = row
            if float(expires_at or 0.0) <= now:
                return None
            data = json.loads(raw_json)
            return data if isinstance(data, dict) else None
        except Exception as exc:
            logger.warning("[PriorArtCheckCache] Read failed (%s); continuing", type(exc).__name__)
            return None

    async def set(self, key: str, payload: Dict[str, Any]) -> None:
        try:
            await self._ensure_table()
            now = time.time()
            async with aiosqlite.connect(self.db_path) as db:
                await db.execute(
                    """
                    INSERT INTO novelty_prior_art_cache (key, response_json, created_at, expires_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        response_json = excluded.response_json,
                        created_at = excluded.created_at,
                        expires_at = excluded.expires_at;
                    """,
                    (key, json.dumps(payload), now, now + PRIOR_ART_TTL_S),
                )
                await db.commit()
        except Exception as exc:
            logger.warning("[PriorArtCheckCache] Write failed (%s); ignoring", type(exc).__name__)

    async def get_or_fetch(
        self,
        key: str,
        *,
        force: bool,
        fetcher: Callable[[], Awaitable[Tuple[Dict[str, Any], bool]]],
    ) -> Tuple[Dict[str, Any], bool]:
        """Return (payload, was_cached). `fetcher` returns (payload, should_cache)."""
        if not force:
            cached = await self.get(key)
            if cached is not None:
                return cached, True
            existing = self._in_flight.get(key)
            if existing is not None:
                res = await asyncio.shield(existing)
                return dict(res), True

        async def _run() -> Dict[str, Any]:
            try:
                payload, should_cache = await fetcher()
                if should_cache:
                    await self.set(key, payload)
                return payload
            finally:
                self._in_flight.pop(key, None)

        task = asyncio.create_task(_run())
        self._in_flight[key] = task
        res = await asyncio.shield(task)
        return dict(res), False
