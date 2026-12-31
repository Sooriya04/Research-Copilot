"""
tests/test_corpus_expansion.py
Tests for Part B deterministic corpus expansion:
- Domain-agnostic query building from seed titles/abstracts/excerpts.
- Ranking by relevance first, then recency & citations; no weak-match padding.
- Source failure isolation, caching in dedicated table, and no library_papers mutation.
"""

import pytest

from src.novelty.expansion import (
    ExpansionCache,
    _rank_and_filter_candidates,
    build_expansion_queries,
    expand_corpus,
)
from src.novelty.sources.schemas import SourceError, SourcePaper
from src.novelty.sources.service import reset_breakers


def test_build_expansion_queries_domain_agnostic():
    bio_seeds = [{
        "title": "CRISPR-Cas9 Prime Editing Efficiency in Primary Human Hepatocytes",
        "abstract": "We measure pegRNA design rules and mismatch repair inhibition in liver organoids.",
        "excerpts": [{"kind": "limitations", "text": "Delivery via lipid nanoparticles remains constrained by hepatic clearance."}],
    }]
    qs = build_expansion_queries(bio_seeds)
    assert len(qs) >= 2
    joined = " ".join(qs).lower()
    assert "crispr-cas9" in joined or "prime" in joined
    assert "hepatocytes" in joined or "pegrna" in joined


def test_rank_and_filter_no_weak_padding():
    seeds = [{
        "title": "Carbon Pricing Elasticity in European Manufacturing Firms",
        "abstract": "We estimate firm-level emission abatement and productivity under EU ETS.",
    }]
    strong_recent = SourcePaper(
        source="openalex", source_id="W1",
        title="Carbon Pricing and Manufacturing Productivity under EU ETS",
        abstract="Firm-level emission abatement elasticity estimates across European plants.",
        year=2025, citation_count=12, rank=1,
    )
    strong_older_cited = SourcePaper(
        source="openalex", source_id="W2",
        title="European Manufacturing Emissions and Carbon Pricing",
        abstract="Abatement and productivity impacts of carbon pricing.",
        year=2020, citation_count=450, rank=2,
    )
    weak_unrelated = SourcePaper(
        source="openalex", source_id="W3",
        title="Deep Reinforcement Learning for Atari Games",
        abstract="Convolutional policy networks on arcade benchmarks.",
        year=2025, citation_count=900, rank=1,
    )
    ranked = _rank_and_filter_candidates(
        [weak_unrelated, strong_older_cited, strong_recent],
        seeds,
        citation_keys=set(),
        max_candidates=10,
        recent_months=18,
    )
    titles = [p.title for p, _, _, _ in ranked]
    assert weak_unrelated.title not in titles
    assert len(titles) == 2
    assert titles[0] == strong_recent.title


@pytest.mark.asyncio
async def test_expand_corpus_isolates_source_failures_and_caches(tmp_path, monkeypatch):
    reset_breakers()
    cache = ExpansionCache(db_path=str(tmp_path / "exp_cache.db"))

    async def fake_search_prior_art(queries, **kwargs):
        from src.novelty.sources.schemas import SearchResult, SourceStatus
        return SearchResult(
            results=[
                SourcePaper(
                    source="openalex", source_id="W99",
                    title="Monetary Policy Transmission and Household Inequality",
                    abstract="Heterogeneous household balance sheets shape monetary policy transmission.",
                    year=2025, doi="10.1000/econ1", citation_count=20, rank=1,
                )
            ],
            statuses=[
                SourceStatus(name="openalex", status="ok", count=1, ms=10.0),
                SourceStatus(name="arxiv", status="error", count=0, ms=10.0, error="timeout"),
            ],
            queries_run=len(queries),
            total_raw=1,
            total_unique=1,
            elapsed_ms=10.0,
        )

    monkeypatch.setattr("src.novelty.expansion.search_prior_art", fake_search_prior_art)

    seeds = [{
        "id": "seed-econ-1",
        "title": "Household Heterogeneity and Monetary Policy Transmission",
        "abstract": "Empirical analysis of monetary policy shocks across household wealth distributions.",
        "excerpts": [],
    }]
    res1 = await expand_corpus(
        ["seed-econ-1"],
        seed_metadata=seeds,
        fetch_full_text=False,
        cache=cache,
    )
    assert res1.cached is False
    assert len(res1.papers) == 1
    assert res1.papers[0].title == "Monetary Policy Transmission and Household Inequality"
    assert any("arxiv" in w for w in res1.warnings)

    # Second call hits cache
    res2 = await expand_corpus(
        ["seed-econ-1"],
        seed_metadata=seeds,
        fetch_full_text=False,
        cache=cache,
    )
    assert res2.cached is True
    assert len(res2.papers) == 1
