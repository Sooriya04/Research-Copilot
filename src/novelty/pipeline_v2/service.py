"""
src/novelty/pipeline_v2/service.py
File use: Chains Task 3 ideation -> Task 2 prior-art check with real progressive events,
immediate persistence, active-run locking (409 busy), deadline handling, and recheck.
"""

import asyncio
import time
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.chat.errors import ChatError, ChatErrorCode, classify_provider_exception
from src.core.config import settings
from src.core.logger import logger
from src.core.models import PaperAnalysisModel
from src.novelty.ideation import IdeationResult, generate_ideas
from src.novelty.pipeline_v2.stale import build_refs_snapshot, hash_analysis_cell
from src.novelty.pipeline_v2.store import NoveltyRunStore
from src.novelty.prior_art import IdeaInput, check_idea_with_timings, check_ideas
from src.novelty.sse import safe_emit

EventCallback = Callable[[str, Dict[str, Any]], Awaitable[None]]

_ACTIVE_LOCKS: set[str] = set()
_DEFAULT_STORE: Optional[NoveltyRunStore] = None


def get_default_run_store() -> NoveltyRunStore:
    global _DEFAULT_STORE
    if _DEFAULT_STORE is None:
        _DEFAULT_STORE = NoveltyRunStore()
    return _DEFAULT_STORE


def _lock_key(workspace_id: Optional[str], paper_ids: List[str]) -> str:
    if workspace_id and workspace_id.strip():
        return f"ws:{workspace_id.strip()}"
    return "papers:" + ",".join(sorted(p.strip() for p in paper_ids if p.strip()))


def is_run_locked(workspace_id: Optional[str], paper_ids: List[str]) -> bool:
    return _lock_key(workspace_id, paper_ids) in _ACTIVE_LOCKS


def acquire_run_lock(workspace_id: Optional[str], paper_ids: List[str]) -> bool:
    key = _lock_key(workspace_id, paper_ids)
    if key in _ACTIVE_LOCKS:
        return False
    _ACTIVE_LOCKS.add(key)
    return True


def release_run_lock(workspace_id: Optional[str], paper_ids: List[str]) -> None:
    _ACTIVE_LOCKS.discard(_lock_key(workspace_id, paper_ids))


def reset_run_locks() -> None:
    _ACTIVE_LOCKS.clear()


async def _safe_emit(on_event: Optional[EventCallback], stage: str, payload: Dict[str, Any]) -> None:
    await safe_emit(on_event, stage, payload, tag="NoveltyV2")


async def _load_cell_hashes(db: AsyncSession, paper_ids: List[str]) -> Dict[Tuple[str, str], str]:
    if not paper_ids:
        return {}
    rows = (
        await db.execute(
            select(PaperAnalysisModel).where(PaperAnalysisModel.paper_id.in_(paper_ids))
        )
    ).scalars().all()
    return {
        (r.paper_id, r.field): hash_analysis_cell(r.summary, r.detail)
        for r in rows
        if r.status == "done"
    }


async def run_novelty(
    paper_ids: List[str],
    *,
    db: AsyncSession,
    workspace_id: Optional[str] = None,
    count: int = 5,
    focus: Optional[str] = None,
    strategies: Optional[List[str]] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    judge_provider: Optional[str] = None,
    judge_model: Optional[str] = None,
    provider_instance: Optional[Any] = None,
    judge_provider_instance: Optional[Any] = None,
    check_prior_art: bool = True,
    recent_months: int = 12,
    sources: Optional[Iterable[str]] = None,
    force: bool = False,
    ensure_analysis: bool = True,
    on_event: Optional[EventCallback] = None,
    store: Optional[NoveltyRunStore] = None,
    run_id: Optional[str] = None,
    deadline_s: Optional[float] = None,
) -> Dict[str, Any]:
    """Execute end-to-end novelty v2 run with progressive persistence and honest error handling."""
    t_start = time.perf_counter()
    eff_store = store or get_default_run_store()
    eff_run_id = run_id or str(uuid.uuid4())
    eff_deadline = (
        float(deadline_s)
        if deadline_s is not None
        else float(getattr(settings, "novelty_run_deadline_s", 420.0))
    )
    eff_sources = list(sources) if sources is not None else None
    params = {
        "count": count,
        "focus": focus,
        "strategies": strategies,
        "provider": provider,
        "model": model,
        "judge_provider": judge_provider or provider,
        "judge_model": judge_model or model,
        "recent_months": recent_months,
        "check_prior_art": check_prior_art,
        "sources": eff_sources,
    }

    if not acquire_run_lock(workspace_id, paper_ids):
        raise ChatError(
            ChatErrorCode.invalid_request,
            "busy: Another novelty run is already active for this workspace or paper set.",
            retryable=True,
            http_status=409,
        )

    await eff_store.create_run(
        run_id=eff_run_id,
        workspace_id=workspace_id,
        paper_ids=paper_ids,
        params=params,
    )
    await _safe_emit(on_event, "run", {"run_id": eff_run_id, "status": "running"})

    timings: Dict[str, Any] = {"total_ms": 0.0, "ideation_ms": 0.0, "checks_ms": 0.0}
    warnings: List[str] = []
    ideation_cached = False
    has_ideas = False

    try:
        eff_provider = provider
        eff_model = model
        eff_provider_instance = provider_instance
        if eff_provider_instance is None:
            from src.api.routes_chat import _resolve_chat_provider
            eff_provider, eff_model, eff_provider_instance = await _resolve_chat_provider(provider, model)

        eff_judge_provider = judge_provider or eff_provider
        eff_judge_model = judge_model or eff_model
        same_judge_target = (eff_judge_provider == eff_provider) and (eff_judge_model == eff_model)
        eff_judge_instance = judge_provider_instance or (eff_provider_instance if same_judge_target else None)

        async def _ideation_cb(stage: str, payload: Dict[str, Any]) -> None:
            await _safe_emit(on_event, stage, payload)

        t_id = time.perf_counter()
        ideation: IdeationResult = await generate_ideas(
            paper_ids,
            db=db,
            count=count,
            focus=focus,
            strategies=strategies,
            provider=eff_provider,
            model=eff_model,
            provider_instance=eff_provider_instance,
            ensure_analysis=ensure_analysis,
            force=force,
            workspace_id=workspace_id,
            on_event=_ideation_cb,
        )
        timings["ideation_ms"] = round((time.perf_counter() - t_id) * 1000.0, 1)
        ideation_cached = bool(ideation.cached)
        warnings.extend(ideation.warnings or [])

        # Snapshot current analysis cell hashes for read-time stale detection
        canon_pids = [p.paper_id for p in ideation.papers]
        cell_hashes = await _load_cell_hashes(db, canon_pids)

        entries: List[Dict[str, Any]] = []
        for card in ideation.ideas:
            card_dict = card.model_dump()
            fp, snap = build_refs_snapshot(card_dict.get("refs") or [], cell_hashes)
            entries.append({
                "id": card.id,
                "card": card_dict,
                "refs_fingerprint": fp,
                "refs_snapshot": snap,
            })

        initial_status = "pending" if check_prior_art else "skipped"
        await eff_store.save_ideas_pending(
            eff_run_id,
            workspace_id,
            entries,
            initial_check_status=initial_status,
        )
        has_ideas = True
        await _safe_emit(on_event, "ideas", {"run_id": eff_run_id, "ideas": [e["card"] for e in entries]})

        final_status = "completed"
        if check_prior_art and ideation.ideas:
            t_chk = time.perf_counter()
            idea_inputs: List[IdeaInput] = [c.to_idea_input() for c in ideation.ideas]
            done_ids: set[str] = set()
            failed_ids: set[str] = set()
            fatal_check_err: Optional[ChatError] = None

            async def _on_idea(iid: str, ev: str, payload: Dict[str, Any]) -> None:
                if ev == "verdict" and isinstance(payload.get("verdict"), dict):
                    vdict = payload["verdict"]
                    done_ids.add(iid)
                    await eff_store.update_idea_check(
                        eff_run_id,
                        iid,
                        check_status="done",
                        verdict_status=vdict.get("status"),
                        verdict=vdict,
                    )
                    await _safe_emit(on_event, "verdict", {"idea_id": iid, "verdict": vdict})
                elif ev == "error":
                    failed_ids.add(iid)
                    await eff_store.update_idea_check(
                        eff_run_id,
                        iid,
                        check_status="failed",
                        error_code=payload.get("code"),
                        error_message=payload.get("message"),
                    )
                else:
                    await _safe_emit(on_event, "check", {"idea_id": iid, "stage": ev, **payload})

            try:
                remaining_s = max(0.5, eff_deadline - (time.perf_counter() - t_start))
                await asyncio.wait_for(
                    check_ideas(
                        idea_inputs,
                        provider=eff_judge_provider,
                        model=eff_judge_model,
                        provider_instance=eff_judge_instance,
                        sources=eff_sources,
                        recent_months=recent_months,
                        force=force,
                        on_idea=_on_idea,
                    ),
                    timeout=remaining_s,
                )
            except asyncio.TimeoutError:
                for c in ideation.ideas:
                    if c.id not in done_ids and c.id not in failed_ids:
                        failed_ids.add(c.id)
                        await eff_store.update_idea_check(
                            eff_run_id,
                            c.id,
                            check_status="failed",
                            error_code="deadline",
                            error_message="Prior-art check exceeded run deadline.",
                        )
                final_status = "partial"
            except ChatError as ce:
                fatal_check_err = ce
                for c in ideation.ideas:
                    if c.id not in done_ids and c.id not in failed_ids:
                        failed_ids.add(c.id)
                        await eff_store.update_idea_check(
                            eff_run_id,
                            c.id,
                            check_status="failed",
                            error_code=ce.code.value,
                            error_message=ce.message,
                        )
                final_status = "partial"
            except Exception as exc:
                ce = classify_provider_exception(exc, judge_provider or provider or "unknown")
                fatal_check_err = ce
                for c in ideation.ideas:
                    if c.id not in done_ids and c.id not in failed_ids:
                        failed_ids.add(c.id)
                        await eff_store.update_idea_check(
                            eff_run_id,
                            c.id,
                            check_status="failed",
                            error_code=ce.code.value,
                            error_message=ce.message,
                        )
                final_status = "partial"

            timings["checks_ms"] = round((time.perf_counter() - t_chk) * 1000.0, 1)
            if failed_ids:
                final_status = "partial"
            if fatal_check_err is not None:
                warnings.append(f"Prior-art check stopped early ({fatal_check_err.code.value}).")

        await eff_store.rerank_run(eff_run_id)
        timings["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 1)
        await eff_store.finish_run(
            eff_run_id,
            status=final_status,
            warnings=warnings,
            timings=timings,
            ideation_cached=ideation_cached,
        )
        run_obj = await eff_store.get_run(eff_run_id)
        logger.info(
            "[NoveltyV2] run=%s status=%s ideas=%d cached=%s total_ms=%.1f",
            eff_run_id,
            final_status,
            len(entries),
            str(ideation_cached).lower(),
            timings["total_ms"],
        )
        await _safe_emit(on_event, "result", run_obj or {})
        return run_obj or {}
    except asyncio.CancelledError:
        timings["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 1)
        await eff_store.finish_run(
            eff_run_id,
            status="partial" if has_ideas else "cancelled",
            error_code="cancelled",
            error_message="Run cancelled by client disconnect.",
            warnings=warnings,
            timings=timings,
            ideation_cached=ideation_cached,
        )
        raise
    except ChatError as ce:
        timings["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 1)
        await eff_store.finish_run(
            eff_run_id,
            status="failed",
            error_code=ce.code.value,
            error_message=ce.message,
            warnings=warnings,
            timings=timings,
            ideation_cached=ideation_cached,
        )
        raise
    except Exception as exc:
        ce = classify_provider_exception(exc, provider or "unknown")
        timings["total_ms"] = round((time.perf_counter() - t_start) * 1000.0, 1)
        await eff_store.finish_run(
            eff_run_id,
            status="failed",
            error_code=ce.code.value,
            error_message=ce.message,
            warnings=warnings,
            timings=timings,
            ideation_cached=ideation_cached,
        )
        raise ce from exc
    finally:
        release_run_lock(workspace_id, paper_ids)


async def recheck_idea(
    run_id: str,
    idea_id: str,
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    provider_instance: Optional[Any] = None,
    recent_months: Optional[int] = None,
    on_event: Optional[EventCallback] = None,
    store: Optional[NoveltyRunStore] = None,
) -> Dict[str, Any]:
    """Re-run prior-art check for a single persisted idea (force=True) and re-rank its run."""
    eff_store = store or get_default_run_store()
    run_obj = await eff_store.get_run(run_id)
    if run_obj is None:
        raise ChatError(ChatErrorCode.paper_not_found, f"Run '{run_id}' not found.", retryable=False, http_status=404)
    if run_obj["status"] == "running":
        raise ChatError(ChatErrorCode.invalid_request, "busy: Cannot recheck while run is active.", retryable=True, http_status=409)

    idea_row = await eff_store.get_idea(run_id, idea_id)
    if idea_row is None:
        raise ChatError(ChatErrorCode.paper_not_found, f"Idea '{idea_id}' not found in run '{run_id}'.", retryable=False, http_status=404)

    card = idea_row["card"]
    ii = IdeaInput(
        id=idea_id,
        title=card["title"][:200],
        summary=card["summary"][:1200],
        problem=card.get("problem") or None,
        mechanism=card.get("mechanism") or None,
        setting=card.get("setting") or None,
    )
    params = run_obj.get("params") or {}
    eff_months = int(recent_months or params.get("recent_months") or 12)
    eff_prov = provider or params.get("judge_provider") or params.get("provider")
    eff_model = model or params.get("judge_model") or params.get("model")

    async def _cb(stage: str, payload: Dict[str, Any]) -> None:
        if stage in ("queries", "candidates", "status"):
            await _safe_emit(on_event, "check", {"idea_id": idea_id, "stage": stage, **payload})

    verdict, _timings = await check_idea_with_timings(
        ii,
        provider=eff_prov,
        model=eff_model,
        provider_instance=provider_instance,
        sources=params.get("sources"),
        recent_months=eff_months,
        force=True,
        on_event=_cb,
    )
    vdict = verdict.model_dump()
    await eff_store.update_idea_check(
        run_id,
        idea_id,
        check_status="done",
        verdict_status=vdict["status"],
        verdict=vdict,
    )
    await eff_store.rerank_run(run_id)
    await _safe_emit(on_event, "verdict", {"idea_id": idea_id, "verdict": vdict})
    return vdict
