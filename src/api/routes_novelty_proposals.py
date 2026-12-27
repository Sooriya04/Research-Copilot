"""
src/api/routes_novelty_proposals.py
File use: FastAPI routes for versioned expanded research proposals (/api/v1/novelty/*).
- POST /ideas/{run_id}/{idea_id}/expand (SSE)
- GET /proposals/{run_id}/{idea_id}?version=
- PUT /proposals/{run_id}/{idea_id}
- DELETE /proposals/{run_id}/{idea_id}
- GET /proposals/{run_id}/{idea_id}/export.md
"""

import asyncio
import json
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from src.chat.errors import ChatError, classify_provider_exception
from src.core.database import get_db
from src.novelty.pipeline_v2 import get_default_run_store
from src.novelty.proposals import (
    edit_proposal,
    expand_idea,
    get_default_proposal_store,
    get_proposal_with_stale,
    render_proposal_markdown,
)
from src.novelty.proposals.service import is_expand_locked

router = APIRouter(prefix="/api/v1/novelty", tags=["Novelty Proposals v2"])


class ExpandIdeaRequest(BaseModel):
    provider: Optional[str] = None
    model: Optional[str] = None
    force: bool = False
    include_fulltext: bool = True


class EditProposalRequest(BaseModel):
    sections: Dict[str, Any]
    base_version: int


def _err(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"code": code, "message": message}})


@router.post("/ideas/{run_id}/{idea_id}/expand")
async def expand_idea_endpoint(
    run_id: str,
    idea_id: str,
    req: Optional[ExpandIdeaRequest] = None,
    db: AsyncSession = Depends(get_db),
):
    body = req or ExpandIdeaRequest()
    r_store = get_default_run_store()
    run_obj = await r_store.get_run(run_id)
    if run_obj is None:
        return _err(404, "not_found", f"Run '{run_id}' not found.")
    if run_obj["status"] == "running":
        return _err(409, "busy", "Cannot expand while run is running.")
    if await r_store.get_idea(run_id, idea_id) is None:
        return _err(404, "not_found", f"Idea '{idea_id}' not found.")
    if is_expand_locked(run_id, idea_id):
        return _err(409, "busy", "Proposal expansion already in progress.")

    queue: asyncio.Queue[Optional[tuple[str, dict]]] = asyncio.Queue()

    async def _on_event(stage: str, payload: dict) -> None:
        await queue.put((stage, payload))

    async def _runner() -> None:
        try:
            saved = await expand_idea(
                run_id,
                idea_id,
                db=db,
                provider=body.provider,
                model=body.model,
                force=body.force,
                include_fulltext=body.include_fulltext,
                on_event=_on_event,
            )
            await queue.put(("done", {"status": saved.get("status", "done"), "version": saved.get("version")}))
        except asyncio.CancelledError:
            raise
        except ChatError as ce:
            if ce.http_status == 409:
                await queue.put(("error", {"code": "busy", "message": ce.message, "retryable": True}))
            else:
                await queue.put(("error", {"code": ce.code.value, "message": ce.message, "retryable": ce.retryable}))
            await queue.put(("done", {"status": "failed", "version": None}))
        except Exception as exc:
            ce = classify_provider_exception(exc, body.provider or "unknown")
            await queue.put(("error", {"code": ce.code.value, "message": ce.message, "retryable": ce.retryable}))
            await queue.put(("done", {"status": "failed", "version": None}))
        finally:
            await queue.put(None)

    async def event_generator():
        task = asyncio.create_task(_runner())
        try:
            while True:
                item = await queue.get()
                if item is None:
                    break
                ev_name, ev_data = item
                yield {"event": ev_name, "data": json.dumps(ev_data)}
        except asyncio.CancelledError:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            raise
        finally:
            if not task.done():
                task.cancel()

    return EventSourceResponse(event_generator())


@router.get("/proposals/{run_id}/{idea_id}")
async def get_proposal_endpoint(
    run_id: str,
    idea_id: str,
    version: Optional[int] = Query(default=None, ge=1),
    db: AsyncSession = Depends(get_db),
):
    rec = await get_proposal_with_stale(run_id, idea_id, db=db, version=version)
    if rec is None:
        return _err(404, "not_found", "Proposal not found.")
    return rec


@router.put("/proposals/{run_id}/{idea_id}")
async def edit_proposal_endpoint(
    run_id: str,
    idea_id: str,
    req: EditProposalRequest,
):
    try:
        return await edit_proposal(
            run_id,
            idea_id,
            sections=req.sections,
            base_version=req.base_version,
        )
    except ChatError as ce:
        return _err(ce.http_status or 400, ce.code.value, ce.message)


@router.delete("/proposals/{run_id}/{idea_id}")
async def delete_proposal_endpoint(run_id: str, idea_id: str):
    deleted = await get_default_proposal_store().delete_all_for_idea(run_id, idea_id)
    if deleted == 0:
        return _err(404, "not_found", "Proposal not found.")
    return {"deleted": True, "count": deleted}


@router.get("/proposals/{run_id}/{idea_id}/export.md")
async def export_proposal_md_endpoint(run_id: str, idea_id: str):
    rec = await get_default_proposal_store().get_version(run_id, idea_id)
    if rec is None:
        return _err(404, "not_found", "Proposal not found.")
    idea_row = await get_default_run_store().get_idea(run_id, idea_id)
    closest = ((idea_row or {}).get("verdict") or {}).get("closest") or []
    md = render_proposal_markdown(
        rec["proposal"],
        closest_papers=closest,
        model=rec.get("model"),
        created_at=rec.get("created_at"),
    )
    return PlainTextResponse(content=md, media_type="text/markdown; charset=utf-8")
