"""
src/rag/reembed.py
File use: Safe background re-embedding job for stale, unverified, or lexical-only papers.
- reembed_paper: Single-flight per-paper re-embed (all-or-nothing) with global concurrency=1, failure cooldown (10 min), and Redis cache invalidation.
- schedule_reembed_paper: Fire-and-forget scheduler honoring single-flight and cooldown.
- queue_stale_reembeds: Scans SQLite for papers missing current-model embeddings and schedules them.
- get_reembed_stats: Returns {running, queued, done, failed} counters for /api/v1/rag/embedding-status.
- startup_reembed_stale: Non-fatal delayed startup scan that runs only when the embedder reports healthy.
"""

import asyncio
from datetime import datetime, timezone
import time
from typing import Any, Callable, Dict, List, Optional, Set

from sqlalchemy import or_, select

from src.core.database import AsyncSessionLocal
from src.core.logger import logger
from src.core.models import PaperChunkModel, PaperDocumentModel
from src.rag.embeddings import EmbeddingUnavailable, get_embedding_provider

FAILURE_COOLDOWN_SECONDS = 600.0
STALE_EMBEDDING_STATES = ("lexical_only", "partial", "none")

_paper_locks: Dict[str, asyncio.Lock] = {}
_global_sem = asyncio.Semaphore(1)
_failure_cooldowns: Dict[str, float] = {}
_queued_ids: Set[str] = set()
_bg_tasks: Set[asyncio.Task] = set()
_running_count: int = 0
_done_count: int = 0
_failed_count: int = 0


def _get_lock(paper_id: str) -> asyncio.Lock:
    lock = _paper_locks.get(paper_id)
    if lock is None:
        lock = asyncio.Lock()
        _paper_locks[paper_id] = lock
    return lock


def is_in_cooldown(paper_id: str) -> bool:
    until = _failure_cooldowns.get(paper_id, 0.0)
    if until <= time.monotonic():
        _failure_cooldowns.pop(paper_id, None)
        return False
    return True


def reset_reembed_state() -> None:
    """Reset in-memory locks/cooldowns/counters (for tests)."""
    _failure_cooldowns.clear()
    _queued_ids.clear()
    global _running_count, _done_count, _failed_count
    _running_count = 0
    _done_count = 0
    _failed_count = 0


def get_reembed_stats() -> Dict[str, Any]:
    return {
        "running": _running_count > 0,
        "queued": len(_queued_ids),
        "done": _done_count,
        "failed": _failed_count,
    }


async def reembed_paper(
    paper_id: str,
    session_factory: Optional[Callable[[], Any]] = None,
    embedding_provider: Optional[Any] = None,
    respect_cooldown: bool = True,
) -> Dict[str, Any]:
    """Re-embed all chunks of a paper all-or-nothing under single-flight and global concurrency=1."""
    global _running_count, _done_count, _failed_count

    if respect_cooldown and is_in_cooldown(paper_id):
        return {"status": "cooldown", "paper_id": paper_id, "chunks": 0}

    lock = _get_lock(paper_id)
    if lock.locked():
        return {"status": "already_running", "paper_id": paper_id, "chunks": 0}

    factory = session_factory or AsyncSessionLocal
    provider = embedding_provider or get_embedding_provider()
    model_name = getattr(provider, "model", None) or getattr(provider, "model_name", None) or "unknown"

    async with lock:
        if respect_cooldown and is_in_cooldown(paper_id):
            return {"status": "cooldown", "paper_id": paper_id, "chunks": 0}

        async with _global_sem:
            _running_count += 1
            try:
                async with factory() as db:
                    chunk_res = await db.execute(
                        select(PaperChunkModel)
                        .where(PaperChunkModel.paper_id == paper_id)
                        .order_by(PaperChunkModel.chunk_index)
                    )
                    chunks = chunk_res.scalars().all()
                    if not chunks:
                        return {"status": "not_found", "paper_id": paper_id, "chunks": 0}

                    texts = [c.content or "" for c in chunks]
                    try:
                        vectors = await provider.embed_batch(texts)
                    except EmbeddingUnavailable as exc:
                        _failure_cooldowns[paper_id] = time.monotonic() + FAILURE_COOLDOWN_SECONDS
                        _failed_count += 1
                        logger.warning(
                            "[Reembed] Failed for paper '%s' (%s); cooldown %.0fs: %s",
                            paper_id,
                            exc.reason,
                            FAILURE_COOLDOWN_SECONDS,
                            exc.message,
                        )
                        return {
                            "status": "failed",
                            "paper_id": paper_id,
                            "reason": exc.reason,
                            "message": exc.message,
                        }

                    if len(vectors) != len(chunks):
                        _failure_cooldowns[paper_id] = time.monotonic() + FAILURE_COOLDOWN_SECONDS
                        _failed_count += 1
                        return {
                            "status": "failed",
                            "paper_id": paper_id,
                            "reason": "bad_response",
                            "message": f"Expected {len(chunks)} vectors, got {len(vectors)}.",
                        }

                    from src.core.config import settings as _cfg
                    from src.rag.vecstore import vec_to_blob
                    store_json = bool(getattr(_cfg, "embedding_store_json", True))

                    for chunk, vec in zip(chunks, vectors):
                        chunk.embedding_json = vec if store_json else None
                        chunk.embedding_blob = vec_to_blob(vec)
                        chunk.embedding_model = model_name
                        chunk.embedding_dim = len(vec)

                    doc_res = await db.execute(
                        select(PaperDocumentModel).where(PaperDocumentModel.id == paper_id)
                    )
                    doc = doc_res.scalar_one_or_none()
                    now_utc = datetime.now(timezone.utc)
                    if doc is not None:
                        doc.embedding_state = "full"
                        doc.embedding_model = model_name
                        doc.embedding_updated_at = now_utc

                    await db.commit()

                try:
                    from src.rag.active_cache import get_active_paper_cache
                    await get_active_paper_cache().invalidate_paper(paper_id)
                except Exception as exc:
                    logger.warning("[Reembed] Cache invalidation note for '%s': %s", paper_id, exc)

                _failure_cooldowns.pop(paper_id, None)
                _done_count += 1
                dim = len(vectors[0]) if vectors else None
                logger.info(
                    "[Reembed] Re-embedded paper '%s': %d chunks with model='%s' (dim=%s)",
                    paper_id,
                    len(chunks),
                    model_name,
                    dim,
                )
                return {
                    "status": "ok",
                    "paper_id": paper_id,
                    "chunks": len(chunks),
                    "model": model_name,
                    "dim": dim,
                }
            except Exception as exc:
                _failure_cooldowns[paper_id] = time.monotonic() + FAILURE_COOLDOWN_SECONDS
                _failed_count += 1
                logger.warning("[Reembed] Unexpected error for paper '%s': %s", paper_id, exc)
                return {
                    "status": "failed",
                    "paper_id": paper_id,
                    "reason": "bad_response",
                    "message": str(exc)[:200],
                }
            finally:
                _running_count = max(0, _running_count - 1)


def schedule_reembed_paper(
    paper_id: str,
    session_factory: Optional[Callable[[], Any]] = None,
    embedding_provider: Optional[Any] = None,
    respect_cooldown: bool = True,
) -> bool:
    """Queue a background re-embed for one paper if not already queued, running, or in cooldown."""
    if not paper_id or paper_id in _queued_ids:
        return False
    if respect_cooldown and is_in_cooldown(paper_id):
        return False
    lock = _get_lock(paper_id)
    if lock.locked():
        return False

    _queued_ids.add(paper_id)

    async def _runner() -> None:
        try:
            await reembed_paper(
                paper_id,
                session_factory=session_factory,
                embedding_provider=embedding_provider,
                respect_cooldown=respect_cooldown,
            )
        finally:
            _queued_ids.discard(paper_id)

    task = asyncio.create_task(_runner())
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return True


async def queue_stale_reembeds(
    session_factory: Optional[Callable[[], Any]] = None,
    embedding_provider: Optional[Any] = None,
) -> int:
    """Find papers with stale/missing/wrong-model embeddings and schedule them for re-embedding."""
    factory = session_factory or AsyncSessionLocal
    provider = embedding_provider or get_embedding_provider()
    current_model = getattr(provider, "model", None) or getattr(provider, "model_name", None) or "unknown"

    stale_ids: List[str] = []
    seen: Set[str] = set()
    async with factory() as db:
        # 1. Papers that have chunks with NULL or mismatched embedding_model
        chunk_stmt = (
            select(PaperChunkModel.paper_id)
            .where(
                or_(
                    PaperChunkModel.embedding_model.is_(None),
                    PaperChunkModel.embedding_model != current_model,
                )
            )
            .distinct()
        )
        for pid in (await db.execute(chunk_stmt)).scalars().all():
            if pid and pid not in seen:
                seen.add(pid)
                stale_ids.append(pid)

        # 2. Papers explicitly marked lexical_only/partial/none/NULL that actually have chunks
        doc_stmt = (
            select(PaperDocumentModel.id)
            .where(
                or_(
                    PaperDocumentModel.embedding_state.is_(None),
                    PaperDocumentModel.embedding_state.in_(STALE_EMBEDDING_STATES),
                )
            )
        )
        has_chunks_ids = set(
            (await db.execute(select(PaperChunkModel.paper_id).distinct())).scalars().all()
        )
        for pid in (await db.execute(doc_stmt)).scalars().all():
            if pid and pid in has_chunks_ids and pid not in seen:
                seen.add(pid)
                stale_ids.append(pid)

    queued = 0
    for pid in stale_ids:
        if schedule_reembed_paper(pid, session_factory=factory, embedding_provider=provider):
            queued += 1
    return queued


async def startup_reembed_stale(delay_seconds: float = 10.0) -> None:
    """Non-fatal startup hook: sleep briefly, check embedder health, and queue stale papers once."""
    try:
        if delay_seconds > 0:
            await asyncio.sleep(delay_seconds)
        provider = get_embedding_provider()
        if hasattr(provider, "health"):
            health = await provider.health()
            if not health.available:
                logger.info(
                    "[Reembed] Skipping startup stale scan (embedder unavailable: %s)",
                    (health.last_error or {}).get("reason"),
                )
                return
        queued = await queue_stale_reembeds(embedding_provider=provider)
        if queued:
            logger.info("[Reembed] Startup scan queued %d stale paper(s)", queued)
    except asyncio.CancelledError:
        return
    except Exception as exc:
        logger.warning("[Reembed] Startup stale scan skipped due to error: %s", exc)
