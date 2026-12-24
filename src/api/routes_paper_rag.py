from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from src.core.database import get_db
from src.core.models import PaperChunkModel, PaperDocumentModel
from src.rag.active_cache import get_active_paper_cache
from src.rag.ingestion import (
    CHUNK_STREAM_SIZE,
    MAX_IN_MEMORY_PDF_SIZE,
    PaperIngestionService,
    stream_upload_to_spooled_buffer,
)
from src.rag.service import PaperRAGResponse, PaperRAGService
from src.rag.graph_store import PaperGraphStore

router = APIRouter(tags=["Paper RAG Pipeline"])
rag_service = PaperRAGService()
ingestion_service = PaperIngestionService()
active_cache = get_active_paper_cache()
graph_store = PaperGraphStore()


class PaperChatRequest(BaseModel):
    question: str
    top_k: Optional[int] = None
    model: Optional[str] = None
    mode: Optional[str] = "auto"  # "auto" | "paper" | "research"


class PaperIngestPayload(BaseModel):
    title: str
    abstract: Optional[str] = ""
    pages: Optional[List[Dict[str, Any]]] = None  # [{"page_number": 1, "text": "..."}]
    doi: Optional[str] = None
    arxiv_id: Optional[str] = None
    authors: Optional[List[str]] = None


class PaperStatusResponse(BaseModel):
    paper_id: str
    is_indexed: bool
    title: Optional[str] = None
    page_count: int = 0
    chunk_count: int = 0


@router.get("/api/v1/papers/resolve")
@router.get("/papers/resolve")
async def resolve_paper_endpoint(
    id: str,
    workspace_id: Optional[str] = None,
    db: AsyncSession = Depends(get_db),
):
    """Resolve any paper identifier (OpenAlex, arXiv, DOI, upload slug/hash) across all local tables."""
    from src.papers.identity import resolve_paper

    try:
        resolved = await resolve_paper(db, id, workspace_id=workspace_id)
    except Exception:
        resolved = None

    if resolved is None:
        return {
            "found": False,
            "canonical_id": None,
            "title": None,
            "state": None,
            "source": None,
            "ids": {"doi": None, "arxiv_id": None, "openalex_id": None},
        }

    return {
        "found": True,
        "canonical_id": resolved.canonical_id,
        "title": resolved.title,
        "state": resolved.state,
        "source": resolved.source,
        "ids": {
            "doi": resolved.doi,
            "arxiv_id": resolved.arxiv_id,
            "openalex_id": resolved.openalex_id,
        },
    }


@router.post("/api/v1/papers/{paper_id}/chat", response_model=PaperRAGResponse)
@router.post("/papers/{paper_id}/chat", response_model=PaperRAGResponse)
async def paper_rag_chat_endpoint(
    paper_id: str,
    req: PaperChatRequest,
    db: AsyncSession = Depends(get_db),
):
    """Answer questions grounded in the paper using hybrid retrieval (Vector + BM25) and local Ollama / Frontier LLM."""
    if not req.question or not req.question.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Question cannot be empty.",
        )

    response = await rag_service.answer_question(
        paper_id=paper_id,
        question=req.question.strip(),
        db=db,
        top_k=req.top_k,
        llm_model=req.model,
        mode=req.mode or "auto",
    )
    return response


@router.post("/api/v1/papers/{paper_id}/research", response_model=PaperRAGResponse)
@router.post("/papers/{paper_id}/research", response_model=PaperRAGResponse)
async def paper_research_endpoint(
    paper_id: str,
    req: PaperChatRequest,
    db: AsyncSession = Depends(get_db),
):
    """Deep research endpoint explicitly running Research Mode (Paper + Knowledge Graph + Searqon External Web)."""
    if not req.question or not req.question.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Question cannot be empty.",
        )

    response = await rag_service.answer_question(
        paper_id=paper_id,
        question=req.question.strip(),
        db=db,
        top_k=req.top_k,
        llm_model=req.model,
        mode="research",
    )
    return response


@router.post("/api/v1/papers/{paper_id}/ingest")
@router.post("/papers/{paper_id}/ingest")
async def paper_rag_ingest_endpoint(
    paper_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Ingest a research paper (PDF or structured text) into SQLite chunks and embeddings."""
    content_type = request.headers.get("content-type", "")

    if "multipart/form-data" in content_type:
        form = await request.form()
        file = form.get("file")
        title = form.get("title")
        if file and hasattr(file, "read"):
            spooled = await stream_upload_to_spooled_buffer(
                file=file,
                threshold=MAX_IN_MEMORY_PDF_SIZE,
                chunk_size=CHUNK_STREAM_SIZE,
            )
            with spooled:
                spooled.seek(0, 2)
                file_size = spooled.tell()
                spooled.seek(0)
                if file_size < 100:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Uploaded PDF file is empty or corrupted.",
                    )
                filename = getattr(file, "filename", "document.pdf") or "document.pdf"
                paper_doc = await ingestion_service.ingest_pdf_bytes(
                    paper_id=paper_id,
                    pdf_bytes=spooled,
                    title=str(title) if title else filename.replace(".pdf", ""),
                    db=db,
                )
                return {
                    "status": "success",
                    "paper_id": paper_doc.id,
                    "title": paper_doc.title,
                    "page_count": paper_doc.page_count,
                    "message": "PDF successfully ingested, chunked, and embedded.",
                }
    else:
        try:
            body = await request.json()
        except Exception:
            body = {}

        if body and "title" in body:
            payload = PaperIngestPayload(**body)
            pages = payload.pages or [{"page_number": 1, "text": f"{payload.title}\n\n{payload.abstract}"}]
            paper_doc = await ingestion_service.ingest_document(
                paper_id=paper_id,
                title=payload.title,
                pages=pages,
                abstract=payload.abstract or "",
                authors=payload.authors,
                doi=payload.doi,
                arxiv_id=payload.arxiv_id,
                db=db,
            )
            return {
                "status": "success",
                "paper_id": paper_doc.id,
                "title": paper_doc.title,
                "page_count": paper_doc.page_count,
                "message": "Document successfully ingested, chunked, and embedded.",
            }

    # If neither file nor payload, attempt auto-indexing from existing paper_cache
    indexed = await ingestion_service.ensure_paper_indexed(paper_id, db)
    if indexed:
        return {
            "status": "success",
            "paper_id": paper_id,
            "message": "Paper discovered in cache and indexed into RAG chunks.",
        }

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="Please provide a PDF file or document payload to ingest.",
    )


@router.get("/api/v1/papers/{paper_id}/status", response_model=PaperStatusResponse)
@router.get("/papers/{paper_id}/status", response_model=PaperStatusResponse)
async def paper_rag_status_endpoint(
    paper_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Inspect whether a paper is indexed with chunks and embeddings."""
    doc_res = await db.execute(select(PaperDocumentModel).where(PaperDocumentModel.id == paper_id))
    doc = doc_res.scalar_one_or_none()

    chunk_res = await db.execute(select(PaperChunkModel).where(PaperChunkModel.paper_id == paper_id))
    chunks = chunk_res.scalars().all()

    return PaperStatusResponse(
        paper_id=paper_id,
        is_indexed=len(chunks) > 0,
        title=doc.title if doc else None,
        page_count=doc.page_count if doc else (max([c.page_number for c in chunks], default=0)),
        chunk_count=len(chunks),
    )


@router.get("/api/v1/papers/{paper_id}/chunks")
@router.get("/papers/{paper_id}/chunks")
async def paper_rag_get_chunks_endpoint(
    paper_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Inspect extracted chunks for a paper."""
    chunk_res = await db.execute(
        select(PaperChunkModel)
        .where(PaperChunkModel.paper_id == paper_id)
        .order_by(PaperChunkModel.chunk_index)
    )
    chunks = chunk_res.scalars().all()
    return {
        "paper_id": paper_id,
        "count": len(chunks),
        "chunks": [
            {
                "chunk_id": c.id,
                "chunk_index": c.chunk_index,
                "page_number": c.page_number,
                "section": c.section,
                "token_count": c.token_count,
                "content_preview": c.content[:200],
                "has_embedding": c.embedding_json is not None,
            }
            for c in chunks
        ],
    }


@router.post("/api/v1/papers/{paper_id}/activate")
@router.post("/papers/{paper_id}/activate")
async def activate_paper_endpoint(
    paper_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Mark a research paper as active and load its context & chunks into Redis."""
    # Ensure paper is indexed in SQLite first
    await ingestion_service.ensure_paper_indexed(paper_id, db)
    loaded = await active_cache.load_paper(paper_id, db)
    if not loaded:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Paper '{paper_id}' not found in SQLite repository.",
        )
    return {
        "paper_id": paper_id,
        "status": "active",
        "cached": True,
        "title": loaded.get("title"),
        "page_count": loaded.get("page_count", 1),
    }


@router.get("/api/v1/papers/{paper_id}/cache")
@router.get("/papers/{paper_id}/cache")
async def get_paper_cache_endpoint(paper_id: str):
    """Inspect active paper cache status and TTL in Redis."""
    status_info = await active_cache.get_cache_status(paper_id)
    return status_info


@router.delete("/api/v1/papers/{paper_id}/cache")
@router.delete("/papers/{paper_id}/cache")
async def invalidate_paper_cache_endpoint(paper_id: str):
    """Evict active paper context and chunks from Redis."""
    evicted = await active_cache.invalidate_paper(paper_id)
    return {
        "paper_id": paper_id,
        "status": "invalidated",
        "evicted": evicted,
    }


@router.get("/api/v1/papers/active")
@router.get("/papers/active")
async def get_active_paper_endpoint():
    """Retrieve currently active paper ID."""
    active_id = await active_cache.get_active_paper_id()
    return {"active_paper_id": active_id}


@router.get("/api/v1/papers/{paper_id}/graph")
@router.get("/papers/{paper_id}/graph")
async def get_paper_graph_endpoint(
    paper_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Retrieve the paper knowledge graph (nodes and edges) for interactive visualization."""
    return await graph_store.get_graph(paper_id, db)


class BulkReembedRequest(BaseModel):
    scope: str = "stale"


@router.get("/api/v1/rag/embedding-status")
@router.get("/rag/embedding-status")
async def get_embedding_status_endpoint(
    db: AsyncSession = Depends(get_db),
):
    """Honest embedder health + corpus embedding coverage. Never returns 500."""
    from src.rag.embeddings import get_embedding_provider
    from src.rag.reembed import get_reembed_stats

    provider = get_embedding_provider()
    try:
        health = await provider.health()
        embedder_info = health.to_dict()
    except Exception as exc:
        embedder_info = {
            "available": False,
            "model": getattr(provider, "model", None) or getattr(provider, "model_name", None) or "unknown",
            "dim": getattr(provider, "dim", None),
            "last_error": {"reason": "unreachable", "message": str(exc)[:200]},
            "checked_at": None,
        }

    try:
        doc_rows = (await db.execute(select(PaperDocumentModel.embedding_state))).scalars().all()
        paper_counts = {"full": 0, "lexical_only": 0, "partial": 0, "none": 0}
        for state in doc_rows:
            if state in paper_counts:
                paper_counts[state] += 1
            else:
                paper_counts["none"] += 1

        chunk_rows = (
            await db.execute(
                select(PaperChunkModel.embedding_json, PaperChunkModel.embedding_model)
            )
        ).all()
        current_model = embedder_info.get("model")
        total_chunks = len(chunk_rows)
        embedded_chunks = 0
        legacy_chunks = 0
        missing_chunks = 0
        for emb_json, emb_model in chunk_rows:
            if not emb_json:
                missing_chunks += 1
            elif emb_model == "legacy-unverified":
                legacy_chunks += 1
            elif emb_model == current_model:
                embedded_chunks += 1
            else:
                legacy_chunks += 1

        return {
            "embedder": embedder_info,
            "papers": paper_counts,
            "chunks": {
                "total": total_chunks,
                "embedded": embedded_chunks,
                "legacy_unverified": legacy_chunks,
                "missing": missing_chunks,
            },
            "reembed": get_reembed_stats(),
        }
    except Exception:
        return {"embedder": embedder_info}


@router.post("/api/v1/papers/{paper_id}/reembed")
@router.post("/papers/{paper_id}/reembed")
async def reembed_paper_endpoint(
    paper_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Queue a background re-embed for a single paper."""
    from src.rag.embeddings import get_embedding_provider
    from src.rag.reembed import schedule_reembed_paper

    chunk_check = await db.execute(
        select(PaperChunkModel.id).where(PaperChunkModel.paper_id == paper_id).limit(1)
    )
    if chunk_check.scalar_one_or_none() is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Paper '{paper_id}' has no indexed chunks to re-embed.",
        )

    provider = get_embedding_provider()
    health = await provider.health()
    if not health.available:
        msg = (health.last_error or {}).get("message") or "Embedding provider unavailable."
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"error": {"code": "provider_unavailable", "message": msg}},
        )

    queued = schedule_reembed_paper(paper_id, respect_cooldown=False)
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={"queued": True, "already_queued": not queued, "paper_id": paper_id},
    )


@router.post("/api/v1/rag/reembed")
@router.post("/rag/reembed")
async def bulk_reembed_endpoint(
    req: BulkReembedRequest,
):
    """Queue background re-embeds for stale/unverified/lexical_only papers."""
    from src.rag.embeddings import get_embedding_provider
    from src.rag.reembed import queue_stale_reembeds

    if req.scope != "stale":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only scope='stale' is supported.",
        )

    provider = get_embedding_provider()
    health = await provider.health()
    if not health.available:
        msg = (health.last_error or {}).get("message") or "Embedding provider unavailable."
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"error": {"code": "provider_unavailable", "message": msg}},
        )

    queued = await queue_stale_reembeds()
    return {"queued": queued, "scope": req.scope}


@router.post("/api/v1/rag/backfill-blobs")
@router.post("/rag/backfill-blobs")
async def backfill_blobs_endpoint():
    """Idempotently convert chunks.embedding_json -> embedding_blob (skips legacy-unverified)."""
    from src.rag.vecstore import backfill_blobs
    return await backfill_blobs()


@router.post("/api/v1/workspaces/{workspace_id}/activate")
@router.post("/workspaces/{workspace_id}/activate")
async def activate_workspace_endpoint(workspace_id: str):
    """Mark a workspace active and sequentially warm its PaperIndex entries in the background."""
    from src.rag.warmup import get_warmup_manager
    res = await get_warmup_manager().activate(workspace_id)
    return JSONResponse(status_code=status.HTTP_202_ACCEPTED, content=res)


@router.get("/api/v1/rag/cache-status")
@router.get("/rag/cache-status")
async def get_rag_cache_status_endpoint():
    """Report in-process index LRU stats, Redis binary cache/breaker state, active workspace warm-up, and blob backfill remaining. Never 500."""
    from src.rag.index_cache import get_index_cache
    from src.rag.vecstore import count_remaining_backfill
    from src.rag.warmup import get_warmup_manager

    try:
        mem_stats = get_index_cache().stats()
    except Exception:
        mem_stats = {"papers": 0, "bytes": 0, "budget_bytes": 0, "hits": 0, "misses": 0, "evictions": 0}

    redis_info: Dict[str, Any] = {"available": False, "breaker": "open", "binary_keys": 0, "last_error": None}
    try:
        mgr = active_cache._redis_manager
        ping_ok = await mgr.ping_with_cache(ttl_s=2.0)
        st = mgr.get_status()
        binary_keys = 0
        if ping_ok:
            bin_cli = await active_cache.get_binary_client()
            if bin_cli and hasattr(bin_cli, "scan_iter"):
                async for _ in bin_cli.scan_iter(match="paper:*:emb:*"):
                    binary_keys += 1
        redis_info = {
            "available": bool(ping_ok),
            "breaker": st.get("breaker", "open"),
            "binary_keys": binary_keys,
            "last_error": st.get("last_error"),
        }
    except Exception as exc:
        redis_info["last_error"] = str(exc)[:180]

    try:
        ws_info = get_warmup_manager().status()
    except Exception:
        ws_info = {"id": None, "warmed": 0, "total": 0, "running": False, "last_warm_ms": None}

    try:
        remaining = await count_remaining_backfill()
    except Exception:
        remaining = 0

    return {
        "memory": mem_stats,
        "redis": redis_info,
        "active_workspace": ws_info,
        "backfill": {"remaining": remaining},
    }

