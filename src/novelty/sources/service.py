"""
src/novelty/sources/service.py
File use: Orchestrator for multi-source prior-art search (parallel sources, per-source
rate-limited queries, circuit breakers, SQLite cache + single-flight, merge/dedupe, deadline).
"""

import asyncio
from datetime import date, timedelta
import time
from typing import Dict, Iterable, List, Optional

from src.core.config import settings
from src.core.logger import logger
from src.novelty.sources.arxiv import ArxivSource
from src.novelty.sources.base import SearchSource, SourceCircuitBreaker
from src.novelty.sources.cache import NoveltySearchCache, make_search_cache_key
from src.novelty.sources.europe_pmc import EuropePmcSource
from src.novelty.sources.merge import merge_papers
from src.novelty.sources.openalex import OpenAlexSource
from src.novelty.sources.schemas import (
    SearchResult,
    SourceError,
    SourcePaper,
    SourceStatus,
    VALID_SOURCES,
)
from src.novelty.sources.searqon import SearqonSource
from src.novelty.sources.semantic_scholar import SemanticScholarSource

MAX_QUERIES = 8
MAX_QUERY_CHARS = 200

_BREAKERS: Dict[str, SourceCircuitBreaker] = {}
_DEFAULT_CACHE: Optional[NoveltySearchCache] = None


def get_breaker(name: str) -> SourceCircuitBreaker:
    br = _BREAKERS.get(name)
    if br is None:
        br = SourceCircuitBreaker(threshold=3, open_seconds=30.0)
        _BREAKERS[name] = br
    return br


def reset_breakers() -> None:
    """Clear circuit breakers (used by tests)."""
    _BREAKERS.clear()


def get_default_cache() -> NoveltySearchCache:
    global _DEFAULT_CACHE
    if _DEFAULT_CACHE is None:
        _DEFAULT_CACHE = NoveltySearchCache()
    return _DEFAULT_CACHE


def get_sources(names: Optional[Iterable[str]] = None) -> List[SearchSource]:
    """Instantiate configured prior-art SearchSource adapters in deterministic order."""
    available: Dict[str, SearchSource] = {
        "semantic_scholar": SemanticScholarSource(),
        "openalex": OpenAlexSource(),
        "arxiv": ArxivSource(),
        "europe_pmc": EuropePmcSource(),
        "searqon": SearqonSource(),
    }
    if names is None:
        out = [
            available["semantic_scholar"],
            available["openalex"],
            available["arxiv"],
            available["europe_pmc"],
        ]
        if available["searqon"].enabled:
            out.append(available["searqon"])
        return out
    selected: List[SearchSource] = []
    seen = set()
    for n in names:
        k = (n or "").strip().lower()
        if k in available and k not in seen:
            seen.add(k)
            selected.append(available[k])
    return selected


def get_sources_status() -> List[Dict[str, object]]:
    """Return safe status metadata for every known source (never includes API keys)."""
    items = []
    for name in VALID_SOURCES:
        src = get_sources([name])[0]
        items.append({
            "name": src.name,
            "configured": bool(src.configured),
            "enabled": bool(src.enabled),
            "breaker": get_breaker(src.name).state(),
            "note": src.note,
        })
    return items


def normalize_queries(queries: Iterable[str], max_queries: int = MAX_QUERIES) -> List[str]:
    out: List[str] = []
    seen = set()
    for q in queries or ():
        clean = " ".join(str(q or "").strip().split())[:MAX_QUERY_CHARS]
        if not clean:
            continue
        key = clean.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(clean)
        if len(out) >= max_queries:
            break
    return out


def _resolve_date_bounds(
    year_from: Optional[int],
    recent_months: Optional[int],
) -> tuple[Optional[int], Optional[str]]:
    if recent_months is not None:
        cutoff = date.today() - timedelta(days=int(recent_months) * 30)
        eff_date = cutoff.isoformat()
        eff_year = max(year_from, cutoff.year) if year_from is not None else cutoff.year
        return eff_year, eff_date
    if year_from is not None:
        return int(year_from), f"{int(year_from)}-01-01"
    return None, None


async def _run_source(
    source: SearchSource,
    queries: List[str],
    *,
    limit_per_source: int,
    year_from: Optional[int],
    from_date: Optional[str],
    cache: NoveltySearchCache,
    breaker: SourceCircuitBreaker,
) -> tuple[List[SourcePaper], SourceStatus]:
    t0 = time.perf_counter()
    if not source.enabled:
        return [], SourceStatus(
            name=source.name,
            status="disabled",
            count=0,
            ms=0.0,
            note=source.note,
        )
    if not breaker.allow_request():
        return [], SourceStatus(
            name=source.name,
            status="circuit_open",
            count=0,
            ms=0.0,
            error="circuit breaker open",
            note=source.note,
        )

    collected: List[SourcePaper] = []
    all_cached = True
    last_err: Optional[SourceError] = None
    had_ok = False
    recorded_failure = False

    async def _run_one_query(q: str) -> None:
        nonlocal all_cached, last_err, had_ok, recorded_failure
        ckey = make_search_cache_key(source.name, q, limit_per_source, year_from)
        params = {"limit": limit_per_source, "year_from": year_from, "from_date": from_date}
        try:
            items, was_cached = await cache.get_or_fetch(
                ckey,
                source=source.name,
                query=q,
                params=params,
                fetcher=lambda q=q: source.search(
                    q,
                    limit=limit_per_source,
                    year_from=year_from,
                    from_date=from_date,
                ),
            )
            if not was_cached:
                all_cached = False
                breaker.record_success()
            collected.extend(items)
            had_ok = True
        except SourceError as se:
            last_err = se
            if se.status_kind not in ("disabled", "rate_limited") and not recorded_failure:
                recorded_failure = True
                breaker.record_failure()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_err = SourceError("unexpected", f"{source.name} error ({type(exc).__name__})", retryable=True)
            if not recorded_failure:
                recorded_failure = True
                breaker.record_failure()

    await asyncio.gather(*(_run_one_query(q) for q in queries))

    ms = round((time.perf_counter() - t0) * 1000.0, 1)
    if not had_ok and last_err is not None:
        return [], SourceStatus(
            name=source.name,
            status=last_err.status_kind,
            count=0,
            ms=ms,
            cached=False,
            error=last_err.message,
            note=source.note,
        )
    status_str = "ok"
    err_msg = last_err.message if last_err is not None else None
    return collected, SourceStatus(
        name=source.name,
        status=status_str,
        count=len(collected),
        ms=ms,
        cached=(all_cached and had_ok),
        error=err_msg,
        note=source.note,
    )


async def search_prior_art(
    queries: Iterable[str],
    *,
    sources: Optional[Iterable[SearchSource]] = None,
    source_names: Optional[Iterable[str]] = None,
    limit_per_source: int = 10,
    year_from: Optional[int] = None,
    recent_months: Optional[int] = None,
    exclude_ids: Optional[Iterable[str]] = None,
    cache: Optional[NoveltySearchCache] = None,
    deadline_s: Optional[float] = None,
) -> SearchResult:
    """Search multiple prior-art sources in parallel, dedupe/merge results, never raise for upstream errors."""
    t_start = time.perf_counter()
    norm_queries = normalize_queries(queries)
    if not norm_queries:
        return SearchResult(results=[], statuses=[], queries_run=0, total_raw=0, total_unique=0, elapsed_ms=0.0)

    eff_sources = list(sources) if sources is not None else get_sources(source_names)
    eff_cache = cache or get_default_cache()
    eff_year, eff_date = _resolve_date_bounds(year_from, recent_months)
    eff_deadline = (
        float(deadline_s)
        if deadline_s is not None
        else float(getattr(settings, "prior_art_deadline_s", 25.0))
    )
    eff_limit = max(1, min(int(limit_per_source), 25))

    tasks: Dict[asyncio.Task, SearchSource] = {}
    for src in eff_sources:
        t = asyncio.create_task(
            _run_source(
                src,
                norm_queries,
                limit_per_source=eff_limit,
                year_from=eff_year,
                from_date=eff_date,
                cache=eff_cache,
                breaker=get_breaker(src.name),
            )
        )
        tasks[t] = src

    done, pending = await asyncio.wait(tasks.keys(), timeout=eff_deadline)
    for pt in pending:
        pt.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    raw_papers: List[SourcePaper] = []
    statuses: List[SourceStatus] = []

    for t in done:
        src = tasks[t]
        try:
            papers, st = t.result()
            raw_papers.extend(papers)
            statuses.append(st)
        except Exception as exc:
            statuses.append(
                SourceStatus(
                    name=src.name,
                    status="error",
                    count=0,
                    ms=round((time.perf_counter() - t_start) * 1000.0, 1),
                    error=f"{src.name} failed ({type(exc).__name__})",
                    note=src.note,
                )
            )

    for pt in pending:
        src = tasks[pt]
        statuses.append(
            SourceStatus(
                name=src.name,
                status="error",
                count=0,
                ms=round(eff_deadline * 1000.0, 1),
                error="deadline",
                note=src.note,
            )
        )

    # Sort statuses deterministically by source name order
    order_map = {s.name: i for i, s in enumerate(eff_sources)}
    statuses.sort(key=lambda s: order_map.get(s.name, 999))

    merged = merge_papers(raw_papers, exclude_ids=exclude_ids)
    elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 1)

    logger.info(
        "[PriorArtSearch] queries=%d raw=%d unique=%d elapsed_ms=%.1f sources=%s",
        len(norm_queries),
        len(raw_papers),
        len(merged),
        elapsed_ms,
        ",".join(f"{s.name}:{s.status}:{s.count}{':cached' if s.cached else ''}" for s in statuses),
    )

    return SearchResult(
        results=merged,
        statuses=statuses,
        queries_run=len(norm_queries),
        total_raw=len(raw_papers),
        total_unique=len(merged),
        elapsed_ms=elapsed_ms,
    )
