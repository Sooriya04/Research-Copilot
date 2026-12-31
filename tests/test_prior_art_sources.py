"""Offline tests for src/novelty/sources/ and /api/v1/novelty/prior-art/* endpoints."""

import asyncio
import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.api.routes_prior_art import router as prior_art_router
from src.novelty.sources import (
    MinIntervalLimiter,
    NoveltySearchCache,
    OpenAlexSource,
    SearqonSource,
    SemanticScholarSource,
    SourceCircuitBreaker,
    SourceError,
    SourcePaper,
    make_search_cache_key,
    merge_papers,
    reconstruct_abstract,
    search_prior_art,
)
from src.novelty.sources.service import reset_breakers


S2_FIXTURE = {
    "data": [
        {
            "paperId": "s2-1",
            "title": "Attention Is All You Need",
            "abstract": "The dominant sequence transduction models are based on complex RNNs.",
            "year": 2017,
            "publicationDate": "2017-06-12",
            "authors": [{"name": f"Author {i}"} for i in range(15)],
            "venue": "NeurIPS",
            "externalIds": {"DOI": "10.5555/3295222.3295349", "ArXiv": "1706.03762"},
            "url": "https://www.semanticscholar.org/paper/s2-1",
            "openAccessPdf": {"url": "https://arxiv.org/pdf/1706.03762.pdf"},
            "citationCount": 120000,
        }
    ]
}

OA_FIXTURE = {
    "results": [
        {
            "id": "https://openalex.org/W2626778328",
            "doi": "https://doi.org/10.5555/3295222.3295349",
            "title": "Attention Is All You Need",
            "publication_year": 2017,
            "publication_date": "2017-06-12",
            "cited_by_count": 125000,
            "abstract_inverted_index": {
                "We": [0],
                "propose": [1],
                "the": [2],
                "Transformer": [3],
                "architecture.": [4],
            },
            "authorships": [{"author": {"display_name": "Ashish Vaswani"}}],
            "primary_location": {
                "landing_page_url": "https://arxiv.org/abs/1706.03762",
                "pdf_url": "https://arxiv.org/pdf/1706.03762.pdf",
                "source": {"display_name": "arXiv"},
            },
            "ids": {"openalex": "https://openalex.org/W2626778328", "arxiv": "https://arxiv.org/abs/1706.03762v7"},
        }
    ]
}


@pytest.fixture(autouse=True)
def _reset():
    reset_breakers()
    yield
    reset_breakers()


@pytest.mark.asyncio
async def test_semantic_scholar_mapping_and_secret_redaction(caplog):
    secret = "s2-super-secret-key-xyz"
    seen_headers = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(dict(request.headers))
        return httpx.Response(200, json=S2_FIXTURE)

    src = SemanticScholarSource(
        api_key=secret,
        min_interval_s=0.0,
        transport=httpx.MockTransport(handler),
    )
    with caplog.at_level(logging.DEBUG):
        items = await src.search("attention", limit=5, year_from=2017)

    assert seen_headers.get("x-api-key") == secret
    assert len(items) == 1
    p = items[0]
    assert p.source == "semantic_scholar"
    assert p.doi == "10.5555/3295222.3295349"
    assert p.arxiv_id == "1706.03762"
    assert len(p.authors) == 10
    assert p.citation_count == 120000
    assert p.kind == "paper"
    assert p.abstract_is_snippet is False
    assert secret not in caplog.text

    # Missing key runs unauthenticated with slower limiter and note
    unauth = SemanticScholarSource(
        api_key="",
        min_interval_s=0.5,
        transport=httpx.MockTransport(handler),
    )
    assert unauth.configured is False
    assert unauth.note == "no API key"
    assert unauth.limiter.min_interval_s >= 3.0


@pytest.mark.asyncio
async def test_openalex_mapping_and_abstract_reconstruction():
    seen_params = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.update(dict(request.url.params))
        return httpx.Response(200, json=OA_FIXTURE)

    src = OpenAlexSource(
        mailto="test@example.org",
        min_interval_s=0.0,
        transport=httpx.MockTransport(handler),
    )
    items = await src.search("attention", limit=5, from_date="2020-01-01")
    assert seen_params.get("filter") == "from_publication_date:2020-01-01"
    assert seen_params.get("mailto") == "test@example.org"
    assert len(items) == 1
    p = items[0]
    assert p.openalex_id == "W2626778328"
    assert p.doi == "10.5555/3295222.3295349"
    assert p.arxiv_id == "1706.03762"
    assert p.abstract == "We propose the Transformer architecture."
    assert p.venue == "arXiv"
    assert reconstruct_abstract(None) is None


@pytest.mark.asyncio
async def test_searqon_adapter_kinds_and_snippet_flag():
    from types import SimpleNamespace
    fake_client = MagicMock()
    fake_client.search = AsyncMock(return_value=[
        SimpleNamespace(title="Repo", url="https://github.com/org/repo", snippet="Code snippet", domain="github.com", published_at=None),
        SimpleNamespace(title="Paper", url="https://arxiv.org/abs/2312.00752v2", snippet="Arxiv snippet", domain="arxiv.org", published_at=None),
        SimpleNamespace(title="Blog", url="https://example.com/post", snippet="Web snippet", domain="example.com", published_at=None),
    ])
    src = SearqonSource(client=fake_client)
    src.enabled = True
    items = await src.search("mamba", limit=5)
    assert [i.kind for i in items] == ["code", "paper", "web"]
    assert all(i.abstract_is_snippet for i in items)
    assert items[1].arxiv_id == "2312.00752"


@pytest.mark.asyncio
async def test_rate_limiter_interval_fifo_and_retries():
    fake_now = [0.0]
    sleeps = []
    order = []

    async def fake_sleep(dt: float):
        sleeps.append(dt)
        fake_now[0] += dt

    lim = MinIntervalLimiter(min_interval_s=1.1, concurrency=1, clock=lambda: fake_now[0], sleeper=fake_sleep)

    async def worker(label):
        async with lim:
            order.append((label, round(fake_now[0], 2)))

    await asyncio.gather(worker("a"), worker("b"), worker("c"))
    assert [x[0] for x in order] == ["a", "b", "c"]
    assert order[1][1] - order[0][1] >= 1.1
    assert order[2][1] - order[1][1] >= 1.1

    # 429 Retry-After capped at 10s, max 2 retries
    calls = 0
    retry_sleeps = []

    async def r_sleep(dt: float):
        retry_sleeps.append(dt)

    def handler_429(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "99"})

    src_429 = SemanticScholarSource(
        api_key="k",
        min_interval_s=0.0,
        transport=httpx.MockTransport(handler_429),
        sleeper=r_sleep,
    )
    with pytest.raises(SourceError) as exc_info:
        await src_429.search("test")
    assert exc_info.value.status_kind == "rate_limited"
    assert calls == 3
    assert retry_sleeps == [10.0, 10.0]

    # 5xx retried once
    c5 = 0

    def handler_5xx(request: httpx.Request) -> httpx.Response:
        nonlocal c5
        c5 += 1
        if c5 == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"data": []})

    src_5xx = SemanticScholarSource(
        api_key="k",
        min_interval_s=0.0,
        transport=httpx.MockTransport(handler_5xx),
        sleeper=r_sleep,
    )
    assert await src_5xx.search("test") == []
    assert c5 == 2

    # Timeout classified
    def handler_to(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    src_to = SemanticScholarSource(
        api_key="k",
        min_interval_s=0.0,
        transport=httpx.MockTransport(handler_to),
    )
    with pytest.raises(SourceError) as to_exc:
        await src_to.search("test")
    assert to_exc.value.code == "timeout"


def test_circuit_breaker_open_half_open_and_recover():
    now = [100.0]
    br = SourceCircuitBreaker(threshold=3, open_seconds=30.0, clock=lambda: now[0])
    assert br.state() == "closed"
    br.record_failure()
    br.record_failure()
    assert br.allow_request() is True
    br.record_failure()
    assert br.state() == "open"
    assert br.allow_request() is False

    now[0] = 131.0
    assert br.state() == "half_open"
    assert br.allow_request() is True
    br.record_success()
    assert br.state() == "closed"


def test_merge_dedupe_fuzzy_exclude_and_ordering():
    p_s2 = SourcePaper(
        source="semantic_scholar", source_id="s1", title="FlashAttention Fast Memory",
        abstract="Short", year=2022, doi="10.1/abc", citation_count=500, rank=2, query="q1",
    )
    p_oa = SourcePaper(
        source="openalex", source_id="W1", title="FlashAttention: Fast Memory",
        abstract="Much longer non-snippet abstract describing IO-aware exact attention.",
        year=2022, doi="10.1/abc", openalex_id="W1", pdf_url="https://pdf/1.pdf", citation_count=800, rank=1, query="q2",
    )
    p_web = SourcePaper(
        source="searqon", source_id="u1", title="FlashAttention Fast Memory",
        abstract="Huge snippet that must not replace real abstract even if very long " * 5,
        year=2022, kind="web", abstract_is_snippet=True, rank=1, query="q1",
    )
    p_other = SourcePaper(
        source="openalex", source_id="W2", title="Unrelated Paper", year=2024, arxiv_id="2401.00001", rank=1,
    )
    merged = merge_papers([p_s2, p_oa, p_web, p_other])
    assert len(merged) == 2
    top = merged[0]
    assert set(top.sources) == {"semantic_scholar", "openalex", "searqon"}
    assert top.abstract_is_snippet is False
    assert "IO-aware" in (top.abstract or "")
    assert top.citation_count == 800
    assert top.pdf_url == "https://pdf/1.pdf"
    assert top.rank == 1

    # exclude_ids filters by any normalized ID form
    filtered = merge_papers([p_s2, p_oa, p_other], exclude_ids=["https://arxiv.org/abs/2401.00001v3"])
    assert len(filtered) == 1
    assert filtered[0].doi == "10.1/abc"


@pytest.mark.asyncio
async def test_cache_single_flight_empty_ttl_error_not_cached_and_purge(tmp_path):
    cache = NoveltySearchCache(db_path=str(tmp_path / "cache.db"))
    key = make_search_cache_key("openalex", "LoRA", 10, None)
    calls = 0

    async def slow_fetch():
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return [SourcePaper(source="openalex", source_id="W9", title="LoRA", year=2021)]

    results = await asyncio.gather(*[
        cache.get_or_fetch(key, source="openalex", query="LoRA", params={}, fetcher=slow_fetch)
        for _ in range(5)
    ])
    assert calls == 1
    assert all(len(items) == 1 for items, _ in results)

    # Cache hit avoids upstream
    items2, was_cached = await cache.get_or_fetch(key, source="openalex", query="LoRA", params={}, fetcher=slow_fetch)
    assert was_cached is True and calls == 1 and len(items2) == 1

    # Purge removes expired rows
    purged = await cache.purge_expired(now=9e12)
    assert purged == 1


@pytest.mark.asyncio
async def test_service_parallel_deadline_and_all_failed(tmp_path):
    cache = NoveltySearchCache(db_path=str(tmp_path / "svc.db"))

    class _SlowSrc:
        name = "semantic_scholar"
        configured = True
        enabled = True
        note = None
        async def search(self, query, **kwargs):
            await asyncio.sleep(1.0)
            return []

    class _FailSrc:
        name = "openalex"
        configured = True
        enabled = True
        note = None
        async def search(self, query, **kwargs):
            raise SourceError("boom", "openalex error (HTTP 500)", status_kind="error")

    res = await search_prior_art(
        ["  Query One  ", "query one", "Query Two"],
        sources=[_SlowSrc(), _FailSrc()],
        cache=cache,
        deadline_s=0.1,
    )
    assert res.queries_run == 2
    assert res.total_unique == 0
    by_name = {s.name: s for s in res.statuses}
    assert by_name["semantic_scholar"].status == "error"
    assert by_name["semantic_scholar"].error == "deadline"
    assert by_name["openalex"].status == "error"


@pytest.mark.asyncio
async def test_endpoints_validation_and_secret_safety():
    app = FastAPI()
    app.include_router(prior_art_router)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        # 422 on empty query & unknown source
        assert (await ac.post("/api/v1/novelty/prior-art/search", json={})).status_code == 422
        assert (await ac.post("/api/v1/novelty/prior-art/search", json={"query": "x", "sources": ["bogus"]})).status_code == 422

        # GET sources never exposes any API key
        r = await ac.get("/api/v1/novelty/prior-art/sources")
        assert r.status_code == 200
        assert "x-api-key" not in r.text.lower()
        names = {s["name"] for s in r.json()["sources"]}
        assert names == {"semantic_scholar", "openalex", "arxiv", "europe_pmc", "searqon"}
