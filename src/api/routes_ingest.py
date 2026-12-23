"""
src/api/routes_ingest.py
File use: Additive background PDF ingestion endpoints (enqueue, batch/single status, cancel, retry-failed, queue debug).
- POST /api/v1/papers/ingest: Enqueue up to 10 papers (202 with per-paper status; 429 when queue full).
- GET /api/v1/papers/ingest/status?ids=a,b,c: Batch status for up to 50 papers in request order (never 500).
- GET /api/v1/papers/{paper_id}/ingest-status: Single-paper status convenience.
- POST /api/v1/papers/{paper_id}/ingest: Single-paper background enqueue convenience (delegates legacy multipart/title payloads to routes_paper_rag).
- DELETE /api/v1/papers/ingest/{paper_id}: Cancel a queued/running job.
- POST /api/v1/papers/ingest/retry-failed: Re-enqueue failed rows (excluding abstract_only).
- GET /api/v1/papers/ingest/queue: Queue depth, worker count, and last 10 finished rows.

Note: POST /api/v1/library/papers intentionally does NOT auto-ingest; select/upload/chat are the triggers.
"""

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.database import get_db
from src.ingest.runner import IngestQueueFullError, derive_paper_state, get_ingest_runner

router = APIRouter(tags=["Paper Ingestion Jobs"])

MAX_ENQUEUE_BATCH = 10
MAX_STATUS_BATCH = 50


class IngestPaperItem(BaseModel):
    paper_id: str
    workspace_id: Optional[str] = None
    title: Optional[str] = None
    doi: Optional[str] = None
    arxiv_id: Optional[str] = None
    openalex_id: Optional[str] = None
    pdf_url: Optional[str] = None
    abstract: Optional[str] = None
    authors: Optional[List[str]] = None
    year: Optional[int] = None


class BatchIngestRequest(BaseModel):
    papers: List[IngestPaperItem] = Field(default_factory=list)
    force: bool = False


class SingleIngestRequest(BaseModel):
    workspace_id: Optional[str] = None
    title: Optional[str] = None
    doi: Optional[str] = None
    arxiv_id: Optional[str] = None
    openalex_id: Optional[str] = None
    pdf_url: Optional[str] = None
    abstract: Optional[str] = None
    authors: Optional[List[str]] = None
    year: Optional[int] = None
    force: bool = False


def _hint_from_item(item: IngestPaperItem) -> Optional[Dict[str, Any]]:
    data = {
        "title": item.title,
        "doi": item.doi,
        "arxiv_id": item.arxiv_id,
        "openalex_id": item.openalex_id,
        "pdf_url": item.pdf_url,
        "abstract": item.abstract,
        "authors": item.authors,
        "year": item.year,
    }
    return {k: v for k, v in data.items() if v is not None} or None


@router.post("/api/v1/papers/ingest")
@router.post("/papers/ingest")
async def enqueue_papers_ingest(req: BatchIngestRequest):
    """Enqueue 1..10 papers for background PDF ingestion."""
    if not req.papers:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="papers list cannot be empty.")
    if len(req.papers) > MAX_ENQUEUE_BATCH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"You can enqueue up to {MAX_ENQUEUE_BATCH} papers per call.",
        )

    runner = get_ingest_runner()
    results: List[Dict[str, Any]] = []
    for item in req.papers:
        try:
            res = await runner.enqueue(
                item.paper_id,
                workspace_id=item.workspace_id,
                hint_metadata=_hint_from_item(item),
                force=req.force,
            )
            results.append(res)
        except IngestQueueFullError as exc:
            return JSONResponse(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                content={"error": {"code": "queue_full", "message": str(exc)}, "results": results},
            )

    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content={"results": results})


@router.get("/api/v1/papers/ingest/status")
@router.get("/papers/ingest/status")
async def batch_ingest_status(
    ids: str = Query("", description="Comma-separated paper IDs (max 50)."),
    workspace_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
):
    """Return derived ingestion state for up to 50 papers in request order. Never 500."""
    raw_ids = [s.strip() for s in (ids or "").split(",") if s.strip()]
    if len(raw_ids) > MAX_STATUS_BATCH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Maximum {MAX_STATUS_BATCH} IDs allowed per status request.",
        )

    results: List[Dict[str, Any]] = []
    for pid in raw_ids:
        try:
            results.append(await derive_paper_state(db, pid, workspace_id=workspace_id))
        except Exception:
            results.append({
                "paper_id": pid,
                "canonical_id": pid,
                "state": "not_ingested",
                "stage": None,
                "progress": 0,
                "queued": False,
                "chunk_count": 0,
                "page_count": 0,
                "embedding_state": None,
                "graph_state": None,
                "error_code": None,
                "error_message": None,
            })
    return {"results": results}


@router.post("/api/v1/papers/ingest/retry-failed")
@router.post("/papers/ingest/retry-failed")
async def retry_failed_ingest():
    """Re-enqueue failed ingestion rows (excludes abstract_only)."""
    runner = get_ingest_runner()
    queued = await runner.retry_failed()
    return {"queued": queued}


@router.get("/api/v1/papers/ingest/queue")
@router.get("/papers/ingest/queue")
async def get_ingest_queue():
    """Debug endpoint reporting running/queued counts, worker count, and last 10 finished rows."""
    runner = get_ingest_runner()
    return await runner.get_queue_summary()


@router.delete("/api/v1/papers/ingest/{paper_id:path}")
@router.delete("/papers/ingest/{paper_id:path}")
async def cancel_paper_ingest(paper_id: str):
    """Cancel a queued job (marks failed/cancelled) or request a running job to stop after current stage."""
    runner = get_ingest_runner()
    res = await runner.cancel(paper_id)
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"No ingestion job found for '{paper_id}'.")
    return res


@router.get("/api/v1/papers/{paper_id}/ingest-status")
@router.get("/papers/{paper_id}/ingest-status")
async def single_paper_ingest_status(
    paper_id: str,
    workspace_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
):
    """Convenience single-paper ingestion status endpoint."""
    try:
        return await derive_paper_state(db, paper_id, workspace_id=workspace_id)
    except Exception:
        return {
            "paper_id": paper_id,
            "canonical_id": paper_id,
            "state": "not_ingested",
            "stage": None,
            "progress": 0,
            "queued": False,
            "chunk_count": 0,
            "page_count": 0,
            "embedding_state": None,
            "graph_state": None,
            "error_code": None,
            "error_message": None,
        }


@router.post("/api/v1/papers/{paper_id}/ingest")
@router.post("/papers/{paper_id}/ingest")
async def single_paper_ingest(
    paper_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Enqueue a single paper for background ingest; preserves legacy multipart/title sync ingest contract."""
    content_type = request.headers.get("content-type", "")
    if "multipart/form-data" in content_type:
        from src.api.routes_paper_rag import paper_rag_ingest_endpoint
        return await paper_rag_ingest_endpoint(paper_id=paper_id, request=request, db=db)

    try:
        body = await request.json()
    except Exception:
        body = {}

    if isinstance(body, dict) and "title" in body and "force" not in body and "workspace_id" not in body and "pdf_url" not in body:
        from src.api.routes_paper_rag import paper_rag_ingest_endpoint
        return await paper_rag_ingest_endpoint(paper_id=paper_id, request=request, db=db)

    req = SingleIngestRequest(**(body if isinstance(body, dict) else {}))
    item = IngestPaperItem(
        paper_id=paper_id,
        workspace_id=req.workspace_id,
        title=req.title,
        doi=req.doi,
        arxiv_id=req.arxiv_id,
        openalex_id=req.openalex_id,
        pdf_url=req.pdf_url,
        abstract=req.abstract,
        authors=req.authors,
        year=req.year,
    )
    runner = get_ingest_runner()
    try:
        res = await runner.enqueue(
            paper_id,
            workspace_id=req.workspace_id,
            hint_metadata=_hint_from_item(item),
            force=req.force,
        )
    except IngestQueueFullError as exc:
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"error": {"code": "queue_full", "message": str(exc)}},
        )
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=res)
