"""
tests/test_eval_harness.py
Offline tests for the Task 8 prior-art evaluation harness.
"""

from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.eval_prior_art import (  # noqa: E402
    DEFAULT_DATASET_PATH,
    attribute_case,
    compute_metrics,
    load_dataset,
    main as eval_main,
    match_paper,
    norm_title,
    percentile,
    render_report_md,
    select_cases,
    tuning_hints,
)


def test_dataset_schema_balance_and_paraphrase():
    ds = load_dataset(DEFAULT_DATASET_PATH)
    assert ds["version"] == 1
    cases = ds["cases"]
    assert len(cases) == 24

    by_cat_split = {}
    for c in cases:
        assert c["id"] and c["split"] in ("dev", "holdout")
        assert c["category"] in ("exists_classic", "exists_recent", "partial", "negative_vague", "negative_odd")
        idea = c["idea"]
        for k in ("title", "summary", "problem", "mechanism", "setting"):
            assert idea.get(k)
        exp = c["expected"]
        assert exp["kind"] in ("exists", "partial", "none")
        assert isinstance(c["verified"], bool)

        # No case may copy its expected paper title verbatim into its idea text
        idea_norm = norm_title(" ".join(idea.values()))
        for ep in exp.get("papers") or []:
            ep_norm = norm_title(ep["title"])
            assert ep_norm not in idea_norm, f"{c['id']} contains expected title verbatim"

        key = (c["category"], c["split"])
        by_cat_split[key] = by_cat_split.get(key, 0) + 1

    # Every category balanced 50/50 between dev and holdout
    for cat in ("exists_classic", "exists_recent", "partial", "negative_vague", "negative_odd"):
        assert by_cat_split[(cat, "dev")] == by_cat_split[(cat, "holdout")]

    # Unverified cases (recent-03 SCAR) are excluded from metrics selection
    dev_cases, excl = select_cases(ds, split="dev")
    assert excl == 1
    assert all(c["verified"] for c in dev_cases)


def test_match_paper_rules():
    exp = {"title": "LoRA: Low-Rank Adaptation of Large Language Models", "arxiv_id": "2106.09685", "doi": "10.1000/xyz", "year": 2021}
    assert match_paper(exp, {"arxiv_id": "https://arxiv.org/abs/2106.09685v2", "title": "Different"}) is True
    assert match_paper(exp, {"doi": "https://doi.org/10.1000/XYZ", "title": "Different"}) is True
    assert match_paper(exp, {"title": "lora low rank adaptation of large language models", "year": 2021}) is True
    # Fuzzy Jaccard >= 0.9 with year within 1
    assert match_paper(
        {"title": "Sparse Autoencoders Find Highly Interpretable Features in Language Models", "year": 2023},
        {"title": "Sparse Autoencoders Find Highly Interpretable Features in Language Models Today", "year": 2024},
    ) is True
    # Same fuzzy words but year too far apart
    assert match_paper(
        {"title": "Sparse Autoencoders Find Highly Interpretable Features in Language Models", "year": 2023},
        {"title": "Sparse Autoencoders Find Highly Interpretable Features in Language Models Today", "year": 2019},
    ) is False


def test_stage_attribution_buckets():
    base_case = {
        "id": "c1",
        "split": "dev",
        "category": "exists_classic",
        "expected": {"kind": "exists", "papers": [{"title": "Alpha Method", "year": 2023}], "min_label": "same_idea"},
    }
    p = {"title": "Alpha Method", "year": 2023, "rank": 1, "sources": ["openalex"]}

    assert attribute_case(base_case, {"merged_papers": [], "candidates": [], "judgements": [], "verdict": {"status": "no_close_match"}})["bucket"] == "search_miss"
    assert attribute_case(base_case, {"merged_papers": [p], "candidates": [], "judgements": [], "verdict": {"status": "no_close_match"}})["bucket"] == "prefilter_drop"
    assert attribute_case(base_case, {"merged_papers": [p], "candidates": [p], "judgements": [], "verdict": {"status": "insufficient_search"}})["bucket"] == "insufficient_search"
    assert attribute_case(
        base_case,
        {
            "merged_papers": [p],
            "candidates": [p],
            "judgements": [{"key": "c1", "label": "partial_overlap", "quote": "bad", "quote_verified": False, "reason": "downgraded"}],
            "verdict": {"status": "partial_overlap", "closest": [p]},
        },
    )["bucket"] == "quote_unverified"
    assert attribute_case(
        base_case,
        {
            "merged_papers": [p],
            "candidates": [p],
            "judgements": [{"key": "c1", "label": "background", "quote": None, "quote_verified": False}],
            "verdict": {"status": "no_close_match", "closest": []},
        },
    )["bucket"] == "judge_missed"
    assert attribute_case(
        base_case,
        {
            "merged_papers": [p],
            "candidates": [p],
            "judgements": [{"key": "c1", "label": "same_idea", "quote": "ok", "quote_verified": True}],
            "verdict": {"status": "close_match", "closest": [p]},
        },
    )["bucket"] == "ok"


def test_metrics_percentiles_and_report_hints():
    assert percentile([10, 20, 30, 40, 50], 50) == 30.0
    assert percentile([10, 20, 30, 40, 50], 95) == 50.0

    rows = [
        {
            "id": "p1", "split": "dev", "category": "exists_classic", "kind": "exists",
            "verdict": "close_match", "found_in_search": True, "survived_prefilter": True,
            "judged_correctly": True, "matched_in_closest": True, "e2e_ok": True,
            "false_close": False, "neg_partial": False, "bucket": "ok", "best_rank": 1,
            "unique_sources": ["openalex"], "quotes_given": 2, "quotes_verified": 1,
            "sources": [{"name": "openalex", "status": "ok"}], "latency_ms": 100.0,
            "llm_calls": 2, "prompt_tokens_est": 200, "output_tokens_est": 50,
        },
        {
            "id": "p2", "split": "dev", "category": "exists_classic", "kind": "exists",
            "verdict": "no_close_match", "found_in_search": False, "survived_prefilter": False,
            "judged_correctly": False, "matched_in_closest": False, "e2e_ok": False,
            "false_close": False, "neg_partial": False, "bucket": "search_miss", "best_rank": None,
            "unique_sources": [], "quotes_given": 0, "quotes_verified": 0,
            "sources": [{"name": "semantic_scholar", "status": "rate_limited"}], "latency_ms": 200.0,
            "llm_calls": 2, "prompt_tokens_est": 200, "output_tokens_est": 50,
        },
        {
            "id": "n1", "split": "dev", "category": "negative_vague", "kind": "none",
            "verdict": "close_match", "found_in_search": False, "survived_prefilter": False,
            "judged_correctly": False, "matched_in_closest": False, "e2e_ok": False,
            "false_close": True, "neg_partial": False, "bucket": "false_close", "best_rank": None,
            "unique_sources": [], "quotes_given": 0, "quotes_verified": 0,
            "sources": [], "latency_ms": 300.0,
            "llm_calls": 2, "prompt_tokens_est": 200, "output_tokens_est": 50,
        },
    ]
    m = compute_metrics(rows)
    assert m["search_recall_all"] == 0.5
    assert m["e2e_recall"] == 0.5
    assert m["false_close_rate"] == 1.0
    assert m["quote_verification_rate"] == 0.5
    assert m["unique_source_contribution"] == {"openalex": 1}
    assert m["source_errors"] == {"semantic_scholar:rate_limited": 1}

    hints = tuning_hints(m)
    assert any("search_miss" in h for h in hints)
    assert any("false_close_rate" in h for h in hints)

    md = render_report_md(
        {"dev": m},
        rows,
        excluded_unverified=1,
        config={"date": "2026-12-28", "git_commit": "abc1234", "mode": "mock", "provider": "agy", "model": "m", "judge_model": "m", "prompt_version": "v1"},
    )
    assert "## Summary (dev)" in md
    assert "### What to tune first (dev)" in md
    assert "## Per-case Results" in md
    assert "abc1234" in md


def test_cli_offline_default_budget_and_mock(tmp_path):
    # No --live and no --mock prints usage and exits 0
    assert eval_main([]) == 0
    # Budget abort
    assert eval_main(["--mock", "--split", "all", "--max-cost-calls", "2"]) == 2
    # Mock run with --cases filter writes md + json
    out = tmp_path / "rep.md"
    assert eval_main(["--mock", "--split", "all", "--cases", "classic-01,classic-05,neg-vague-03", "--out", str(out)]) == 0
    assert out.exists()
    assert out.with_suffix(".json").exists()


@pytest.mark.live
def test_live_marker_excluded_from_default_pytest():
    assert True
