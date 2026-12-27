"""
src/novelty/ideation/service.py
File use: Orchestrates Paper-Analysis-grounded Idea Generation (no prior-art search, no persistence).
"""

import time
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.analysis.service import get_paper_chunk_fingerprint, is_analysis_stale
from src.core.logger import logger
from src.core.models import PaperAnalysisModel
from src.novelty.ideation.context import (
    AnalysisCell,
    MAX_IDEATION_PAPERS,
    PaperAnalysisInput,
    _is_empty_or_not_stated,
    build_ideation_context,
    strip_citations,
)
from src.novelty.ideation.generator import IDEATION_MAX_TOKENS, IDEATION_TEMPERATURE, run_ideation_call
from src.novelty.ideation.schemas import IdeationResult, PaperInputStatus
from src.novelty.ideation.verify import verify_ideas
from src.papers.identity import resolve_paper


async def _load_paper_analyses(
    db: AsyncSession,
    paper_ids: List[str],
    *,
    workspace_id: Optional[str] = None,
) -> tuple[List[PaperAnalysisInput], List[PaperInputStatus]]:
    inputs: List[PaperAnalysisInput] = []
    statuses: List[PaperInputStatus] = []

    for idx, req_id in enumerate(paper_ids, start=1):
        resolved = await resolve_paper(db, req_id, workspace_id=workspace_id)
        canonical_id = resolved.canonical_id if resolved else req_id
        title = (resolved.title if resolved else req_id) or req_id

        cur_level, cur_fp = await get_paper_chunk_fingerprint(db, canonical_id)
        rows = (
            await db.execute(
                select(PaperAnalysisModel).where(PaperAnalysisModel.paper_id == canonical_id)
            )
        ).scalars().all()

        cells: Dict[str, AnalysisCell] = {}
        stale = False
        has_failed = False
        ev_level = cur_level
        for r in rows:
            if is_analysis_stale(r, current_fingerprint=cur_fp, current_evidence_level=cur_level):
                stale = True
            if r.status == "failed":
                has_failed = True
                continue
            if r.status != "done":
                continue
            if _is_empty_or_not_stated(r.summary, r.detail):
                continue
            row_ev = r.evidence_level or cur_level
            if row_ev != "full_text":
                ev_level = "abstract_only"
            verify_text = strip_citations(f"{r.summary or ''} {r.detail or ''}")
            cells[r.field] = AnalysisCell(
                paper_id=canonical_id,
                paper_title=title,
                paper_index=idx,
                field=r.field,
                summary=(r.summary or "").strip(),
                detail=(r.detail or "").strip(),
                evidence_level=row_ev,
                verify_text=verify_text,
            )

        if not cells:
            state = "failed" if has_failed else "missing"
        elif ev_level != "full_text":
            state = "abstract_only"
        else:
            state = "ready"

        inputs.append(
            PaperAnalysisInput(
                paper_id=canonical_id,
                paper_title=title,
                paper_index=idx,
                cells=cells,
                evidence_level=ev_level,
                analysis_state=state,
                stale=stale,
            )
        )
        statuses.append(
            PaperInputStatus(
                paper_id=canonical_id,
                paper_title=title,
                paper_index=idx,
                analysis_state=state,  # type: ignore[arg-type]
                stale=stale,
            )
        )
    return inputs, statuses


async def generate_ideas(
    db: AsyncSession,
    paper_ids: List[str],
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    provider_instance: Optional[Any] = None,
    workspace_id: Optional[str] = None,
    max_ideas: int = 5,
    focus: Optional[str] = None,
) -> IdeationResult:
    """Build P1..Pn analysis context, make ONE ideation LLM call, and verify every idea/ref/quote."""
    t_start = time.perf_counter()
    if len(paper_ids) > MAX_IDEATION_PAPERS:
        raise ValueError(f"At most {MAX_IDEATION_PAPERS} papers allowed (got {len(paper_ids)}).")

    if provider_instance is not None:
        prov, pid, mname = provider_instance, (provider or "custom"), (model or getattr(provider_instance, "model", "") or "")
    else:
        from src.api.routes_chat import _resolve_chat_provider
        pid, mname, prov = await _resolve_chat_provider(provider, model)

    inputs, paper_statuses = await _load_paper_analyses(db, paper_ids, workspace_id=workspace_id)
    ready_inputs = [p for p in inputs if p.cells]
    if not ready_inputs:
        return IdeationResult(
            ideas=[],
            dropped=[],
            warnings=["No usable Paper Analysis cells found for the selected papers."],
            papers=paper_statuses,
            params={"provider": pid, "model": mname, "context_level": None},
            timings={"total_ms": round((time.perf_counter() - t_start) * 1000.0, 1), "llm_calls": 0},
            cached=False,
        )

    ctx = build_ideation_context(ready_inputs, provider_id=pid, model_name=mname)
    raw_ideas, gen_meta = await run_ideation_call(
        ctx,
        provider=prov,
        provider_id=pid,
        model_name=mname,
        max_ideas=max_ideas,
        focus=focus,
    )
    cards, dropped = verify_ideas(raw_ideas, ctx.cells_by_ref)
    total_ms = round((time.perf_counter() - t_start) * 1000.0, 1)

    logger.info(
        "[Ideation] papers=%d level=%d ideas=%d dropped=%d llm_calls=%d total_ms=%.1f",
        len(ready_inputs),
        ctx.level,
        len(cards),
        len(dropped),
        gen_meta["llm_calls"],
        total_ms,
    )

    return IdeationResult(
        ideas=cards,
        dropped=dropped,
        warnings=list(ctx.warnings),
        papers=paper_statuses,
        params={
            "provider": pid,
            "model": mname,
            "context_level": ctx.level,
            "temperature": IDEATION_TEMPERATURE,
            "max_tokens": IDEATION_MAX_TOKENS,
            "prompt_tokens_est": ctx.prompt_tokens_est,
        },
        timings={
            "total_ms": total_ms,
            **gen_meta,
        },
        cached=False,
    )
