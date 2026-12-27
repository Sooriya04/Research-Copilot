"""
src/api/routes_ideation.py
File use: FastAPI SSE endpoint for Paper-Analysis-grounded Idea Generation (Task 3 of 8).
- POST /api/v1/novelty/ideas/generate: streams status, analysis, result, error (fatal), done.
"""

import asyncio
import json
from typing import List, Optional

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from src.chat.errors import ChatError, classify_provider_exception
from src.core.database import get_db
from src.novelty.ideation import MAX_IDEATION_PAPERS, VALID_STRATEGIES, generate_ideas
from src.papers.identity import resolve_paper

router = APIRouter(prefix="/api/v1/novelty/ideas", tags=["Novelty Ideation"])


class IdeationRequest(BaseModel):
    paper_ids: List[str] = Field(..., min_length=1, max_length=MAX_IDEATION_PAPERS)
    count: int = Field(default=8, ge=3, le=12)
    focus: Optional[str] = Field(default=None, max_length=300)
    strategies: Optional[List[str]] = None
    provider: Optional[str] = None
    model: Optional[str] = None
    ensure_analysis: bool = True
    force: bool = False
    workspace_id: Optional[str] = None

    @model_validator(mode="after")
    def _validate(self) -> "IdeationRequest":
        cleaned = [p.strip() for p in self.paper_ids if p and p.strip()]
        if not cleaned:
            raise ValueError("paper_ids must contain at least one non-empty id.")
        self.paper_ids = cleaned
        if self.strategies is not None:
            bad = [s for s in self.strategies if (s or "").strip().lower() not in VALID_STRATEGIES]
            if bad:
                raise ValueError(f"Unknown strategy(ies): {', '.join(bad)}. Valid: {', '.join(VALID_STRATEGIES)}")
            self.strategies = [s.strip().lower() for s in self.strategies]
        return self


@router.post("/generate")
async def generate_ideas_endpoint(
    req: IdeationRequest,
    db: AsyncSession = Depends(get_db),
):
    """Stream verified research idea generation from Paper Analysis cells via SSE."""
    resolved_any = False
    for pid in req.paper_ids:
        if await resolve_paper(db, pid, workspace_id=req.workspace_id) is not None:
            resolved_any = True
            break
    if not resolved_any:
        return JSONResponse(
            status_code=404,
            content={"error": {"code": "paper_not_found", "message": "None of the requested paper_ids could be resolved."}},
        )

    queue: asyncio.Queue[Optional[tuple[str, dict]]] = asyncio.Queue()

    async def _on_event(stage: str, payload: dict) -> None:
        if stage in ("status", "analysis"):
            await queue.put((stage, payload))

    async def _runner() -> None:
        try:
            result = await generate_ideas(
                req.paper_ids,
                db=db,
                count=req.count,
                focus=req.focus,
                strategies=req.strategies,
                provider=req.provider,
                model=req.model,
                ensure_analysis=req.ensure_analysis,
                force=req.force,
                workspace_id=req.workspace_id,
                on_event=_on_event,
            )
            await queue.put(("result", result.model_dump()))
            await queue.put(("done", {"status": "completed"}))
        except asyncio.CancelledError:
            raise
        except ChatError as ce:
            await queue.put(("error", {"code": ce.code.value, "message": ce.message, "retryable": ce.retryable}))
            await queue.put(("done", {"status": "error"}))
        except Exception as exc:
            ce = classify_provider_exception(exc, req.provider or "unknown")
            await queue.put(("error", {"code": ce.code.value, "message": ce.message, "retryable": ce.retryable}))
            await queue.put(("done", {"status": "error"}))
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
