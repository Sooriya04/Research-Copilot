"""
src/novelty/prior_art/service.py
File use: End-to-end prior-art check service (`check_idea`, `check_ideas`).
- One batched query-writer call for all ideas.
- Main search + recent-only search merged & deduped via src.novelty.sources.
- Deterministic prefilter -> context-budgeted judge -> in-code quote verification -> verdict.
"""

import asyncio
from datetime import datetime, timezone
import time
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Tuple

from src.chat.errors import ChatError, ChatErrorCode
from src.core.logger import logger
from src.novelty.prior_art.cache import PriorArtCheckCache, make_prior_art_cache_key
from src.novelty.prior_art.judge import judge_candidates
from src.novelty.prior_art.prefilter import is_paper_recent, prefilter_candidates
from src.novelty.prior_art.queries import write_queries
from src.novelty.prior_art.schemas import (
    Coverage,
    CoverageSource,
    IdeaInput,
    Verdict,
)
from src.novelty.prior_art.verdict import compute_verdict
from src.novelty.sources import merge_papers, search_prior_art
from src.novelty.sse import safe_emit

EventCallback = Callable[[str, Dict[str, Any]], Awaitable[None]]

_DEFAULT_CACHE: Optional[PriorArtCheckCache] = None


def get_default_check_cache() -> PriorArtCheckCache:
    global _DEFAULT_CACHE
    if _DEFAULT_CACHE is None:
        _DEFAULT_CACHE = PriorArtCheckCache()
    return _DEFAULT_CACHE


async def _safe_emit(on_event: Optional[EventCallback], stage: str, payload: Dict[str, Any]) -> None:
    await safe_emit(on_event, stage, payload, tag="PriorArt")


def _pick_recent_queries(queries: List[str]) -> List[str]:
    if not queries:
        return []
    if len(queries) == 1:
        return list(queries)
    shortest = min(queries, key=len)
    last_q = queries[-1]
    if shortest == last_q:
        return [shortest, queries[0] if queries[0] != shortest else queries[1]]
    return [shortest, last_q]


async def _resolve_provider_instance(
    provider: Optional[Any],
    provider_id: Optional[str],
    model: Optional[str],
) -> Tuple[Any, str, str]:
    if provider is not None:
        return provider, (provider_id or "custom"), (model or getattr(provider, "model", "") or "")
    from src.api.routes_chat import _resolve_chat_provider
    pid, mname, prov = await _resolve_chat_provider(provider_id, model)
    return prov, pid, mname


async def _run_search_for_idea(
    idea: IdeaInput,
    queries: List[str],
    *,
    sources: Optional[Iterable[str]],
    recent_months: int,
    exclude_ids: Optional[Iterable[str]],
    max_candidates: int,
    source_cache: Optional[Any],
    trace: Optional[Dict[str, Any]] = None,
) -> Tuple[List[Any], List[CoverageSource], int, int, float]:
    t0 = time.perf_counter()
    main_res = await search_prior_art(
        queries,
        source_names=sources,
        limit_per_source=10,
        exclude_ids=exclude_ids,
        cache=source_cache,
    )
    main_recent_cnt = sum(1 for p in main_res.results if is_paper_recent(p, recent_months=recent_months))
    if main_recent_cnt < 3:
        recent_qs = _pick_recent_queries(queries)
        recent_res = await search_prior_art(
            recent_qs,
            source_names=sources,
            limit_per_source=10,
            recent_months=recent_months,
            exclude_ids=exclude_ids,
            cache=source_cache,
        )
        all_results = main_res.results + recent_res.results
        all_statuses = main_res.statuses + recent_res.statuses
    else:
        all_results = main_res.results
        all_statuses = main_res.statuses

    merged_raw = merge_papers(all_results, exclude_ids=exclude_ids)
    # Combine statuses by source name
    by_src: Dict[str, CoverageSource] = {}
    for st in all_statuses:
        cur = by_src.get(st.name)
        if cur is None:
            by_src[st.name] = CoverageSource(name=st.name, status=st.status, count=st.count)
        else:
            cur.count += st.count
            if cur.status != "ok" and st.status == "ok":
                cur.status = "ok"

    recent_seen = sum(1 for p in merged_raw if is_paper_recent(p, recent_months=recent_months))
    candidates = prefilter_candidates(
        idea,
        merged_raw,
        max_candidates=max_candidates,
        recent_months=recent_months,
    )
    ms = round((time.perf_counter() - t0) * 1000.0, 1)
    cov_list = list(by_src.values())
    if trace is not None:
        trace["merged_papers"] = [p.model_dump() for p in merged_raw]
        trace["candidates"] = [c.model_dump() for c in candidates]
        trace["sources"] = [s.model_dump() for s in cov_list]
    return candidates, cov_list, len(merged_raw), recent_seen, ms


async def check_idea_with_timings(
    idea: IdeaInput,
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    provider_instance: Optional[Any] = None,
    sources: Optional[Iterable[str]] = None,
    recent_months: int = 12,
    exclude_ids: Optional[Iterable[str]] = None,
    max_candidates: int = 12,
    force: bool = False,
    on_event: Optional[EventCallback] = None,
    check_cache: Optional[PriorArtCheckCache] = None,
    source_cache: Optional[Any] = None,
    rate_retry_delay_s: float = 3.0,
    trace: Optional[Dict[str, Any]] = None,
) -> Tuple[Verdict, Dict[str, Any]]:
    """Run full prior-art check for a single idea returning (Verdict, timings)."""
    t_start = time.perf_counter()
    prov, pid, mname = await _resolve_provider_instance(provider_instance, provider, model)
    eff_cache = check_cache or get_default_check_cache()

    await _safe_emit(on_event, "status", {"stage": "writing_queries", "message": "Writing search queries"})
    q_map, q_meta = await write_queries(
        [idea],
        provider=prov,
        provider_id=pid,
        model_name=mname,
        rate_retry_delay_s=rate_retry_delay_s,
    )
    iid = (idea.id or "idea_1").strip()
    queries = q_map.get(iid) or []
    caveats: List[str] = []
    if q_meta.get("used_fallback"):
        caveats.append("queries written without LLM")

    await _safe_emit(on_event, "queries", {"queries": queries})
    if trace is not None:
        trace["queries"] = list(queries)
    await _safe_emit(on_event, "status", {"stage": "searching", "message": "Searching prior art"})

    candidates, cov_sources, papers_searched, recent_seen, search_ms = await _run_search_for_idea(
        idea,
        queries,
        sources=sources,
        recent_months=recent_months,
        exclude_ids=exclude_ids,
        max_candidates=max_candidates,
        source_cache=source_cache,
        trace=trace,
    )
    await _safe_emit(
        on_event,
        "candidates",
        {"count": len(candidates), "sources": [s.model_dump() for s in cov_sources]},
    )

    cand_keys = [f"{c.source}:{c.source_id}" for c in candidates]
    cache_key = make_prior_art_cache_key(
        idea,
        cand_keys,
        provider=pid,
        model=mname,
        recent_months=recent_months,
    )

    judge_meta: Dict[str, Any] = {"llm_calls": 0, "prompt_tokens": 0, "output_tokens": 0, "ms": 0.0}

    async def _compute_and_build() -> Tuple[Dict[str, Any], bool]:
        await _safe_emit(on_event, "status", {"stage": "judging", "message": f"Judging {len(candidates)} candidate(s)"})
        judgements, j_caveats, j_meta, j_err = await judge_candidates(
            idea,
            candidates,
            provider=prov,
            provider_id=pid,
            model_name=mname,
            rate_retry_delay_s=rate_retry_delay_s,
        )
        judge_meta.update(j_meta)

        if j_err is not None and j_err.code in (ChatErrorCode.bad_key, ChatErrorCode.provider_unavailable) and q_meta.get("llm_calls", 0) == 0:
            raise j_err

        all_caveats = list(caveats) + list(j_caveats)
        no_abs = sum(1 for c in candidates if c.judged_on == "title_only")
        cov = Coverage(
            queries=queries,
            sources=cov_sources,
            papers_searched=papers_searched,
            candidates_judged=len(judgements),
            candidates_without_abstract=no_abs,
            recent_window_months=recent_months,
            recent_papers_seen=recent_seen,
            searched_at=datetime.now(timezone.utc).isoformat(),
            caveats=all_caveats,
        )
        verdict = compute_verdict(
            candidates=candidates,
            judgements=judgements,
            coverage=cov,
            judge_failed=(j_err is not None),
        )
        if trace is not None:
            trace["judgements"] = [j.model_dump() for j in judgements]
            trace["judge_failed"] = j_err is not None
        return verdict.model_dump(), (j_err is None)

    cached_payload, was_cached = await eff_cache.get_or_fetch(
        cache_key,
        force=force,
        fetcher=_compute_and_build,
    )
    verdict = Verdict(**cached_payload)
    if trace is not None:
        trace["verdict"] = cached_payload
    total_ms = round((time.perf_counter() - t_start) * 1000.0, 1)

    timings = {
        "total_ms": total_ms,
        "queries_ms": q_meta.get("ms", 0.0),
        "search_ms": search_ms,
        "judge_ms": judge_meta.get("ms", 0.0),
        "llm_calls": int(q_meta.get("llm_calls", 0)) + int(judge_meta.get("llm_calls", 0)),
        "prompt_tokens_est": int(q_meta.get("prompt_tokens", 0)) + int(judge_meta.get("prompt_tokens", 0)),
        "output_tokens_est": int(q_meta.get("output_tokens", 0)) + int(judge_meta.get("output_tokens", 0)),
        "cached": was_cached,
    }
    logger.info(
        "[PriorArtCheck] status=%s papers=%d judged=%d cached=%s llm_calls=%d total_ms=%.1f",
        verdict.status,
        verdict.coverage.papers_searched,
        verdict.coverage.candidates_judged,
        str(was_cached).lower(),
        timings["llm_calls"],
        total_ms,
    )
    await _safe_emit(on_event, "verdict", {"verdict": verdict.model_dump(), "timings": timings})
    return verdict, timings


async def check_idea(
    idea: IdeaInput,
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    provider_instance: Optional[Any] = None,
    sources: Optional[Iterable[str]] = None,
    recent_months: int = 12,
    exclude_ids: Optional[Iterable[str]] = None,
    max_candidates: int = 12,
    force: bool = False,
    on_event: Optional[EventCallback] = None,
) -> Verdict:
    verdict, _timings = await check_idea_with_timings(
        idea,
        provider=provider,
        model=model,
        provider_instance=provider_instance,
        sources=sources,
        recent_months=recent_months,
        exclude_ids=exclude_ids,
        max_candidates=max_candidates,
        force=force,
        on_event=on_event,
    )
    return verdict


IdeaEventCallback = Callable[[str, str, Dict[str, Any]], Awaitable[None]]


async def _safe_emit_idea(
    on_idea: Optional[IdeaEventCallback],
    idea_id: str,
    event: str,
    payload: Dict[str, Any],
) -> None:
    if on_idea is None:
        return
    try:
        res = on_idea(idea_id, event, payload)
        if asyncio.iscoroutine(res):
            await res
    except Exception as exc:
        logger.debug("[PriorArt] idea callback failed for event=%s (%s)", event, type(exc).__name__)


async def check_ideas(
    ideas: List[IdeaInput],
    *,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    provider_instance: Optional[Any] = None,
    sources: Optional[Iterable[str]] = None,
    recent_months: int = 12,
    exclude_ids: Optional[Iterable[str]] = None,
    max_candidates: int = 12,
    force: bool = False,
    on_idea: Optional[IdeaEventCallback] = None,
    check_cache: Optional[PriorArtCheckCache] = None,
    source_cache: Optional[Any] = None,
    rate_retry_delay_s: float = 3.0,
) -> List[Verdict]:
    """
    Batch prior-art check: ONE query-writer call for all ideas, sequential searches
    (rate-limiter friendly), and parallel judge calls bounded by the shared LLM limiter.
    Optional `on_idea(idea_id, event, payload)` emits progress and completes verdicts in input order.
    """
    if not ideas:
        return []
    prov, pid, mname = await _resolve_provider_instance(provider_instance, provider, model)
    eff_cache = check_cache or get_default_check_cache()

    q_map, q_meta = await write_queries(
        ideas,
        provider=prov,
        provider_id=pid,
        model_name=mname,
        rate_retry_delay_s=rate_retry_delay_s,
    )

    tasks: List[Tuple[str, asyncio.Task[Verdict]]] = []

    async def _judge_one(iid: str, idea: IdeaInput, qs: List[str], sr: Any) -> Verdict:
        candidates, cov_sources, papers_searched, recent_seen, _sms = sr
        cand_keys = [f"{c.source}:{c.source_id}" for c in candidates]
        ckey = make_prior_art_cache_key(idea, cand_keys, provider=pid, model=mname, recent_months=recent_months)
        await _safe_emit_idea(on_idea, iid, "judging", {"count": len(candidates)})

        async def _compute() -> Tuple[Dict[str, Any], bool]:
            judgements, j_caveats, _jmeta, j_err = await judge_candidates(
                idea,
                candidates,
                provider=prov,
                provider_id=pid,
                model_name=mname,
                rate_retry_delay_s=rate_retry_delay_s,
            )
            cavs = (["queries written without LLM"] if q_meta.get("used_fallback") else []) + j_caveats
            cov = Coverage(
                queries=qs,
                sources=cov_sources,
                papers_searched=papers_searched,
                candidates_judged=len(judgements),
                candidates_without_abstract=sum(1 for c in candidates if c.judged_on == "title_only"),
                recent_window_months=recent_months,
                recent_papers_seen=recent_seen,
                searched_at=datetime.now(timezone.utc).isoformat(),
                caveats=cavs,
            )
            v = compute_verdict(
                candidates=candidates,
                judgements=judgements,
                coverage=cov,
                judge_failed=(j_err is not None),
            )
            return v.model_dump(), (j_err is None)

        payload, _was_cached = await eff_cache.get_or_fetch(ckey, force=force, fetcher=_compute)
        return Verdict(**payload)

    for idx, idea in enumerate(ideas):
        iid = (idea.id or f"idea_{idx + 1}").strip()
        qs = q_map.get(iid) or []
        await _safe_emit_idea(on_idea, iid, "queries", {"queries": qs})
        await _safe_emit_idea(on_idea, iid, "searching", {"message": "Searching prior art"})
        sr = await _run_search_for_idea(
            idea,
            qs,
            sources=sources,
            recent_months=recent_months,
            exclude_ids=exclude_ids,
            max_candidates=max_candidates,
            source_cache=source_cache,
        )
        candidates, cov_sources, _ps, _rs, _sms = sr
        await _safe_emit_idea(
            on_idea,
            iid,
            "candidates",
            {"count": len(candidates), "sources": [s.model_dump() for s in cov_sources]},
        )
        # Start judging immediately so HTTP search overlaps with LLM judging
        tasks.append((iid, asyncio.create_task(_judge_one(iid, idea, qs, sr))))

    verdicts: List[Verdict] = []
    for iid, task in tasks:
        try:
            v = await task
            verdicts.append(v)
            await _safe_emit_idea(on_idea, iid, "verdict", {"verdict": v.model_dump()})
        except Exception as exc:
            await _safe_emit_idea(on_idea, iid, "error", {"code": "error", "message": f"{type(exc).__name__}"})
            raise
    return verdicts
