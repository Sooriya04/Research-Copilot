"""
src/rag/warmup.py
File use: Active workspace tracking and sequential background PaperIndex warm-up (single-user state).
- WorkspaceWarmupManager: Cancels previous warm task on workspace switch, marks old indexes evictable first, resolves aliases to chunk owners, caps at settings.rag_warm_max_papers (40) and memory budget, and persists active_workspace:current in Redis (TTL 24h).
- Note: Conversations/threads are intentionally NOT cached here — SQLite reads are already fast enough.
"""

import asyncio
import time
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import func, select

from src.core.config import settings
from src.core.database import AsyncSessionLocal
from src.core.logger import logger
from src.core.models import (
    ChatThreadModel,
    PaperChunkModel,
    WorkspacePaperModel,
)
from src.papers.identity import resolve_paper
from src.rag.index_cache import get_index_cache

ACTIVE_WORKSPACE_REDIS_KEY = "active_workspace:current"
ACTIVE_WORKSPACE_TTL_S = 86400


class WorkspaceWarmupManager:
    """Manages active workspace index warm-up without blocking HTTP requests."""

    def __init__(
        self,
        *,
        session_factory: Optional[Callable[[], Any]] = None,
        index_cache: Optional[Any] = None,
        active_cache: Optional[Any] = None,
    ) -> None:
        self.session_factory = session_factory or AsyncSessionLocal
        self._index_cache = index_cache
        self._active_cache = active_cache
        self._active_workspace_id: Optional[str] = None
        self._active_paper_ids: List[str] = []
        self._warmed_count: int = 0
        self._total_to_warm: int = 0
        self._last_warm_ms: Optional[int] = None
        self._task: Optional[asyncio.Task] = None

    def _get_index_cache(self):
        return self._index_cache if self._index_cache is not None else get_index_cache()

    def _get_active_cache(self):
        if self._active_cache is not None:
            return self._active_cache
        from src.rag.active_cache import get_active_paper_cache
        return get_active_paper_cache()

    def status(self) -> Dict[str, Any]:
        return {
            "id": self._active_workspace_id,
            "warmed": self._warmed_count,
            "total": self._total_to_warm,
            "running": bool(self._task is not None and not self._task.done()),
            "last_warm_ms": self._last_warm_ms,
        }

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None

    async def _collect_workspace_papers(self, workspace_id: str) -> tuple[List[str], int]:
        """Collect deduplicated canonical chunk-owning paper IDs (most recently used first)."""
        raw_ids: List[str] = []
        seen_raw = set()
        async with self.session_factory() as db:
            # 1. Threads' paper_id (most recently updated first)
            try:
                t_rows = (
                    await db.execute(
                        select(ChatThreadModel.paper_id)
                        .where(
                            ChatThreadModel.workspace_id == workspace_id,
                            ChatThreadModel.paper_id.is_not(None),
                        )
                        .order_by(ChatThreadModel.updated_at.desc())
                    )
                ).scalars().all()
                for pid in t_rows:
                    if pid and pid not in seen_raw:
                        seen_raw.add(pid)
                        raw_ids.append(pid)
            except Exception:
                pass

            # 2. Workspace papers (most recently added first)
            try:
                wp_rows = (
                    await db.execute(
                        select(WorkspacePaperModel.paper_id)
                        .where(WorkspacePaperModel.workspace_id == workspace_id)
                        .order_by(WorkspacePaperModel.added_at.desc())
                    )
                ).scalars().all()
                for pid in wp_rows:
                    if pid and pid not in seen_raw:
                        seen_raw.add(pid)
                        raw_ids.append(pid)
            except Exception:
                pass

            canonical_ids: List[str] = []
            seen_canon = set()
            skipped_not_ingested = 0
            for rid in raw_ids:
                resolved = await resolve_paper(db, rid, workspace_id=workspace_id)
                canon = resolved.canonical_id if resolved is not None else rid
                if canon in seen_canon:
                    continue
                cnt = int(
                    (await db.execute(select(func.count(PaperChunkModel.id)).where(PaperChunkModel.paper_id == canon))).scalar_one() or 0
                )
                if cnt > 0:
                    seen_canon.add(canon)
                    canonical_ids.append(canon)
                else:
                    skipped_not_ingested += 1

        max_papers = int(getattr(settings, "rag_warm_max_papers", 40))
        return canonical_ids[:max_papers], skipped_not_ingested

    async def activate(self, workspace_id: str) -> Dict[str, Any]:
        """Mark workspace active, cancel previous warm job, and start non-blocking sequential warm-up."""
        cache = self._get_index_cache()
        if self._active_workspace_id and self._active_workspace_id != workspace_id and self._active_paper_ids:
            cache.mark_evictable_first(self._active_paper_ids)

        await self.stop()
        self._active_workspace_id = workspace_id
        self._warmed_count = 0

        # Persist active workspace in Redis (24h TTL, best-effort)
        try:
            active_cache = self._get_active_cache()
            cli = await active_cache.get_client()
            if cli:
                await cli.set(ACTIVE_WORKSPACE_REDIS_KEY, workspace_id, ex=ACTIVE_WORKSPACE_TTL_S)
        except Exception:
            pass

        try:
            to_warm, skipped = await self._collect_workspace_papers(workspace_id)
        except Exception as exc:
            logger.warning("[Warmup] Failed collecting papers for '%s': %s", workspace_id, exc)
            to_warm, skipped = [], 0

        self._active_paper_ids = list(to_warm)
        self._total_to_warm = len(to_warm)
        budget_mb = int(getattr(settings, "rag_index_cache_mb", 256))

        if to_warm:
            self._task = asyncio.create_task(self._warm_loop(workspace_id, to_warm))

        return {
            "workspace_id": workspace_id,
            "papers_total": len(to_warm) + skipped,
            "warming": len(to_warm),
            "skipped_not_ingested": skipped,
            "budget_mb": budget_mb,
        }

    async def _warm_loop(self, workspace_id: str, paper_ids: List[str]) -> None:
        t0 = time.perf_counter()
        cache = self._get_index_cache()
        active_cache = self._get_active_cache()
        budget_bytes = cache.max_bytes
        used_bytes = 0
        try:
            from src.rag.embeddings import get_embedding_provider
            prov = get_embedding_provider()
            provider_model = getattr(prov, "model", None) or getattr(prov, "model_name", None)
        except Exception:
            provider_model = None

        try:
            for pid in paper_ids:
                if used_bytes >= budget_bytes:
                    break
                try:
                    async with self.session_factory() as db:
                        idx = await cache.get_or_build(
                            pid,
                            db,
                            provider_model=provider_model,
                            active_cache=active_cache,
                        )
                        used_bytes += idx.size_bytes
                    self._warmed_count += 1
                except asyncio.CancelledError:
                    return
                except Exception as exc:
                    logger.debug("[Warmup] Skipped paper '%s': %s", pid, exc)
                await asyncio.sleep(0)
            self._last_warm_ms = int((time.perf_counter() - t0) * 1000)
            logger.info(
                "[Warmup] Warmed %d/%d papers for workspace '%s' in %dms",
                self._warmed_count,
                len(paper_ids),
                workspace_id,
                self._last_warm_ms,
            )
        except asyncio.CancelledError:
            return


_warmup_singleton: Optional[WorkspaceWarmupManager] = None


def get_warmup_manager() -> WorkspaceWarmupManager:
    global _warmup_singleton
    if _warmup_singleton is None:
        _warmup_singleton = WorkspaceWarmupManager()
    return _warmup_singleton
