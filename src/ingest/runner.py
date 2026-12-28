"""
src/ingest/runner.py
File use: Resumable in-process asyncio job runner for background PDF ingestion with persistent SQLite lifecycle tracking.
- IngestQueueFullError: Raised when queue reaches MAX_QUEUE_SIZE (200) -> HTTP 429.
- build_status_item / derive_paper_state: Computes unified status payloads (including legacy chunks-without-row -> ready).
- IngestRunner: Configurable worker pool, single-flight per canonical paper_id, stage/progress commits, transient retries (2s/6s), post-ready graph extraction, cancel, crash recovery, and cache invalidation.
- get_ingest_runner: Process-wide singleton runner started/stopped in FastAPI lifespan.
"""

import asyncio
from datetime import datetime, timezone
import traceback
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import pymupdf as fitz
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import settings
from src.core.database import AsyncSessionLocal
from src.core.logger import logger
from src.core.models import PaperChunkModel, PaperDocumentModel, PaperIngestionModel, utcnow
from src.ingest.pdf_source import AcquiredPdf, acquire_pdf
from src.ingest.safe_fetch import IngestError
from src.papers.identity import (
    ResolvedPaper,
    choose_canonical_id,
    invalidate_resolve_cache_for,
    register_aliases,
    resolve_paper,
)
from src.rag.ingestion import PaperIngestionService

MAX_QUEUE_SIZE = 200
MAX_RETRIES = 2
RETRY_BACKOFFS: Tuple[float, ...] = (2.0, 6.0)
AUTO_INGEST_COOLDOWN_S = 1800.0  # 30 min cooldown after failed / abstract_only

STAGE_PROGRESS: Dict[str, int] = {
    "resolving": 5,
    "fetching_pdf": 20,
    "parsing": 40,
    "chunking": 55,
    "embedding": 70,
    "storing": 90,
    "ready": 100,
}


class IngestQueueFullError(Exception):
    """Raised when the background ingestion queue is at capacity."""


def _iso_or_none(dt: Any) -> Optional[str]:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.isoformat()
    return str(dt)


def _age_seconds(dt: Any) -> Optional[float]:
    if not isinstance(dt, datetime):
        return None
    now = datetime.now(timezone.utc)
    ts = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return (now - ts).total_seconds()


def validate_pdf_pages_and_text(data: bytes, *, max_pages: Optional[int] = None) -> Tuple[int, int]:
    """Return (page_count, text_char_count). Raises IngestError for corrupt, oversized, or scanned PDFs."""
    page_limit = max_pages if max_pages is not None else int(getattr(settings, "ingest_max_pages", 400))
    doc = None
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:
        raise IngestError("parse_failed", f"Failed to parse PDF: {str(exc)[:180]}", retryable=False) from exc

    try:
        page_count = len(doc)
        if page_count == 0:
            raise IngestError("parse_failed", "PDF contains zero pages.", retryable=False)
        if page_count > page_limit:
            raise IngestError("too_large", f"PDF exceeds maximum allowed pages ({page_limit}).", retryable=False)
        total_chars = 0
        for i in range(page_count):
            page = doc.load_page(i)
            txt = (page.get_text("text") or "").strip()
            total_chars += len(txt)
            if total_chars >= 20:
                break
        if total_chars < 20:
            raise IngestError(
                "no_text_extracted",
                "PDF appears to be scanned or contains no extractable text.",
                retryable=False,
            )
        return page_count, total_chars
    finally:
        if doc is not None:
            try:
                doc.close()
            except Exception:
                pass


def _build_hint_resolved(paper_id: str, hint: Optional[Dict[str, Any]]) -> Optional[ResolvedPaper]:
    if not hint:
        return None
    title = hint.get("title")
    doi = hint.get("doi")
    arxiv_id = hint.get("arxiv_id")
    openalex_id = hint.get("openalex_id")
    pdf_url = hint.get("pdf_url")
    abstract = hint.get("abstract") or ""
    if not any([title, doi, arxiv_id, openalex_id, pdf_url, abstract]):
        return None
    canon = choose_canonical_id(paper_id, doi=doi, arxiv_id=arxiv_id, openalex_id=openalex_id)
    return ResolvedPaper(
        canonical_id=canon,
        requested_id=paper_id,
        title=title or canon,
        abstract=abstract,
        authors=list(hint.get("authors") or []) if isinstance(hint.get("authors"), list) else [],
        year=hint.get("year"),
        doi=doi,
        arxiv_id=arxiv_id,
        openalex_id=openalex_id,
        pdf_url=pdf_url,
        state="abstract_only",
        source="client_hint",
    )


async def _invalidate_paper_caches(paper_id: str) -> None:
    invalidate_resolve_cache_for(paper_id)
    try:
        from src.rag.active_cache import get_active_paper_cache
        await get_active_paper_cache().invalidate_paper(paper_id)
    except Exception:
        pass


async def _run_graph_extraction(paper_id: str, title: str, authors: Optional[List[str]], session_factory) -> bool:
    """Separate post-ready graph extraction stage. Never downgrades paper status."""
    try:
        from src.rag.graph_extractor import PaperGraphExtractor
        from src.rag.graph_store import PaperGraphStore

        async with session_factory() as db:
            chunk_rows = (
                await db.execute(
                    select(PaperChunkModel)
                    .where(PaperChunkModel.paper_id == paper_id)
                    .order_by(PaperChunkModel.chunk_index)
                )
            ).scalars().all()
            if not chunk_rows:
                return True
            raw_chunks = [
                {
                    "chunk_id": c.id,
                    "content": c.content,
                    "page_number": c.page_number,
                    "section": c.section,
                }
                for c in chunk_rows
            ]
            extractor = PaperGraphExtractor()
            store = PaperGraphStore()
            entities, relationships = extractor.extract_graph(
                paper_id=paper_id,
                paper_title=title,
                chunks=raw_chunks,
                authors=authors,
            )
            await store.save_graph(paper_id=paper_id, entities=entities, relationships=relationships, db=db)
        return True
    except Exception as exc:
        logger.warning("[IngestRunner] Graph extraction failed for '%s': %s", paper_id, exc)
        return False


def format_ingest_item(
    requested_id: str,
    canonical_id: Optional[str],
    row: Optional[PaperIngestionModel],
    *,
    chunk_count: int = 0,
    embedding_state: Optional[str] = None,
    queued: bool = False,
    error_override: Optional[str] = None,
) -> Dict[str, Any]:
    if row is not None:
        state = row.status
        stage = row.stage if state == "running" else None
        progress = int(row.progress or 0)
        err_code = row.error_code
        err_msg = row.error_message
        c_count = int(row.chunk_count or chunk_count or 0)
        p_count = int(row.page_count or 0)
        g_state = row.graph_state
        ingested_at = _iso_or_none(row.finished_at) if state == "ready" else None
    elif chunk_count > 0:
        state = "ready"
        stage = None
        progress = 100
        err_code = None
        err_msg = None
        c_count = chunk_count
        p_count = 0
        g_state = None
        ingested_at = None
    else:
        state = "not_ingested"
        stage = None
        progress = 0
        err_code = None
        err_msg = None
        c_count = 0
        p_count = 0
        g_state = None
        ingested_at = None

    item: Dict[str, Any] = {
        "paper_id": requested_id,
        "canonical_id": canonical_id or requested_id,
        "state": state,
        "stage": stage,
        "progress": progress,
        "queued": queued,
        "chunk_count": c_count,
        "page_count": p_count,
        "embedding_state": embedding_state,
        "graph_state": g_state,
        "error_code": err_code,
        "error_message": error_override or err_msg,
    }
    if ingested_at:
        item["ingested_at"] = ingested_at
    if error_override:
        item["error"] = error_override
    elif err_code:
        item["error"] = err_msg or err_code
    return item


async def derive_paper_state(
    db: AsyncSession,
    paper_id: str,
    *,
    workspace_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve paper_id (via aliases) and return its derived ingestion status payload."""
    resolved = await resolve_paper(db, paper_id, workspace_id=workspace_id)
    canon = resolved.canonical_id if resolved is not None else paper_id
    row = await db.get(PaperIngestionModel, canon)
    if row is None and canon != paper_id:
        row = await db.get(PaperIngestionModel, paper_id)

    chunk_count = 0
    try:
        cnt = (
            await db.execute(
                select(func.count(PaperChunkModel.id)).where(PaperChunkModel.paper_id == canon)
            )
        ).scalar_one()
        chunk_count = int(cnt or 0)
    except Exception:
        chunk_count = 0

    emb_state = None
    try:
        doc = await db.get(PaperDocumentModel, canon)
        if doc is not None:
            emb_state = doc.embedding_state
    except Exception:
        emb_state = None

    return format_ingest_item(
        paper_id,
        canon,
        row,
        chunk_count=chunk_count,
        embedding_state=emb_state,
        queued=bool(row is not None and row.status == "queued"),
    )


async def get_compact_ingest_info(db: AsyncSession, paper_id: str) -> Optional[Dict[str, Any]]:
    """Return compact {state, stage, progress, error_code} for chat sources paper_states[], or None if no row."""
    if db is None or not paper_id:
        return None
    try:
        row = await db.get(PaperIngestionModel, paper_id)
        if row is None or not isinstance(row, PaperIngestionModel):
            return None
        return {
            "state": row.status,
            "stage": row.stage if row.status == "running" else None,
            "progress": int(row.progress or 0),
            "error_code": row.error_code,
        }
    except Exception:
        return None


class IngestRunner:
    """In-process asyncio worker pool managing persistent PDF ingestion jobs."""

    def __init__(
        self,
        *,
        session_factory: Optional[Callable[[], Any]] = None,
        concurrency: Optional[int] = None,
        max_queue_size: int = MAX_QUEUE_SIZE,
        pdf_acquirer: Optional[Callable[..., Any]] = None,
        ingestion_service: Optional[PaperIngestionService] = None,
        graph_extractor_fn: Optional[Callable[..., Any]] = None,
        retry_backoffs: Tuple[float, ...] = RETRY_BACKOFFS,
        job_timeout_s: Optional[float] = None,
    ) -> None:
        self.session_factory = session_factory or AsyncSessionLocal
        self.concurrency = max(1, int(concurrency or getattr(settings, "ingest_concurrency", 2)))
        self.max_queue_size = max_queue_size
        self.pdf_acquirer = pdf_acquirer or acquire_pdf
        self.ingestion_service = ingestion_service or PaperIngestionService()
        self.graph_extractor_fn = graph_extractor_fn or _run_graph_extraction
        self.retry_backoffs = retry_backoffs
        self.job_timeout_s = float(
            job_timeout_s if job_timeout_s is not None else getattr(settings, "ingest_job_timeout_s", 300)
        )

        self._queue: asyncio.Queue[Tuple[str, bool, Optional[str], Optional[Dict[str, Any]]]] = asyncio.Queue()
        self._workers: List[asyncio.Task] = []
        self._in_flight: Set[str] = set()
        self._running: Set[str] = set()
        self._cancel_requested: Set[str] = set()
        self._enqueue_locks: Dict[str, asyncio.Lock] = {}
        self._recovery_task: Optional[asyncio.Task] = None
        self._started = False

    def _get_enqueue_lock(self, canonical_id: str) -> asyncio.Lock:
        lock = self._enqueue_locks.get(canonical_id)
        if lock is None:
            lock = asyncio.Lock()
            self._enqueue_locks[canonical_id] = lock
        return lock

    async def start(self, *, recover_delay_s: float = 5.0) -> None:
        if self._started:
            return
        self._started = True
        self._workers = [
            asyncio.create_task(self._worker_loop(idx))
            for idx in range(self.concurrency)
        ]
        self._recovery_task = asyncio.create_task(self._startup_recover(delay_s=recover_delay_s))

    async def stop(self) -> None:
        self._started = False
        if self._recovery_task and not self._recovery_task.done():
            self._recovery_task.cancel()
        for t in self._workers:
            if not t.done():
                t.cancel()
        if self._workers:
            await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers = []

    async def _startup_recover(self, delay_s: float = 5.0) -> None:
        """Reset crashed 'running' rows to 'queued' and re-enqueue all queued rows."""
        try:
            if delay_s > 0:
                await asyncio.sleep(delay_s)
            await self.recover_incomplete_jobs()
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning("[IngestRunner] Startup crash recovery skipped: %s", exc)

    async def recover_incomplete_jobs(self) -> int:
        requeued = 0
        async with self.session_factory() as db:
            rows = (
                await db.execute(
                    select(PaperIngestionModel).where(PaperIngestionModel.status.in_(("running", "queued")))
                )
            ).scalars().all()
            for row in rows:
                if row.status == "running":
                    row.status = "queued"
                    row.stage = None
                    row.progress = 0
                    row.updated_at = utcnow()
                await db.commit()
                if row.paper_id not in self._in_flight:
                    self._in_flight.add(row.paper_id)
                    self._queue.put_nowait((row.paper_id, False, row.requested_by_workspace_id, None))
                    requeued += 1
        if requeued:
            logger.info("[IngestRunner] Recovered %d incomplete ingestion job(s).", requeued)
        return requeued

    async def _update_row(self, paper_id: str, **fields: Any) -> Optional[PaperIngestionModel]:
        async with self.session_factory() as db:
            row = await db.get(PaperIngestionModel, paper_id)
            if row is None:
                return None
            for k, v in fields.items():
                setattr(row, k, v)
            row.updated_at = utcnow()
            await db.commit()
            return row

    async def should_auto_ingest(self, db: AsyncSession, paper_id: str) -> bool:
        """True if no job is in flight and no failed/abstract_only outcome occurred within 30 min."""
        if paper_id in self._in_flight:
            return False
        try:
            row = await db.get(PaperIngestionModel, paper_id)
            if row is None or not isinstance(row, PaperIngestionModel):
                return True
            if row.status in ("queued", "running", "ready"):
                return False
            if row.status in ("failed", "abstract_only"):
                age = _age_seconds(row.finished_at or row.updated_at)
                if age is not None and age < AUTO_INGEST_COOLDOWN_S:
                    return False
            return True
        except Exception:
            return True

    async def enqueue(
        self,
        paper_id: str,
        *,
        workspace_id: Optional[str] = None,
        hint_metadata: Optional[Dict[str, Any]] = None,
        force: bool = False,
    ) -> Dict[str, Any]:
        """Resolve canonical id, enforce single-flight & queue cap, persist queued row, and enqueue."""
        raw_id = str(paper_id or "").strip()
        async with self.session_factory() as db:
            resolved = await resolve_paper(db, raw_id, workspace_id=workspace_id, use_cache=False)
            hint_resolved = _build_hint_resolved(raw_id, hint_metadata)
            if resolved is None and hint_resolved is None:
                return format_ingest_item(
                    raw_id,
                    raw_id,
                    None,
                    queued=False,
                    error_override="Paper not found in library or workspace.",
                ) | {"state": "failed", "error_code": "paper_not_found"}

            eff = resolved or hint_resolved
            # Existing chunk owner keeps its id; new ingests use deterministic rule
            chunk_owner = eff.canonical_id if (resolved is not None and resolved.state == "indexed") else None
            canonical_id = choose_canonical_id(
                raw_id,
                doi=eff.doi,
                arxiv_id=eff.arxiv_id,
                openalex_id=eff.openalex_id,
                upload_id=eff.canonical_id if str(eff.canonical_id).startswith("upload-") else None,
                chunk_owner=chunk_owner,
            )

            # Single-flight lock per canonical paper_id so concurrent enqueues never race on INSERT
            async with self._get_enqueue_lock(canonical_id):
                await register_aliases(
                    db,
                    canonical_id,
                    {
                        "doi": eff.doi,
                        "arxiv_id": eff.arxiv_id,
                        "openalex_id": eff.openalex_id,
                        "requested_id": raw_id,
                        "raw_ids": [raw_id, eff.canonical_id],
                    },
                )

                # Check existing row for single-flight or already-ready short-circuit
                row = await db.get(PaperIngestionModel, canonical_id)
                if row is not None and row.status in ("queued", "running") and not force:
                    return format_ingest_item(raw_id, canonical_id, row, queued=False)
                if canonical_id in self._in_flight and not force:
                    return format_ingest_item(raw_id, canonical_id, row, queued=False)

                chunk_count = int(
                    (await db.execute(select(func.count(PaperChunkModel.id)).where(PaperChunkModel.paper_id == canonical_id))).scalar_one() or 0
                )
                if chunk_count > 0 and not force:
                    doc = await db.get(PaperDocumentModel, canonical_id)
                    if row is None:
                        row = PaperIngestionModel(
                            paper_id=canonical_id,
                            status="ready",
                            stage=None,
                            progress=100,
                            chunk_count=chunk_count,
                            page_count=int(doc.page_count or 0) if doc else 0,
                            graph_state="done",
                            finished_at=utcnow(),
                            requested_by_workspace_id=workspace_id,
                        )
                        db.add(row)
                    else:
                        row.status = "ready"
                        row.stage = None
                        row.progress = 100
                        row.chunk_count = chunk_count
                        row.error_code = None
                        row.error_message = None
                        if row.finished_at is None:
                            row.finished_at = utcnow()
                    await db.commit()
                    return format_ingest_item(
                        raw_id,
                        canonical_id,
                        row,
                        chunk_count=chunk_count,
                        embedding_state=doc.embedding_state if doc else None,
                        queued=False,
                    )

                # When global retrieval_mode is abstract_only, skip PDF download/chunking/embedding
                if str(getattr(settings, "retrieval_mode", "full_text") or "full_text") == "abstract_only" and not force:
                    if row is None:
                        row = PaperIngestionModel(
                            paper_id=canonical_id,
                            status="abstract_only",
                            stage=None,
                            progress=100,
                            chunk_count=0,
                            page_count=0,
                            error_code="abstract_only_mode",
                            error_message="Skipped PDF download because retrieval mode is set to abstract_only.",
                            graph_state="skipped",
                            finished_at=utcnow(),
                            requested_by_workspace_id=workspace_id,
                        )
                        db.add(row)
                    else:
                        row.status = "abstract_only"
                        row.stage = None
                        row.progress = 100
                        row.error_code = "abstract_only_mode"
                        row.error_message = "Skipped PDF download because retrieval mode is set to abstract_only."
                        row.graph_state = "skipped"
                        row.finished_at = utcnow()
                    await db.commit()
                    return format_ingest_item(raw_id, canonical_id, row, queued=False)

                if self._queue.qsize() >= self.max_queue_size:
                    raise IngestQueueFullError(f"Ingestion queue is full ({self.max_queue_size}).")

                if row is None:
                    row = PaperIngestionModel(
                        paper_id=canonical_id,
                        status="queued",
                        stage=None,
                        progress=0,
                        graph_state="pending",
                        requested_by_workspace_id=workspace_id,
                        attempts=0,
                    )
                    db.add(row)
                else:
                    row.status = "queued"
                    row.stage = None
                    row.progress = 0
                    row.error_code = None
                    row.error_message = None
                    row.graph_state = "pending"
                    row.requested_by_workspace_id = workspace_id or row.requested_by_workspace_id
                    row.finished_at = None
                self._cancel_requested.discard(canonical_id)
                self._in_flight.add(canonical_id)
                try:
                    await db.commit()
                    await db.refresh(row)
                except Exception:
                    self._in_flight.discard(canonical_id)
                    raise
                self._queue.put_nowait((canonical_id, force, workspace_id, hint_metadata))
                return format_ingest_item(raw_id, canonical_id, row, queued=True)

    async def cancel(self, paper_id: str) -> Optional[Dict[str, Any]]:
        async with self.session_factory() as db:
            resolved = await resolve_paper(db, paper_id)
            canon = resolved.canonical_id if resolved else paper_id
            row = await db.get(PaperIngestionModel, canon)
            if row is None:
                return None
            if row.status == "queued":
                row.status = "failed"
                row.stage = None
                row.error_code = "cancelled"
                row.error_message = "Ingestion cancelled before execution."
                row.finished_at = utcnow()
                await db.commit()
                self._cancel_requested.add(canon)
                self._in_flight.discard(canon)
            elif row.status == "running":
                self._cancel_requested.add(canon)
            return format_ingest_item(paper_id, canon, row, queued=False)

    async def retry_failed(self) -> int:
        queued = 0
        async with self.session_factory() as db:
            rows = (
                await db.execute(
                    select(PaperIngestionModel).where(PaperIngestionModel.status == "failed")
                )
            ).scalars().all()
            for row in rows:
                if row.paper_id in self._in_flight:
                    continue
                if len(self._in_flight) >= self.max_queue_size:
                    break
                row.status = "queued"
                row.stage = None
                row.progress = 0
                row.error_code = None
                row.error_message = None
                row.finished_at = None
                await db.commit()
                self._cancel_requested.discard(row.paper_id)
                self._in_flight.add(row.paper_id)
                self._queue.put_nowait((row.paper_id, False, row.requested_by_workspace_id, None))
                queued += 1
        return queued

    async def get_queue_summary(self) -> Dict[str, Any]:
        recent_items: List[Dict[str, Any]] = []
        queued_db = 0
        running_db = 0
        async with self.session_factory() as db:
            queued_db = int(
                (await db.execute(select(func.count(PaperIngestionModel.paper_id)).where(PaperIngestionModel.status == "queued"))).scalar_one() or 0
            )
            running_db = int(
                (await db.execute(select(func.count(PaperIngestionModel.paper_id)).where(PaperIngestionModel.status == "running"))).scalar_one() or 0
            )
            recent_rows = (
                await db.execute(
                    select(PaperIngestionModel)
                    .where(PaperIngestionModel.status.in_(("ready", "abstract_only", "failed")))
                    .order_by(PaperIngestionModel.finished_at.desc())
                    .limit(10)
                )
            ).scalars().all()
            for r in recent_rows:
                recent_items.append({
                    "paper_id": r.paper_id,
                    "status": r.status,
                    "error_code": r.error_code,
                    "pdf_source": r.pdf_source,
                    "chunk_count": r.chunk_count,
                    "graph_state": r.graph_state,
                    "finished_at": _iso_or_none(r.finished_at),
                })
        return {
            "running": max(running_db, len(self._running)),
            "queued": max(queued_db, self._queue.qsize()),
            "workers": self.concurrency,
            "recent": recent_items,
        }

    async def _worker_loop(self, worker_idx: int) -> None:
        while True:
            try:
                paper_id, force, workspace_id, hint_meta = await self._queue.get()
            except asyncio.CancelledError:
                return
            try:
                if paper_id in self._cancel_requested:
                    self._cancel_requested.discard(paper_id)
                    continue
                self._running.add(paper_id)
                try:
                    await asyncio.wait_for(
                        self._execute_job(paper_id, force=force, workspace_id=workspace_id, hint_metadata=hint_meta),
                        timeout=self.job_timeout_s,
                    )
                except asyncio.TimeoutError:
                    await self._update_row(
                        paper_id,
                        status="failed",
                        stage=None,
                        error_code="download_failed",
                        error_message=f"Ingestion timed out after {int(self.job_timeout_s)}s.",
                        finished_at=utcnow(),
                    )
                    await _invalidate_paper_caches(paper_id)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.error("[IngestRunner] Worker %d error for '%s': %s\n%s", worker_idx, paper_id, exc, traceback.format_exc())
                await self._update_row(
                    paper_id,
                    status="failed",
                    stage=None,
                    error_code="internal_error",
                    error_message="Unexpected error while ingesting paper.",
                    finished_at=utcnow(),
                )
                await _invalidate_paper_caches(paper_id)
            finally:
                self._running.discard(paper_id)
                self._in_flight.discard(paper_id)
                self._cancel_requested.discard(paper_id)
                self._queue.task_done()

    async def _check_cancelled(self, paper_id: str) -> bool:
        if paper_id not in self._cancel_requested:
            return False
        await self._update_row(
            paper_id,
            status="failed",
            stage=None,
            error_code="cancelled",
            error_message="Ingestion cancelled.",
            finished_at=utcnow(),
        )
        return True

    async def _execute_job(
        self,
        paper_id: str,
        *,
        force: bool = False,
        workspace_id: Optional[str] = None,
        hint_metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
                # Acquire per-paper lock and mark row running + bump attempts atomically
        async with self.session_factory() as db:
            row = await db.get(PaperIngestionModel, paper_id)
            if row is None:
                return
            next_attempts = int(row.attempts or 0) + 1
            await db.execute(
                update(PaperIngestionModel)
                .where(PaperIngestionModel.paper_id == paper_id)
                .values(
                    status="running",
                    stage="resolving",
                    progress=STAGE_PROGRESS["resolving"],
                    started_at=row.started_at or utcnow(),
                    attempts=next_attempts,
                    updated_at=utcnow(),
                )
            )
            await db.commit()

            resolved = await resolve_paper(db, paper_id, workspace_id=workspace_id, use_cache=False)
            hint_resolved = _build_hint_resolved(paper_id, hint_metadata)
            eff = resolved or hint_resolved
            if eff is None:
                row.status = "failed"
                row.stage = None
                row.error_code = "paper_not_found"
                row.error_message = "Paper not found in library or workspace."
                row.finished_at = utcnow()
                await db.commit()
                return

            chunk_count = int(
                (await db.execute(select(func.count(PaperChunkModel.id)).where(PaperChunkModel.paper_id == paper_id))).scalar_one() or 0
            )
            if chunk_count > 0 and not force:
                doc = await db.get(PaperDocumentModel, paper_id)
                row.status = "ready"
                row.stage = None
                row.progress = STAGE_PROGRESS["ready"]
                row.chunk_count = chunk_count
                row.page_count = int(doc.page_count or 0) if doc else 0
                row.finished_at = utcnow()
                await db.commit()
                await _invalidate_paper_caches(paper_id)
                return

            await register_aliases(
                db,
                paper_id,
                {
                    "doi": eff.doi,
                    "arxiv_id": eff.arxiv_id,
                    "openalex_id": eff.openalex_id,
                    "requested_id": eff.requested_id,
                },
            )

        if await self._check_cancelled(paper_id):
            return

        # Fetch PDF with transient retries
        await self._update_row(paper_id, stage="fetching_pdf", progress=STAGE_PROGRESS["fetching_pdf"])
        acquired: Optional[AcquiredPdf] = None
        last_err: Optional[IngestError] = None
        max_attempts = 1 + MAX_RETRIES
        for attempt_idx in range(max_attempts):
            try:
                async with self.session_factory() as db:
                    acquired = await self.pdf_acquirer(eff, db)
                break
            except IngestError as exc:
                last_err = exc
                if not exc.retryable or attempt_idx >= MAX_RETRIES:
                    break
                delay = self.retry_backoffs[min(attempt_idx, len(self.retry_backoffs) - 1)]
                await self._update_row(paper_id, attempts=attempt_idx + 2)
                if delay > 0:
                    await asyncio.sleep(delay)

        if acquired is None:
            if last_err and last_err.code == "no_pdf_available":
                await self._update_row(
                    paper_id,
                    status="abstract_only",
                    stage=None,
                    progress=100,
                    error_code="no_pdf_available",
                    error_message=last_err.message[:300],
                    graph_state="skipped",
                    finished_at=utcnow(),
                )
            else:
                code = last_err.code if last_err else "download_failed"
                msg = (last_err.message if last_err else "Failed to download PDF.")[:300]
                await self._update_row(
                    paper_id,
                    status="failed",
                    stage=None,
                    error_code=code,
                    error_message=msg,
                    graph_state="skipped",
                    finished_at=utcnow(),
                )
            await _invalidate_paper_caches(paper_id)
            return

        if await self._check_cancelled(paper_id):
            return

        # Parse & validate pages/text
        await self._update_row(
            paper_id,
            stage="parsing",
            progress=STAGE_PROGRESS["parsing"],
            pdf_source=acquired.source,
            pdf_url_used=acquired.url,
            file_hash=acquired.sha256,
        )
        try:
            page_count, _ = validate_pdf_pages_and_text(acquired.data)
        except IngestError as exc:
            await self._update_row(
                paper_id,
                status="failed",
                stage=None,
                error_code=exc.code,
                error_message=exc.message[:300],
                graph_state="skipped",
                finished_at=utcnow(),
            )
            await _invalidate_paper_caches(paper_id)
            return

        await self._update_row(paper_id, stage="chunking", progress=STAGE_PROGRESS["chunking"], page_count=page_count)
        await self._update_row(paper_id, stage="embedding", progress=STAGE_PROGRESS["embedding"])

        try:
            async with self.session_factory() as db:
                doc = await self.ingestion_service.ingest_pdf_bytes(
                    paper_id=paper_id,
                    pdf_bytes=acquired.data,
                    title=eff.title or paper_id,
                    doi=eff.doi,
                    arxiv_id=eff.arxiv_id,
                    authors=eff.authors or None,
                    db=db,
                    extract_graph=False,
                )
                # Ensure canonical metadata hygiene on papers row
                if eff.title:
                    doc.title = eff.title
                if eff.authors:
                    doc.authors_json = eff.authors
                if eff.doi:
                    doc.doi = eff.doi
                if eff.arxiv_id:
                    doc.arxiv_id = eff.arxiv_id
                if eff.abstract and (not doc.abstract or len(eff.abstract) > len(doc.abstract)):
                    doc.abstract = eff.abstract
                meta = dict(doc.metadata_json or {})
                if eff.year is not None:
                    meta["year"] = eff.year
                if eff.pdf_url or acquired.url:
                    meta["pdf_url"] = eff.pdf_url or acquired.url
                if eff.openalex_id:
                    meta["openalex_id"] = eff.openalex_id
                doc.metadata_json = meta
                await db.commit()

                chunk_count = int(
                    (await db.execute(select(func.count(PaperChunkModel.id)).where(PaperChunkModel.paper_id == paper_id))).scalar_one() or 0
                )
                stored_pages = int(doc.page_count or page_count)
        except Exception as exc:
            logger.error("[IngestRunner] Store failed for '%s': %s\n%s", paper_id, exc, traceback.format_exc())
            await self._update_row(
                paper_id,
                status="failed",
                stage=None,
                error_code="parse_failed",
                error_message=str(exc)[:300],
                graph_state="skipped",
                finished_at=utcnow(),
            )
            await _invalidate_paper_caches(paper_id)
            return

        # Mark READY immediately before graph extraction so chat can use full text right away
        await self._update_row(
            paper_id,
            status="ready",
            stage=None,
            progress=STAGE_PROGRESS["ready"],
            chunk_count=chunk_count,
            page_count=stored_pages,
            error_code=None,
            error_message=None,
            graph_state="running",
            finished_at=utcnow(),
        )
        await _invalidate_paper_caches(paper_id)

        # Post-ready graph extraction (failure never downgrades ready)
        graph_ok = await self.graph_extractor_fn(paper_id, eff.title or paper_id, eff.authors or None, self.session_factory)
        await self._update_row(paper_id, graph_state="done" if graph_ok else "failed")


_runner_singleton: Optional[IngestRunner] = None


def get_ingest_runner() -> IngestRunner:
    global _runner_singleton
    if _runner_singleton is None:
        _runner_singleton = IngestRunner()
    return _runner_singleton
