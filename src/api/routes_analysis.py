"""
src/api/routes_analysis.py
File use: FastAPI router for structured 8-field Paper Analysis endpoints (/api/v1/papers/analysis & /api/v1/papers/{paper_id}/analysis).
- GET /api/v1/papers/analysis?ids=a,b,c: Batch fetch stored analyses (max 20, alias-resolved, stale detection, never 500).
- POST /api/v1/papers/{paper_id}/analysis: SSE stream running per-field extraction (404 paper_not_found, 400 invalid_request, 409 busy).
- DELETE /api/v1/papers/{paper_id}/analysis: Delete stored rows for a clean re-run (200 {"deleted": n}).
"""

import asyncio
import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from src.analysis.constants import FIELD_KEYS, VALID_ANALYSIS_MODES, compute_source_fingerprint
from src.analysis.service import (
    acquire_paper_analysis_lock,
    analyze_paper_stream,
    is_analysis_stale,
    release_paper_analysis_lock,
)
from src.chat.errors import ChatError, ChatErrorCode, classify_provider_exception
from src.core.database import get_db
from src.core.logger import logger
from src.core.models import PaperAnalysisModel, PaperChunkModel
from src.papers.identity import resolve_paper
from src.rag.retriever import HybridRetriever

router = APIRouter(prefix="/api/v1/papers", tags=["Paper Analysis"])

MAX_ANALYSIS_BATCH = 20
_DEFAULT_RETRIEVER = HybridRetriever()
_EARLY_START_TIMEOUT_S = 5.0
_EARLY_DISCONNECT_POLL_S = 0.25


class PaperAnalysisRequest(BaseModel):
    provider: Optional[str] = None
    model: Optional[str] = None
    fields: Optional[List[str]] = None
    force: bool = False
    workspace_id: Optional[str] = None
    mode: Optional[str] = None


def _err_json(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"code": code, "message": message}})


@router.get("/analysis")
async def get_papers_analysis(
    ids: str = Query(default="", description="Comma-separated paper IDs (max 20)"),
    workspace_id: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Batch read stored analyses for up to 20 papers in request order. Never 500."""
    raw_ids = [s.strip() for s in (ids or "").split(",") if s.strip()][:MAX_ANALYSIS_BATCH]
    empty_fields: Dict[str, Any] = {k: None for k in FIELD_KEYS}
    if not raw_ids:
        return {"results": []}

    resolved_map: Dict[str, Any] = {}
    for req_id in raw_ids:
        if req_id in resolved_map:
            continue
        try:
            resolved_map[req_id] = await resolve_paper(db, req_id, workspace_id=workspace_id)
        except Exception as exc:
            logger.debug("[PaperAnalysis] GET resolve error for '%s': %s", req_id, exc)
            resolved_map[req_id] = None

    canonical_ids = list({r.canonical_id for r in resolved_map.values() if r is not None})
    chunks_by_paper: Dict[str, List[str]] = {}
    analyses_by_paper: Dict[str, Dict[str, PaperAnalysisModel]] = {}

    if canonical_ids:
        try:
            chunk_rows = (
                await db.execute(
                    select(PaperChunkModel.paper_id, PaperChunkModel.id).where(
                        PaperChunkModel.paper_id.in_(canonical_ids)
                    )
                )
            ).all()
            for pid, cid in chunk_rows:
                chunks_by_paper.setdefault(pid, []).append(cid)

            analysis_rows = (
                await db.execute(
                    select(PaperAnalysisModel).where(PaperAnalysisModel.paper_id.in_(canonical_ids))
                )
            ).scalars().all()
            for row in analysis_rows:
                analyses_by_paper.setdefault(row.paper_id, {})[row.field] = row
        except Exception as exc:
            logger.debug("[PaperAnalysis] GET batch query error: %s", exc)
            return {
                "results": [
                    {
                        "paper_id": req_id,
                        "canonical_id": req_id,
                        "title": None,
                        "evidence_level": None,
                        "stale": False,
                        "fields": dict(empty_fields),
                    }
                    for req_id in raw_ids
                ]
            }

    results: List[Dict[str, Any]] = []
    for req_id in raw_ids:
        resolved = resolved_map.get(req_id)
        if resolved is None:
            results.append({
                "paper_id": req_id,
                "canonical_id": req_id,
                "title": None,
                "evidence_level": None,
                "stale": False,
                "fields": dict(empty_fields),
            })
            continue

        canonical_id = resolved.canonical_id
        title = resolved.title
        chunk_ids = chunks_by_paper.get(canonical_id)
        if chunk_ids:
            cur_level = "full_text"
            cur_fp = compute_source_fingerprint(chunk_ids, is_abstract_only=False)
        else:
            cur_level = "abstract_only" if (resolved.abstract or "").strip() else "title_only"
            cur_fp = "abstract"

        by_field = analyses_by_paper.get(canonical_id, {})
        stale = False
        fields_out: Dict[str, Any] = {}
        stored_level: Optional[str] = None
        for fk in FIELD_KEYS:
            row = by_field.get(fk)
            if row is None:
                fields_out[fk] = None
                continue
            if stored_level is None and row.evidence_level:
                stored_level = row.evidence_level
            if is_analysis_stale(row, current_fingerprint=cur_fp, current_evidence_level=cur_level):
                stale = True
            fields_out[fk] = {
                "status": row.status,
                "summary": row.summary,
                "detail": row.detail,
                "citations": row.citations_json or [],
                "error_code": row.error_code,
                "evidence_level": row.evidence_level,
                "provider": row.provider,
                "model": row.model,
            }

        results.append({
            "paper_id": req_id,
            "canonical_id": canonical_id,
            "title": title,
            "evidence_level": stored_level or cur_level,
            "stale": stale,
            "fields": fields_out,
        })

    return {"results": results}


@router.post("/{paper_id:path}/analysis")
async def run_paper_analysis(
    paper_id: str,
    request: Request,
    req: Optional[PaperAnalysisRequest] = None,
    db: AsyncSession = Depends(get_db),
):
    """Stream 8-field Paper Analysis extraction via SSE."""
    body = req or PaperAnalysisRequest()
    if body.mode is not None and body.mode.strip().lower() not in VALID_ANALYSIS_MODES:
        return _err_json(
            400,
            ChatErrorCode.invalid_request.value,
            f"Unknown analysis mode '{body.mode}'. Valid modes: {', '.join(VALID_ANALYSIS_MODES)}",
        )
    # Validate requested fields
    target_fields = list(body.fields) if body.fields else list(FIELD_KEYS)
    unknown_fields = [f for f in target_fields if f not in FIELD_KEYS]
    if unknown_fields:
        return _err_json(
            400,
            ChatErrorCode.invalid_request.value,
            f"Unknown analysis field(s): {', '.join(unknown_fields)}",
        )
    # Deduplicate preserving order
    deduped_fields: List[str] = []
    seen_f: set[str] = set()
    for f in target_fields:
        if f not in seen_f:
            seen_f.add(f)
            deduped_fields.append(f)

    resolved = await resolve_paper(db, paper_id, workspace_id=body.workspace_id)
    if resolved is None:
        return _err_json(
            404,
            "paper_not_found",
            f"Paper '{paper_id}' could not be found in your library or workspace.",
        )

    canonical_id = resolved.canonical_id
    if not acquire_paper_analysis_lock(canonical_id):
        return _err_json(
            409,
            "busy",
            f"Analysis is already running for paper '{canonical_id}'.",
        )

    # Resolve provider once before streaming
    try:
        from src.api.routes_chat import _resolve_chat_provider
        provider_id, model_name, provider = await _resolve_chat_provider(body.provider, body.model)
    except ChatError as chat_err:
        release_paper_analysis_lock(canonical_id)
        return _err_json(chat_err.http_status or 400, chat_err.code.value, chat_err.message)
    except Exception as exc:
        release_paper_analysis_lock(canonical_id)
        chat_err = classify_provider_exception(exc, body.provider or "unknown")
        return _err_json(chat_err.http_status or 502, chat_err.code.value, chat_err.message)

    started = False
    released = False

    def _release_once() -> None:
        nonlocal released
        if not released:
            released = True
            release_paper_analysis_lock(canonical_id)

    async def _early_disconnect_guard() -> None:
        """Release the per-paper lock if the client disconnects before streaming starts."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _EARLY_START_TIMEOUT_S
        try:
            while not started and not released:
                try:
                    if await request.is_disconnected():
                        logger.debug("[PaperAnalysis] Early disconnect before stream start for '%s'", canonical_id)
                        _release_once()
                        return
                except Exception:
                    pass
                remaining = deadline - loop.time()
                if remaining <= 0:
                    if not started:
                        logger.debug("[PaperAnalysis] Stream did not start in time for '%s'; releasing lock", canonical_id)
                        _release_once()
                    return
                await asyncio.sleep(min(_EARLY_DISCONNECT_POLL_S, remaining))
        except asyncio.CancelledError:
            return

    guard_task = asyncio.create_task(_early_disconnect_guard())

    async def event_generator():
        nonlocal started
        if released:
            return
        started = True
        guard_task.cancel()
        try:
            async for event_name, payload in analyze_paper_stream(
                db=db,
                canonical_id=canonical_id,
                paper_title=resolved.title or paper_id,
                abstract_text=resolved.abstract or "",
                fields=deduped_fields,
                force=body.force,
                provider_id=provider_id,
                model_name=model_name,
                provider=provider,
                retriever=_DEFAULT_RETRIEVER,
                workspace_id=body.workspace_id,
                mode=body.mode,
            ):
                yield {"event": event_name, "data": json.dumps(payload)}
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            chat_err = classify_provider_exception(exc, provider_id)
            yield {
                "event": "error",
                "data": json.dumps({
                    "code": chat_err.code.value,
                    "message": chat_err.message,
                    "retryable": chat_err.retryable,
                }),
            }
            yield {
                "event": "done",
                "data": json.dumps({
                    "status": "error",
                    "fields_done": 0,
                    "fields_failed": 0,
                    "evidence_level": "abstract_only",
                    "provider": provider_id,
                    "model": model_name,
                }),
            }
        finally:
            _release_once()

    return EventSourceResponse(event_generator())


@router.delete("/{paper_id:path}/analysis")
async def delete_paper_analysis(
    paper_id: str,
    workspace_id: Optional[str] = Query(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Clear stored analysis rows for a paper (clean re-run)."""
    canonical_id = paper_id
    try:
        resolved = await resolve_paper(db, paper_id, workspace_id=workspace_id)
        if resolved is not None:
            canonical_id = resolved.canonical_id
    except Exception as exc:
        logger.warning("[PaperAnalysis] Failed to resolve paper '%s' on delete: %s", paper_id, exc)

    if not acquire_paper_analysis_lock(canonical_id):
        return _err_json(
            409,
            "busy",
            f"Analysis is currently running for paper '{canonical_id}'.",
        )

    try:
        res = await db.execute(
            delete(PaperAnalysisModel).where(PaperAnalysisModel.paper_id == canonical_id)
        )
        await db.commit()
        return {"deleted": int(res.rowcount or 0)}
    finally:
        release_paper_analysis_lock(canonical_id)
