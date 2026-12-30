"""
tests/test_prior_art_hardening.py
Tests for #4 hardening:
1. ArxivSource (keyless, serialized 1 req / 3s, Atom XML parsing, date filtering).
2. Breaker / 429 behavior (half_open single-probe, 429 doesn't trip breaker, burst capped at 1 failure).
3. Key check (401/403 invalid_api_key without secret leak, settings test endpoint).
4. Verdict honesty by query coverage and degraded-source summary caveats.
"""

import asyncio
import httpx
import pytest

from src.api.routes_settings import _test_semantic_scholar_service
from src.novelty.ideation.context import AnalysisCell, PaperAnalysisInput, build_ideation_context
from src.novelty.prior_art.prefilter import prefilter_candidates
from src.novelty.prior_art.schemas import Candidate, Coverage, CoverageSource, IdeaInput, Judgement
from src.novelty.prior_art.verdict import compute_verdict
from src.novelty.sources.arxiv import ARXIV_MIN_INTERVAL_S, ArxivSource
from src.novelty.sources.base import MinIntervalLimiter, SearchSource, SourceCircuitBreaker
from src.novelty.sources.cache import NoveltySearchCache
from src.novelty.sources.schemas import SourceError, SourcePaper
from src.novelty.sources.semantic_scholar import SemanticScholarSource
from src.novelty.sources.service import reset_breakers, search_prior_art


_ARXIV_SAMPLE_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom" xmlns:arxiv="http://arxiv.org/schemas/atom">
  <entry>
    <id>http://arxiv.org/abs/2404.06395v1</id>
    <published>2024-04-09T17:00:00Z</published>
    <title>MiniCPM: Unveiling the Potential of Small Language Models</title>
    <summary>We introduce MiniCPM, a 1.2B and 2.4B small language model family.</summary>
    <author><name>Shengding Hu</name></author>
    <author><name>Xu Han</name></author>
    <arxiv:doi>10.48550/arXiv.2404.06395</arxiv:doi>
    <link title="pdf" type="application/pdf" href="https://arxiv.org/pdf/2404.06395v1"/>
  </entry>
  <entry>
    <id>http://arxiv.org/abs/2212.08410v1</id>
    <published>2022-12-16T12:00:00Z</published>
    <title>Teaching Small Language Models to Reason</title>
    <summary>Chain of thought distillation into smaller T5 models.</summary>
    <author><name>Lucie Charlotte Magister</name></author>
  </entry>
</feed>"""


@pytest.mark.asyncio
async def test_arxiv_source_serialized_3s_and_parses_atom():
    fake_now = [0.0]
    sleeps = []
    call_times = []

    async def fake_sleep(dt: float):
        sleeps.append(dt)
        fake_now[0] += dt

    lim = MinIntervalLimiter(min_interval_s=ARXIV_MIN_INTERVAL_S, concurrency=1, clock=lambda: fake_now[0], sleeper=fake_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        call_times.append(round(fake_now[0], 2))
        return httpx.Response(200, text=_ARXIV_SAMPLE_XML)

    src = ArxivSource(transport=httpx.MockTransport(handler), limiter=lim, sleeper=fake_sleep)
    assert src.configured is True and src.enabled is True

    r1, r2 = await asyncio.gather(
        src.search("small language models", limit=5),
        src.search("MiniCPM WSD", limit=5, year_from=2024),
    )
    assert len(call_times) == 2
    assert call_times[1] - call_times[0] >= 3.0
    assert sleeps == [3.0]
    assert len(r1) == 2
    assert r1[0].arxiv_id == "2404.06395"
    assert r1[0].source == "arxiv"
    assert r1[0].abstract_is_snippet is False
    # year_from=2024 filters out the 2022 entry
    assert len(r2) == 1 and r2[0].arxiv_id == "2404.06395"


def test_circuit_breaker_half_open_allows_only_single_probe():
    now = [10.0]
    br = SourceCircuitBreaker(threshold=2, open_seconds=20.0, clock=lambda: now[0])
    br.record_failure()
    br.record_failure()
    assert br.state() == "open"
    assert br.allow_request() is False

    now[0] = 35.0
    assert br.state() == "half_open"
    assert br.allow_request() is True
    # Concurrent second request while probe is in flight must be rejected
    assert br.allow_request() is False

    br.record_success()
    assert br.state() == "closed"
    assert br.allow_request() is True


@pytest.mark.asyncio
async def test_429_and_burst_failures_do_not_trip_circuit_open(tmp_path):
    reset_breakers()

    class _RateLimitedSource(SearchSource):
        name = "semantic_scholar"
        async def search(self, query: str, **kwargs):
            raise SourceError("rate_limited", "rate limit exceeded", retryable=True, status_kind="rate_limited")

    class _ErrorBurstSource(SearchSource):
        name = "openalex"
        async def search(self, query: str, **kwargs):
            raise SourceError("http_500", "server error", retryable=True, status_kind="error")

    cache = NoveltySearchCache(db_path=str(tmp_path / "c.db"))
    # 4 concurrent queries hitting 429 must report rate_limited and NOT trip circuit_open
    res1 = await search_prior_art(
        ["q1", "q2", "q3", "q4"],
        sources=[_RateLimitedSource(), _ErrorBurstSource()],
        cache=cache,
    )
    st_by_name = {s.name: s for s in res1.statuses}
    assert st_by_name["semantic_scholar"].status == "rate_limited"
    assert st_by_name["openalex"].status == "error"

    # A second call right after must NOT immediately return circuit_open for either source
    res2 = await search_prior_art(
        ["q5"],
        sources=[_RateLimitedSource(), _ErrorBurstSource()],
        cache=cache,
    )
    st2 = {s.name: s for s in res2.statuses}
    assert st2["semantic_scholar"].status == "rate_limited"
    assert st2["openalex"].status == "error"
    reset_breakers()


@pytest.mark.asyncio
async def test_semantic_scholar_key_check_401_403_and_settings(monkeypatch):
    def handler_403(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"message": "Forbidden"})

    src = SemanticScholarSource(
        api_key="bad-secret-key",
        min_interval_s=0.0,
        transport=httpx.MockTransport(handler_403),
    )
    with pytest.raises(SourceError) as exc_info:
        await src.search("test")
    assert exc_info.value.code == "invalid_api_key"
    assert "bad-secret-key" not in exc_info.value.message

    class _FakeClient:
        def __init__(self, status_code: int):
            self._sc = status_code
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def get(self, *a, **kw):
            return httpx.Response(self._sc)

    monkeypatch.setattr("src.api.routes_settings.httpx.AsyncClient", lambda **kw: _FakeClient(401))
    r401 = await _test_semantic_scholar_service("k")
    assert r401["success"] is False and "401" in r401["error"]

    monkeypatch.setattr("src.api.routes_settings.httpx.AsyncClient", lambda **kw: _FakeClient(429))
    r429 = await _test_semantic_scholar_service("k")
    assert r429["success"] is False and "429" in r429["error"]


def test_verdict_honesty_by_query_coverage_and_degraded_sources():
    cands = [
        Candidate(key=f"c{i}", source="openalex", source_id=str(i), title=f"P{i}", year=2025, abstract="abs", judged_on="abstract", prefilter_score=1.0 - i * 0.05)
        for i in range(6)
    ]

    # < 2 queries -> insufficient_search even with 2 sources and >=20 papers
    cov_few_queries = Coverage(
        queries=["only one query"],
        sources=[CoverageSource(name="openalex", status="ok", count=15), CoverageSource(name="arxiv", status="ok", count=15)],
        papers_searched=25, candidates_judged=6, candidates_without_abstract=0, recent_window_months=12,
    )
    v_few = compute_verdict(
        candidates=cands,
        judgements=[Judgement(key=f"c{i}", label="unrelated") for i in range(6)],
        coverage=cov_few_queries,
    )
    assert v_few.status == "insufficient_search"
    assert "fewer than 2 search queries" in v_few.coverage.caveats

    # partial_overlap with degraded source must note limited search coverage in summary and caveats
    cov_degraded = Coverage(
        queries=["q1", "q2", "q3"],
        sources=[
            CoverageSource(name="openalex", status="ok", count=25),
            CoverageSource(name="semantic_scholar", status="rate_limited", count=0),
        ],
        papers_searched=25, candidates_judged=6, candidates_without_abstract=0, recent_window_months=12,
    )
    v_part = compute_verdict(
        candidates=cands,
        judgements=[Judgement(key="c0", label="partial_overlap", overlaps=["mechanism"], differs="different dataset")],
        coverage=cov_degraded,
    )
    assert v_part.status == "partial_overlap"
    assert "limited search coverage" in v_part.summary
    assert "semantic_scholar rate_limited" in v_part.coverage.caveats


def test_ideation_context_includes_year_and_prefilter_weights_citations():
    p_in = PaperAnalysisInput(
        paper_id="2212.08410",
        paper_title="Teaching Small Language Models to Reason",
        paper_index=1,
        year=2022,
        evidence_level="full_text",
        cells={
            "limitations": AnalysisCell(
                paper_id="2212.08410",
                paper_title="Teaching Small Language Models to Reason",
                paper_index=1,
                field="limitations",
                summary="Weak arithmetic.",
                detail="Small models struggle with math.",
                evidence_level="full_text",
                verify_text="Weak arithmetic. Small models struggle with math.",
            )
        },
    )
    ctx = build_ideation_context([p_in])
    assert "(2022)" in ctx.prompt_text

    idea = IdeaInput(title="External calculator during CoT", summary="Invoke calculator mid-decoding for math reasoning")
    low_cite = SourcePaper(
        source="openalex", source_id="W1", title="External calculator during CoT math reasoning",
        abstract="Invoke calculator mid-decoding for math reasoning.", year=2024, citation_count=0, rank=1,
    )
    high_cite = SourcePaper(
        source="openalex", source_id="W2", title="External calculator during CoT math reasoning",
        abstract="Invoke calculator mid-decoding for math reasoning.", year=2024, citation_count=1500, rank=1,
    )
    ranked = prefilter_candidates(idea, [low_cite, high_cite], max_candidates=2, min_recent=0)
    assert ranked[0].source_id == "W2"
    assert ranked[0].prefilter_score > ranked[1].prefilter_score
