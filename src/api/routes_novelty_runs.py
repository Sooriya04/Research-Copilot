"""
src/api/routes_novelty_runs.py
File use: FastAPI routes for Novelty Pipeline v2 runs and persisted ideas (/api/v1/novelty/*).
- POST /runs (SSE)
- GET /runs, GET /runs/{run_id}, DELETE /runs/{run_id}
- GET /ideas, POST /ideas/{run_id}/{idea_id}/recheck (SSE), PATCH /ideas/{run_id}/{idea_id}, DELETE /ideas/{run_id}/{idea_id}
"""

import asyncio
import json
from typing import List, Optional

from fastapi import APIRouter, Depends, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from src.chat.errors import ChatError, classify_provider_exception
from src.core.database import get_db
from src.novelty.ideation import MAX_IDEATION_PAPERS, VALID_STRATEGIES
from src.novelty.pipeline_v2 import (
    compute_stale_and_age,
    get_default_run_store,
    recheck_idea,
    run_novelty,
)
from src.novelty.pipeline_v2.service import is_run_locked
from src.novelty.sources import VALID_SOURCES
from src.papers.identity import resolve_paper

router = APIRouter(prefix="/api/v1/novelty", tags=["Novelty Runs v2"])


class NoveltyRunRequest(BaseModel):
    paper_ids: List[str] = Field(..., min_length=1, max_length=MAX_IDEATION_PAPERS)
    workspace_id: Optional[str] = None
    count: int = Field(default=8, ge=3, le=12)
    focus: Optional[str] = Field(default=None, max_length=300)
    strategies: Optional[List[str]] = None
    provider: Optional[str] = None
    model: Optional[str] = None
    judge_provider: Optional[str] = None
    judge_model: Optional[str] = None
    check_prior_art: bool = True
    recent_months: int = Field(default=12, ge=1, le=60)
    sources: Optional[List[str]] = None
    force: bool = False

    @model_validator(mode="after")
    def _validate(self) -> "NoveltyRunRequest":
        cleaned = [p.strip() for p in self.paper_ids if p and p.strip()]
        if not cleaned:
            raise ValueError("paper_ids must contain at least one non-empty id.")
        self.paper_ids = cleaned
        if self.strategies is not None:
            bad = [s for s in self.strategies if (s or "").strip().lower() not in VALID_STRATEGIES]
            if bad:
                raise ValueError(f"Unknown strategy(ies): {', '.join(bad)}")
            self.strategies = [s.strip().lower() for s in self.strategies]
        if self.sources is not None:
            bad_s = [s for s in self.sources if (s or "").strip().lower() not in VALID_SOURCES]
            if bad_s:
                raise ValueError(f"Unknown source(s): {', '.join(bad_s)}")
        return self


class RecheckRequest(BaseModel):
    provider: Optional[str] = None
    model: Optional[str] = None
    recent_months: Optional[int] = Field(default=None, ge=1, le=60)


class PatchIdeaNoteRequest(BaseModel):
    user_note: str = Field(..., max_length=2000)


def _err(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"code": code, "message": message}})


@router.post("/runs")
async def create_novelty_run_endpoint(
    req: NoveltyRunRequest,
    db: AsyncSession = Depends(get_db),
):
    resolved_any = False
    for pid in req.paper_ids:
        if await resolve_paper(db, pid, workspace_id=req.workspace_id) is not None:
            resolved_any = True
            break
    if not resolved_any:
        return _err(404, "paper_not_found", "None of the requested paper_ids could be resolved.")
    if is_run_locked(req.workspace_id, req.paper_ids):
        return _err(409, "busy", "Another novelty run is already active for this workspace or paper set.")

    queue: asyncio.Queue[Optional[tuple[str, dict]]] = asyncio.Queue()
    run_id_box: dict = {"id": None, "status": "failed"}

    async def _on_event(stage: str, payload: dict) -> None:
        if stage == "run" and payload.get("run_id"):
            run_id_box["id"] = payload["run_id"]
        await queue.put((stage, payload))

    async def _runner() -> None:
        try:
            res = await run_novelty(
                req.paper_ids,
                db=db,
                workspace_id=req.workspace_id,
                count=req.count,
                focus=req.focus,
                strategies=req.strategies,
                provider=req.provider,
                model=req.model,
                judge_provider=req.judge_provider,
                judge_model=req.judge_model,
                check_prior_art=req.check_prior_art,
                recent_months=req.recent_months,
                sources=req.sources,
                force=req.force,
                on_event=_on_event,
            )
            run_id_box["status"] = res.get("status", "completed")
            await queue.put(("done", {"status": run_id_box["status"], "run_id": run_id_box["id"]}))
        except asyncio.CancelledError:
            run_id_box["status"] = "cancelled"
            raise
        except ChatError as ce:
            await queue.put(("error", {"code": ce.code.value, "message": ce.message, "retryable": ce.retryable}))
            await queue.put(("done", {"status": "failed", "run_id": run_id_box["id"]}))
        except Exception as exc:
            ce = classify_provider_exception(exc, req.provider or "unknown")
            await queue.put(("error", {"code": ce.code.value, "message": ce.message, "retryable": ce.retryable}))
            await queue.put(("done", {"status": "failed", "run_id": run_id_box["id"]}))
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


@router.get("/runs")
async def list_novelty_runs_endpoint(
    workspace_id: Optional[str] = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
):
    store = get_default_run_store()
    runs = await store.list_runs(workspace_id=workspace_id, limit=limit, offset=offset)
    return {"runs": runs}


@router.get("/runs/{run_id}")
async def get_novelty_run_endpoint(
    run_id: str,
    db: AsyncSession = Depends(get_db),
):
    store = get_default_run_store()
    run_obj = await store.get_run(run_id)
    if run_obj is None:
        return _err(404, "not_found", f"Run '{run_id}' not found.")
    await compute_stale_and_age(db, run_obj["ideas"], workspace_id=run_obj.get("workspace_id"))
    return run_obj


@router.delete("/runs/{run_id}")
async def delete_novelty_run_endpoint(run_id: str):
    store = get_default_run_store()
    run_obj = await store.get_run(run_id)
    if run_obj is None:
        return _err(404, "not_found", f"Run '{run_id}' not found.")
    if run_obj["status"] == "running":
        return _err(409, "busy", "Cannot delete a run while it is running.")
    await store.delete_run(run_id)
    return {"deleted": True, "id": run_id}


@router.get("/ideas")
async def list_novelty_ideas_endpoint(
    workspace_id: Optional[str] = Query(default=None),
    verdict: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    store = get_default_run_store()
    ideas = await store.list_ideas(workspace_id=workspace_id, verdict=verdict, limit=limit)
    await compute_stale_and_age(db, ideas, workspace_id=workspace_id)
    return {"ideas": ideas}


@router.post("/ideas/{run_id}/{idea_id}/recheck")
async def recheck_idea_endpoint(
    run_id: str,
    idea_id: str,
    req: Optional[RecheckRequest] = None,
):
    body = req or RecheckRequest()
    store = get_default_run_store()
    run_obj = await store.get_run(run_id)
    if run_obj is None:
        return _err(404, "not_found", f"Run '{run_id}' not found.")
    if run_obj["status"] == "running":
        return _err(409, "busy", "Cannot recheck while run is running.")
    if await store.get_idea(run_id, idea_id) is None:
        return _err(404, "not_found", f"Idea '{idea_id}' not found.")

    queue: asyncio.Queue[Optional[tuple[str, dict]]] = asyncio.Queue()

    async def _on_event(stage: str, payload: dict) -> None:
        await queue.put((stage, payload))

    async def _runner() -> None:
        try:
            await recheck_idea(
                run_id,
                idea_id,
                provider=body.provider,
                model=body.model,
                recent_months=body.recent_months,
                on_event=_on_event,
                store=store,
            )
            await queue.put(("done", {"status": "completed", "run_id": run_id, "idea_id": idea_id}))
        except asyncio.CancelledError:
            raise
        except ChatError as ce:
            await queue.put(("error", {"code": ce.code.value, "message": ce.message, "retryable": ce.retryable}))
            await queue.put(("done", {"status": "error", "run_id": run_id, "idea_id": idea_id}))
        except Exception as exc:
            ce = classify_provider_exception(exc, body.provider or "unknown")
            await queue.put(("error", {"code": ce.code.value, "message": ce.message, "retryable": ce.retryable}))
            await queue.put(("done", {"status": "error", "run_id": run_id, "idea_id": idea_id}))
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


@router.patch("/ideas/{run_id}/{idea_id}")
async def patch_idea_note_endpoint(run_id: str, idea_id: str, req: PatchIdeaNoteRequest):
    store = get_default_run_store()
    ok = await store.patch_idea_note(run_id, idea_id, req.user_note)
    if not ok:
        return _err(404, "not_found", f"Idea '{idea_id}' not found.")
    return {"updated": True, "run_id": run_id, "id": idea_id}


@router.delete("/ideas/{run_id}/{idea_id}")
async def delete_idea_endpoint(run_id: str, idea_id: str):
    store = get_default_run_store()
    ok = await store.soft_delete_idea(run_id, idea_id)
    if not ok:
        return _err(404, "not_found", f"Idea '{idea_id}' not found.")
    return {"deleted": True, "run_id": run_id, "id": idea_id}
