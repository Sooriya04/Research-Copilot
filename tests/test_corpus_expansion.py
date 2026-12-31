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
    no_abs = SourcePaper(
        source="openalex", source_id="W4",
        title="Carbon Pricing in European Manufacturing",
        abstract=None,
        year=2025, citation_count=50, rank=1,
    )
    future_paper = SourcePaper(
        source="openalex", source_id="W5",
        title="Carbon Pricing in European Manufacturing Future",
        abstract="Firm-level emission abatement under EU ETS carbon pricing.",
        year=2099, citation_count=0, rank=1,
    )
    seed_dup_by_title = SourcePaper(
        source="openalex", source_id="W6",
        title="Carbon Pricing Elasticity in European Manufacturing Firms",
        abstract="Same paper under a different ID.",
        year=2023, citation_count=10, rank=1,
    )
    single_word_only = SourcePaper(
        source="openalex", source_id="W7",
        title="European Productivity and Manufacturing Trends",
        abstract="Firms and emissions across regions without the multi-word phrase.",
        year=2024, citation_count=10, rank=1,
    )
    ranked, rejected = _rank_and_filter_candidates(
        [weak_unrelated, no_abs, future_paper, seed_dup_by_title, single_word_only, strong_older_cited, strong_recent],
        seeds,
        citation_keys=set(),
        max_candidates=10,
        recent_months=18,
    )
    titles = [p.title for p, _, _, _, _ in ranked]
    assert weak_unrelated.title not in titles
    assert no_abs.title not in titles
    assert future_paper.title not in titles
    assert seed_dup_by_title.title not in titles
    assert single_word_only.title not in titles
    assert len(titles) == 2
    assert titles[0] == strong_recent.title
    rej_reasons = {r.title: r.reject_reason for r in rejected}
    assert rej_reasons[no_abs.title] == "no_abstract"
    assert rej_reasons[future_paper.title] == "future_publication_date"
    assert rej_reasons[single_word_only.title] == "no_keyphrase_match"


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
        use_llm_filter=False,
        extract_records=False,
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
        use_llm_filter=False,
        extract_records=False,
        cache=cache,
    )
    assert res2.cached is True
    assert len(res2.papers) == 1


@pytest.mark.asyncio
async def test_expand_corpus_llm_filter_refill_and_dateless(tmp_path, monkeypatch):
    import json
    from src.novelty.expansion_llm import LLMFilterCache
    reset_breakers()
    cache = ExpansionCache(db_path=str(tmp_path / "exp_cache.db"))
    llm_cache = LLMFilterCache(db_path=str(tmp_path / "exp_cache.db"))

    # 3 passing candidates, max_candidates=2: c0 is off_topic, c1 & c2 should fill the 2 slots.
    # c2 has year=None -> date_unknown=True and recent=False.
    async def fake_search_prior_art(queries, **kwargs):
        from src.novelty.sources.schemas import SearchResult, SourceStatus
        return SearchResult(
            results=[
                SourcePaper(
                    source="openalex", source_id="W1",
                    title="Household Balance Sheets and Monetary Transmission",
                    abstract="Empirical analysis of monetary policy shocks and household balance sheets.",
                    year=2025, doi="10.1000/e1", citation_count=10, rank=1,
                ),
                SourcePaper(
                    source="openalex", source_id="W2",
                    title="Monetary Policy Shocks and Wealth Distribution",
                    abstract="Household heterogeneity shapes monetary policy transmission across wealth.",
                    year=2025, doi="10.1000/e2", citation_count=8, rank=2,
                ),
                SourcePaper(
                    source="openalex", source_id="W3",
                    title="Fiscal Transfers and Household Wealth Heterogeneity",
                    abstract="Empirical analysis of monetary policy shocks and household wealth.",
                    year=None, doi="10.1000/e3", citation_count=200, rank=3,
                ),
            ],
            statuses=[SourceStatus(name="openalex", status="ok", count=3, ms=5.0)],
            queries_run=len(queries), total_raw=3, total_unique=3, elapsed_ms=5.0,
        )

    class FakeLLM:
        async def complete(self, messages, **kwargs):
            import re
            txt = messages[-1].content
            if "CANDIDATES TO CLASSIFY" in txt:
                items = []
                for m in re.finditer(r"\[(c\d+)\]\s+Title:\s*(.+)", txt):
                    cid, title = m.group(1), m.group(2).strip()
                    if "Household Balance Sheets" in title:
                        items.append({"id": cid, "label": "off_topic", "reason": "Wrong setting."})
                    elif "Wealth Distribution" in title:
                        items.append({"id": cid, "label": "core", "reason": "Same problem."})
                    else:
                        items.append({"id": cid, "label": "adjacent", "reason": "Related fiscal angle."})
                return json.dumps({"items": items})
            return json.dumps({"records": []})

    monkeypatch.setattr("src.novelty.expansion.search_prior_art", fake_search_prior_art)

    seeds = [{
        "id": "seed-econ-1",
        "title": "Household Heterogeneity and Monetary Policy Transmission",
        "abstract": "Empirical analysis of monetary policy shocks across household wealth distributions.",
        "excerpts": [],
    }]
    res = await expand_corpus(
        ["seed-econ-1"],
        seed_metadata=seeds,
        max_candidates=2,
        fetch_full_text=False,
        use_llm_filter=True,
        extract_records=False,
        provider_instance=FakeLLM(),
        cache=cache,
        llm_cache=llm_cache,
    )
    assert len(res.papers) == 2
    labels = {p.title: p.relevance_label for p in res.papers}
    assert labels["Monetary Policy Shocks and Wealth Distribution"] == "core"
    assert labels["Fiscal Transfers and Household Wealth Heterogeneity"] == "adjacent"
    dateless = next(p for p in res.papers if p.year is None)
    assert dateless.date_unknown is True
    assert dateless.recent is False
    assert any(r.reject_reason == "off_topic" for r in res.rejected_papers)


@pytest.mark.asyncio
async def test_expand_corpus_llm_failure_warns_and_keeps_lexical(tmp_path, monkeypatch):
    reset_breakers()
    cache = ExpansionCache(db_path=str(tmp_path / "exp_cache.db"))
    from src.novelty.expansion_llm import LLMFilterCache
    llm_cache = LLMFilterCache(db_path=str(tmp_path / "exp_cache.db"))

    async def fake_search_prior_art(queries, **kwargs):
        from src.novelty.sources.schemas import SearchResult, SourceStatus
        return SearchResult(
            results=[
                SourcePaper(
                    source="openalex", source_id="W1",
                    title="Monetary Policy Transmission and Household Inequality",
                    abstract="Heterogeneous household balance sheets shape monetary policy transmission.",
                    year=2025, doi="10.1000/econ1", citation_count=20, rank=1,
                )
            ],
            statuses=[SourceStatus(name="openalex", status="ok", count=1, ms=5.0)],
            queries_run=len(queries), total_raw=1, total_unique=1, elapsed_ms=5.0,
        )

    class FailingLLM:
        async def complete(self, messages, **kwargs):
            raise RuntimeError("simulated outage")

    monkeypatch.setattr("src.novelty.expansion.search_prior_art", fake_search_prior_art)
    seeds = [{
        "id": "seed-econ-1",
        "title": "Household Heterogeneity and Monetary Policy Transmission",
        "abstract": "Empirical analysis of monetary policy shocks across household wealth distributions.",
        "excerpts": [],
    }]
    res = await expand_corpus(
        ["seed-econ-1"],
        seed_metadata=seeds,
        fetch_full_text=False,
        use_llm_filter=True,
        extract_records=False,
        provider_instance=FailingLLM(),
        cache=cache,
        llm_cache=llm_cache,
    )
    assert len(res.papers) == 1
    assert any("LLM relevance filter failed" in w for w in res.warnings)


@pytest.mark.asyncio
async def test_extract_typed_records_quote_check_and_abstract_tag():
    import json
    from src.novelty.expansion_llm import extract_typed_records

    class FakeLLM:
        async def complete(self, messages, **kwargs):
            return json.dumps({
                "records": [
                    {
                        "paper_id": "p_exc",
                        "type": "limitation",
                        "text": "Evaluation is restricted to synthetic benchmarks.",
                        "quote": "our evaluation is restricted to synthetic benchmarks only",
                        "page_or_section": "p.9",
                        "source": "excerpt",
                    },
                    {
                        "paper_id": "p_exc",
                        "type": "future_work",
                        "text": "Hallucinated claim.",
                        "quote": "this quote does not exist anywhere in the text",
                        "page_or_section": "p.9",
                        "source": "excerpt",
                    },
                    {
                        "paper_id": "p_abs",
                        "type": "assumption",
                        "text": "Assumes steady-state equilibrium.",
                        "quote": "we assume steady-state equilibrium throughout",
                        "page_or_section": "Abstract",
                        "source": "excerpt",  # should be forced to 'abstract'
                    },
                ]
            })

    papers = [
        {
            "paper_id": "p_exc",
            "title": "Paper With Excerpt",
            "excerpts": [{"kind": "limitations", "page": 9, "text": "However, our   evaluation is restricted to synthetic benchmarks only."}],
            "abstract": "Short abstract.",
        },
        {
            "paper_id": "p_abs",
            "title": "Abstract Only Paper",
            "excerpts": [],
            "abstract": "In this study, we assume steady-state equilibrium throughout the model.",
        },
    ]
    by_pid, dropped, err = await extract_typed_records(papers, provider_instance=FakeLLM())
    assert err is None
    assert dropped == 1
    assert len(by_pid["p_exc"]) == 1
    assert by_pid["p_exc"][0].type == "limitation"
    assert by_pid["p_exc"][0].source == "excerpt"
    assert len(by_pid["p_abs"]) == 1
    assert by_pid["p_abs"][0].source == "abstract"
