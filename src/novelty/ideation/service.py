"""
src/novelty/ideation/service.py
File use: Orchestrates Paper-Analysis-grounded Idea Generation with optional ensure_analysis,
busy-lock waiting, SQLite caching + single-flight, and progress event callbacks.
"""

import asyncio
import hashlib
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.analysis.constants import FIELD_KEYS
from src.analysis.service import (
    acquire_paper_analysis_lock,
    analyze_paper_stream,
    get_paper_chunk_fingerprint,
    is_analysis_stale,
    release_paper_analysis_lock,
)
from src.chat.errors import ChatError, ChatErrorCode
from src.core.logger import logger
from src.core.models import PaperAnalysisModel
from src.novelty.ideation.cache import IdeationCache, make_ideation_cache_key
from src.novelty.ideation.context import (
    AnalysisCell,
    MAX_IDEATION_PAPERS,
    PaperAnalysisInput,
    _is_empty_or_not_stated,
    build_ideation_context,
    strip_citations,
)
from src.novelty.ideation.excerpts import get_author_excerpts
from src.novelty.ideation.generator import IDEATION_MAX_TOKENS, IDEATION_TEMPERATURE, run_ideation_call
from src.novelty.ideation.schemas import IdeationResult, PaperInputStatus
from src.novelty.ideation.verify import verify_ideas
from src.novelty.sse import safe_emit
from src.papers.identity import resolve_paper
from src.rag.retriever import HybridRetriever

EventCallback = Callable[[str, Dict[str, Any]], Awaitable[None]]

_DEFAULT_CACHE: Optional[IdeationCache] = None
_DEFAULT_RETRIEVER = HybridRetriever()
_BUSY_WAIT_TIMEOUT_S = 90.0
_BUSY_POLL_INTERVAL_S = 1.0


def get_default_ideation_cache() -> IdeationCache:
    global _DEFAULT_CACHE
    if _DEFAULT_CACHE is None:
        _DEFAULT_CACHE = IdeationCache()
    return _DEFAULT_CACHE


async def _safe_emit(on_event: Optional[EventCallback], stage: str, payload: Dict[str, Any]) -> None:
    await safe_emit(on_event, stage, payload, tag="Ideation")


def _fingerprint_for_paper(paper_id: str, cells: Dict[str, AnalysisCell]) -> str:
    parts = [f"{paper_id}:"]
    for fk in sorted(cells.keys()):
        c = cells[fk]
        digest = hashlib.sha256(f"{c.summary}|{c.detail}".encode("utf-8", errors="ignore")).hexdigest()[:12]
        parts.append(f"{fk}={digest}")
    return ";".join(parts)


async def _read_paper_rows(
    db: AsyncSession,
    canonical_id: str,
    title: str,
    idx: int,
) -> Tuple[PaperAnalysisInput, PaperInputStatus, List[str]]:
    cur_level, cur_fp = await get_paper_chunk_fingerprint(db, canonical_id)
    rows = (
        await db.execute(
            select(PaperAnalysisModel).where(PaperAnalysisModel.paper_id == canonical_id)
        )
    ).scalars().all()

    by_field = {r.field: r for r in rows}
    cells: Dict[str, AnalysisCell] = {}
    missing_or_stale: List[str] = []
    stale = False
    has_failed = False
    ev_level = cur_level

    for fk in FIELD_KEYS:
        r = by_field.get(fk)
        if r is None:
            missing_or_stale.append(fk)
            continue
        if is_analysis_stale(r, current_fingerprint=cur_fp, current_evidence_level=cur_level):
            stale = True
            missing_or_stale.append(fk)
            continue
        if r.status == "failed":
            has_failed = True
            continue
        if r.status != "done":
            missing_or_stale.append(fk)
            continue
        if _is_empty_or_not_stated(r.summary, r.detail):
            continue
        row_ev = r.evidence_level or cur_level
        if row_ev != "full_text":
            ev_level = "abstract_only"
        verify_text = strip_citations(f"{r.summary or ''} {r.detail or ''}")
        cells[fk] = AnalysisCell(
            paper_id=canonical_id,
            paper_title=title,
            paper_index=idx,
            field=fk,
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

    p_in = PaperAnalysisInput(
        paper_id=canonical_id,
        paper_title=title,
        paper_index=idx,
        cells=cells,
        evidence_level=ev_level,
        analysis_state=state,
        stale=stale,
    )
    p_st = PaperInputStatus(
        paper_id=canonical_id,
        paper_title=title,
        paper_index=idx,
        analysis_state=state,  # type: ignore[arg-type]
        stale=stale,
    )
    return p_in, p_st, missing_or_stale


async def _ensure_single_paper_analysis(
    db: AsyncSession,
    *,
    canonical_id: str,
    title: str,
    abstract_text: str,
    idx: int,
    missing_or_stale: List[str],
    provider_id: str,
    model_name: str,
    provider: Any,
    workspace_id: Optional[str],
    retriever: Any,
    busy_timeout_s: float = _BUSY_WAIT_TIMEOUT_S,
    busy_poll_s: float = _BUSY_POLL_INTERVAL_S,
) -> Tuple[PaperAnalysisInput, PaperInputStatus, bool]:
    """Run analyze_paper_stream for missing/stale fields, or wait if per-paper lock is held."""
    if not acquire_paper_analysis_lock(canonical_id):
        deadline = time.monotonic() + busy_timeout_s
        while time.monotonic() < deadline:
            await asyncio.sleep(busy_poll_s)
            if acquire_paper_analysis_lock(canonical_id):
                release_paper_analysis_lock(canonical_id)
                break
        p_in, p_st, _ = await _read_paper_rows(db, canonical_id, title, idx)
        return p_in, p_st, False

    try:
        async for _ev_name, _payload in analyze_paper_stream(
            db=db,
            canonical_id=canonical_id,
            paper_title=title,
            abstract_text=abstract_text,
            fields=missing_or_stale,
            force=True,
            provider_id=provider_id,
            model_name=model_name,
            provider=provider,
            retriever=retriever,
            workspace_id=workspace_id,
        ):
            pass
    except Exception as exc:
        logger.warning("[Ideation] Analysis failed for '%s': %s", canonical_id, type(exc).__name__)
    finally:
        release_paper_analysis_lock(canonical_id)

    p_in, p_st, _ = await _read_paper_rows(db, canonical_id, title, idx)
    if p_in.cells and p_st.analysis_state == "ready":
        p_st.analysis_state = "generated"
    return p_in, p_st, True


async def generate_ideas(
    paper_ids: List[str],
    *,
    db: AsyncSession,
    count: int = 5,
    focus: Optional[str] = None,
    strategies: Optional[List[str]] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    provider_instance: Optional[Any] = None,
    ensure_analysis: bool = True,
    force: bool = False,
    workspace_id: Optional[str] = None,
    on_event: Optional[EventCallback] = None,
    cache: Optional[IdeationCache] = None,
    retriever: Optional[Any] = None,
    rate_retry_delay_s: float = 3.0,
    busy_timeout_s: float = _BUSY_WAIT_TIMEOUT_S,
    busy_poll_s: float = _BUSY_POLL_INTERVAL_S,
) -> IdeationResult:
    """Resolve papers, optionally ensure analyses, run ONE ideation call, verify in code."""
    t_start = time.perf_counter()
    if not paper_ids or len(paper_ids) > MAX_IDEATION_PAPERS:
        raise ValueError(f"Provide 1..{MAX_IDEATION_PAPERS} paper_ids.")

    if provider_instance is not None:
        prov, pid, mname = provider_instance, (provider or "custom"), (model or getattr(provider_instance, "model", "") or "")
    else:
        from src.api.routes_chat import _resolve_chat_provider
        pid, mname, prov = await _resolve_chat_provider(provider, model)

    await _safe_emit(on_event, "status", {"stage": "ensuring_analysis", "message": "Checking paper analyses"})

    inputs: List[PaperAnalysisInput] = []
    paper_statuses: List[PaperInputStatus] = []
    extra_warnings: List[str] = []
    eff_retriever = retriever or _DEFAULT_RETRIEVER

    staged: List[Tuple[int, str, str, str, Optional[int], PaperAnalysisInput, PaperInputStatus, List[str]]] = []
    for idx, req_id in enumerate(paper_ids, start=1):
        resolved = await resolve_paper(db, req_id, workspace_id=workspace_id)
        canonical_id = resolved.canonical_id if resolved else req_id
        title = (resolved.title if resolved else req_id) or req_id
        abstract_text = (resolved.abstract if resolved else "") or ""

        p_in, p_st, missing_or_stale = await _read_paper_rows(db, canonical_id, title, idx)
        year_val = getattr(resolved, "year", None) if resolved else None
        p_in.year = year_val
        staged.append((idx, canonical_id, title, abstract_text, year_val, p_in, p_st, missing_or_stale))

    need_ensure = [s for s in staged if ensure_analysis and s[7]]
    ensured_by_idx: Dict[int, Tuple[PaperAnalysisInput, PaperInputStatus]] = {}
    if len(need_ensure) > 1 and hasattr(db, "get_bind"):
        bind = db.get_bind()
        if bind is not None:
            session_factory = async_sessionmaker(bind=bind, class_=AsyncSession, expire_on_commit=False, autoflush=False)

            async def _ensure_isolated(s):
                idx, canonical_id, title, abstract_text, year_val, _pin, _pst, missing_or_stale = s
                async with session_factory() as task_db:
                    ep_in, ep_st, _ran = await _ensure_single_paper_analysis(
                        task_db,
                        canonical_id=canonical_id,
                        title=title,
                        abstract_text=abstract_text,
                        idx=idx,
                        missing_or_stale=missing_or_stale,
                        provider_id=pid,
                        model_name=mname,
                        provider=prov,
                        workspace_id=workspace_id,
                        retriever=eff_retriever,
                        busy_timeout_s=busy_timeout_s,
                        busy_poll_s=busy_poll_s,
                    )
                    ep_in.year = year_val
                    return idx, ep_in, ep_st

            for idx, ep_in, ep_st in await asyncio.gather(*(_ensure_isolated(s) for s in need_ensure)):
                ensured_by_idx[idx] = (ep_in, ep_st)

    for idx, canonical_id, title, abstract_text, year_val, p_in, p_st, missing_or_stale in staged:
        if idx in ensured_by_idx:
            p_in, p_st = ensured_by_idx[idx]
        elif ensure_analysis and missing_or_stale:
            p_in, p_st, _ran = await _ensure_single_paper_analysis(
                db,
                canonical_id=canonical_id,
                title=title,
                abstract_text=abstract_text,
                idx=idx,
                missing_or_stale=missing_or_stale,
                provider_id=pid,
                model_name=mname,
                provider=prov,
                workspace_id=workspace_id,
                retriever=eff_retriever,
                busy_timeout_s=busy_timeout_s,
                busy_poll_s=busy_poll_s,
            )
            p_in.year = year_val

        excerpts = await get_author_excerpts(canonical_id, db=db)
        for ex in excerpts:
            fk = f"author_{ex['kind']}"
            raw_txt = ex["text"]
            p_in.cells[fk] = AnalysisCell(
                paper_id=canonical_id,
                paper_title=title,
                paper_index=idx,
                field=fk,
                summary=f"[p.{ex['page']}] {raw_txt}",
                detail="",
                evidence_level="full_text",
                verify_text=strip_citations(raw_txt),
            )

        if not p_in.cells:
            extra_warnings.append(f"Paper P{idx} ({title}) excluded: analysis {p_st.analysis_state}.")
        inputs.append(p_in)
        paper_statuses.append(p_st)
        await _safe_emit(
            on_event,
            "analysis",
            {"paper_id": canonical_id, "paper_title": title, "state": p_st.analysis_state},
        )

    ready_inputs = [p for p in inputs if p.cells]
    if not ready_inputs:
        raise ChatError(
            ChatErrorCode.invalid_request,
            "no_usable_analysis: No selected paper has usable analysis cells.",
            retryable=False,
            http_status=422,
        )

    await _safe_emit(on_event, "status", {"stage": "building_context", "message": "Building analysis context"})
    ctx = build_ideation_context(ready_inputs, provider_id=pid, model_name=mname)

    fingerprints = [_fingerprint_for_paper(p.paper_id, p.cells) for p in ready_inputs]
    cache_key = make_ideation_cache_key(
        fingerprints,
        count=count,
        focus=focus,
        strategies=strategies,
        provider=pid,
        model=mname,
    )
    eff_cache = cache or get_default_ideation_cache()
    gen_meta: Dict[str, Any] = {"llm_calls": 0, "prompt_tokens_est": ctx.prompt_tokens_est, "output_tokens_est": 0, "ms": 0.0}

    async def _compute() -> Tuple[Dict[str, Any], bool]:
        await _safe_emit(on_event, "status", {"stage": "generating", "message": "Generating research directions"})
        raw_ideas, gm = await run_ideation_call(
            ctx,
            provider=prov,
            provider_id=pid,
            model_name=mname,
            count=count,
            focus=focus,
            strategies=strategies,
            rate_retry_delay_s=rate_retry_delay_s,
        )
        gen_meta.update(gm)

        await _safe_emit(on_event, "status", {"stage": "verifying", "message": "Verifying citations and quotes"})
        cards, dropped, v_warnings = verify_ideas(
            raw_ideas,
            ctx.cells_by_ref,
            count=count,
            allowed_strategies=strategies,
        )
        res = IdeationResult(
            ideas=cards,
            dropped=dropped,
            warnings=list(extra_warnings) + list(ctx.warnings) + list(v_warnings),
            papers=paper_statuses,
            params={
                "provider": pid,
                "model": mname,
                "context_level": ctx.level,
                "temperature": IDEATION_TEMPERATURE,
                "max_tokens": IDEATION_MAX_TOKENS,
                "prompt_tokens_est": ctx.prompt_tokens_est,
                "count": count,
            },
            timings={},
            cached=False,
        )
        return res.model_dump(), True

    payload, was_cached = await eff_cache.get_or_fetch(cache_key, force=force, fetcher=_compute)
    total_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
    result = IdeationResult(**payload)
    result.cached = was_cached
    result.timings = {"total_ms": total_ms, **gen_meta}

    logger.info(
        "[Ideation] papers=%d level=%d kept=%d dropped=%d cached=%s llm_calls=%d total_ms=%.1f",
        len(ready_inputs),
        ctx.level,
        len(result.ideas),
        len(result.dropped),
        str(was_cached).lower(),
        gen_meta["llm_calls"],
        total_ms,
    )
    return result
