#!/usr/bin/env python3
"""
scripts/eval_prior_art.py
File use: Offline-safe evaluation harness for the prior-art check pipeline (Task 8 of 8).
Measures search recall, prefilter recall@12, judge accuracy, quote verification rate,
false-close rate on negatives, per-source unique contribution, and failure attribution.

Usage:
  python3 scripts/eval_prior_art.py --mock --split all
  python3 scripts/eval_prior_art.py --live --split dev --provider agy --yes
"""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.novelty.prior_art.cache import PROMPT_VERSION
from src.novelty.prior_art.schemas import IdeaInput
from src.novelty.prior_art.service import check_idea_with_timings
from src.novelty.sources.schemas import normalize_arxiv_id, normalize_doi

DEFAULT_DATASET_PATH = ROOT / "eval" / "prior_art_golden.json"
DEFAULT_REPORTS_DIR = ROOT / "eval" / "reports"
LABEL_RANK = {"unrelated": 0, "background": 1, "partial_overlap": 2, "same_idea": 3}


def norm_title(title: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()


def title_jaccard(a: str, b: str) -> float:
    ta = set(norm_title(a).split())
    tb = set(norm_title(b).split())
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def match_paper(expected: Dict[str, Any], candidate: Dict[str, Any]) -> bool:
    """Match an expected golden paper against a retrieved/judged paper dict."""
    exp_arxiv = normalize_arxiv_id(expected.get("arxiv_id")) if expected.get("arxiv_id") else None
    cand_arxiv = normalize_arxiv_id(candidate.get("arxiv_id")) if candidate.get("arxiv_id") else None
    if exp_arxiv and cand_arxiv and exp_arxiv == cand_arxiv:
        return True

    exp_doi = normalize_doi(expected.get("doi")) if expected.get("doi") else None
    cand_doi = normalize_doi(candidate.get("doi")) if candidate.get("doi") else None
    if exp_doi and cand_doi and exp_doi == cand_doi:
        return True

    nt_exp = norm_title(expected.get("title"))
    nt_cand = norm_title(candidate.get("title"))
    if nt_exp and nt_cand and nt_exp == nt_cand:
        return True

    jac = title_jaccard(expected.get("title") or "", candidate.get("title") or "")
    if jac >= 0.9:
        ey = expected.get("year")
        cy = candidate.get("year")
        if ey is None or cy is None:
            return True
        try:
            return abs(int(ey) - int(cy)) <= 1
        except (TypeError, ValueError):
            return False
    return False


def percentile(values: Sequence[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    idx = min(len(ordered) - 1, max(0, math.ceil((p / 100.0) * len(ordered)) - 1))
    return round(ordered[idx], 1)


def attribute_case(case: Dict[str, Any], trace: Dict[str, Any]) -> Dict[str, Any]:
    """Compute stage attribution and first-loss failure bucket for one evaluated case."""
    exp = case["expected"]
    kind = exp["kind"]
    exp_papers = exp.get("papers") or []
    min_label = exp.get("min_label") or "same_idea"
    min_rank = LABEL_RANK.get(min_label, 3)

    merged = trace.get("merged_papers") or []
    candidates = trace.get("candidates") or []
    judgements = trace.get("judgements") or []
    verdict = trace.get("verdict") or {}
    v_status = verdict.get("status") or "insufficient_search"
    closest = verdict.get("closest") or []

    j_by_idx = {}
    for j in judgements:
        key = str(j.get("key") or "")
        if key.startswith("c") and key[1:].isdigit():
            j_by_idx[int(key[1:]) - 1] = j

    quotes_given = sum(1 for j in judgements if j.get("quote"))
    quotes_verified = sum(1 for j in judgements if j.get("quote") and j.get("quote_verified"))

    if kind == "none":
        false_close = v_status == "close_match"
        neg_partial = v_status == "partial_overlap"
        return {
            "id": case["id"],
            "split": case["split"],
            "category": case["category"],
            "kind": kind,
            "verdict": v_status,
            "found_in_search": False,
            "survived_prefilter": False,
            "judged_correctly": not false_close,
            "matched_in_closest": False,
            "e2e_ok": not false_close,
            "false_close": false_close,
            "neg_partial": neg_partial,
            "bucket": "false_close" if false_close else ("insufficient_search" if v_status == "insufficient_search" else "ok"),
            "best_rank": None,
            "unique_sources": [],
            "quotes_given": quotes_given,
            "quotes_verified": quotes_verified,
            "sources": trace.get("sources") or [],
            "latency_ms": float((trace.get("timings") or {}).get("total_ms", 0.0)),
            "llm_calls": int((trace.get("timings") or {}).get("llm_calls", 0)),
            "prompt_tokens_est": int((trace.get("timings") or {}).get("prompt_tokens_est", 0)),
            "output_tokens_est": int((trace.get("timings") or {}).get("output_tokens_est", 0)),
        }

    # Positive case (exists or partial): check if ANY expected paper is tracked through each stage
    found_papers = [p for p in merged if any(match_paper(ep, p) for ep in exp_papers)]
    found_in_search = bool(found_papers)
    best_rank = min((int(p.get("rank") or 999) for p in found_papers), default=None)

    unique_sources: List[str] = []
    if found_papers:
        src_sets = [set(p.get("sources") or ([p.get("source")] if p.get("source") else [])) for p in found_papers]
        union = set().union(*src_sets)
        if len(union) == 1:
            unique_sources = sorted(union)

    prefilter_hits = [
        (idx, c)
        for idx, c in enumerate(candidates)
        if any(match_paper(ep, c) for ep in exp_papers)
    ]
    survived_prefilter = bool(prefilter_hits)

    judged_ok = False
    quote_downgraded = False
    for idx, _c in prefilter_hits:
        j = j_by_idx.get(idx)
        if not j:
            continue
        lbl = j.get("label") or "unrelated"
        if LABEL_RANK.get(lbl, 0) >= min_rank and j.get("quote_verified"):
            judged_ok = True
        elif LABEL_RANK.get(lbl, 0) >= min_rank and not j.get("quote_verified"):
            quote_downgraded = True
        elif j.get("reason") and "downgrad" in str(j.get("reason")).lower():
            quote_downgraded = True
        elif lbl == "partial_overlap" and min_label == "same_idea" and j.get("quote") and not j.get("quote_verified"):
            quote_downgraded = True

    matched_in_closest = any(
        match_paper(ep, cp) for ep in exp_papers for cp in closest
    )
    e2e_ok = v_status in ("close_match", "partial_overlap") and matched_in_closest

    if not found_in_search:
        bucket = "search_miss"
    elif not survived_prefilter:
        bucket = "prefilter_drop"
    elif v_status == "insufficient_search":
        bucket = "insufficient_search"
    elif quote_downgraded and not judged_ok:
        bucket = "quote_unverified"
    elif not judged_ok:
        bucket = "judge_missed"
    elif not e2e_ok:
        bucket = "judge_missed"
    else:
        bucket = "ok"

    return {
        "id": case["id"],
        "split": case["split"],
        "category": case["category"],
        "kind": kind,
        "verdict": v_status,
        "found_in_search": found_in_search,
        "survived_prefilter": survived_prefilter,
        "judged_correctly": judged_ok,
        "matched_in_closest": matched_in_closest,
        "e2e_ok": e2e_ok,
        "false_close": False,
        "neg_partial": False,
        "bucket": bucket,
        "best_rank": best_rank,
        "unique_sources": unique_sources,
        "quotes_given": quotes_given,
        "quotes_verified": quotes_verified,
        "sources": trace.get("sources") or [],
        "latency_ms": float((trace.get("timings") or {}).get("total_ms", 0.0)),
        "llm_calls": int((trace.get("timings") or {}).get("llm_calls", 0)),
        "prompt_tokens_est": int((trace.get("timings") or {}).get("prompt_tokens_est", 0)),
        "output_tokens_est": int((trace.get("timings") or {}).get("output_tokens_est", 0)),
    }


def compute_metrics(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    positives = [r for r in results if r["kind"] in ("exists", "partial")]
    negatives = [r for r in results if r["kind"] == "none"]
    n_pos = len(positives)
    n_neg = len(negatives)
    n_all = len(results)

    def _rate(num: int, den: int) -> float:
        return round(num / den, 3) if den > 0 else 0.0

    by_cat: Dict[str, Dict[str, Any]] = {}
    for cat in sorted({r["category"] for r in results}):
        crows = [r for r in results if r["category"] == cat]
        cpos = [r for r in crows if r["kind"] in ("exists", "partial")]
        cneg = [r for r in crows if r["kind"] == "none"]
        by_cat[cat] = {
            "count": len(crows),
            "search_recall": _rate(sum(1 for r in cpos if r["found_in_search"]), len(cpos)) if cpos else None,
            "recall_at_12": _rate(sum(1 for r in cpos if r["survived_prefilter"]), len(cpos)) if cpos else None,
            "e2e_recall": _rate(sum(1 for r in cpos if r["e2e_ok"]), len(cpos)) if cpos else None,
            "false_close_rate": _rate(sum(1 for r in cneg if r["false_close"]), len(cneg)) if cneg else None,
            "neg_partial_rate": _rate(sum(1 for r in cneg if r["neg_partial"]), len(cneg)) if cneg else None,
        }

    buckets: Dict[str, List[str]] = {}
    for r in results:
        if r["bucket"] != "ok":
            buckets.setdefault(r["bucket"], []).append(r["id"])

    quotes_given = sum(r["quotes_given"] for r in results)
    quotes_verified = sum(r["quotes_verified"] for r in results)

    unique_contrib: Counter[str] = Counter()
    source_errors: Counter[str] = Counter()
    for r in results:
        for s in r.get("unique_sources") or []:
            unique_contrib[s] += 1
        for st in r.get("sources") or []:
            if st.get("status") in ("error", "rate_limited", "circuit_open"):
                source_errors[f"{st.get('name')}:{st.get('status')}"] += 1

    latencies = [r["latency_ms"] for r in results]
    return {
        "total_cases": n_all,
        "positive_cases": n_pos,
        "negative_cases": n_neg,
        "search_recall_all": _rate(sum(1 for r in positives if r["found_in_search"]), n_pos),
        "search_recall_at_12": _rate(sum(1 for r in positives if r["survived_prefilter"]), n_pos),
        "e2e_recall": _rate(sum(1 for r in positives if r["e2e_ok"]), n_pos),
        "false_close_rate": _rate(sum(1 for r in negatives if r["false_close"]), n_neg),
        "neg_partial_rate": _rate(sum(1 for r in negatives if r["neg_partial"]), n_neg),
        "insufficient_search_rate": _rate(sum(1 for r in results if r["verdict"] == "insufficient_search"), n_all),
        "quote_verification_rate": _rate(quotes_verified, quotes_given),
        "latency_median_ms": percentile(latencies, 50),
        "latency_p95_ms": percentile(latencies, 95),
        "avg_llm_calls": round(sum(r["llm_calls"] for r in results) / n_all, 2) if n_all else 0.0,
        "avg_prompt_tokens": round(sum(r["prompt_tokens_est"] for r in results) / n_all, 1) if n_all else 0.0,
        "avg_output_tokens": round(sum(r["output_tokens_est"] for r in results) / n_all, 1) if n_all else 0.0,
        "by_category": by_cat,
        "failure_buckets": buckets,
        "unique_source_contribution": dict(unique_contrib),
        "source_errors": dict(source_errors),
    }


def tuning_hints(metrics: Dict[str, Any]) -> List[str]:
    hints: List[str] = []
    buckets = metrics.get("failure_buckets") or {}
    counts = {k: len(v) for k, v in buckets.items() if k != "false_close"}
    if counts:
        top = max(counts, key=lambda k: counts[k])
        if top == "search_miss":
            hints.append("search_miss dominates: tune query writer prompts or add/enable search sources.")
        elif top == "prefilter_drop":
            hints.append("prefilter_drop dominates: raise max_candidates or adjust lexical/rank weights in prefilter.")
        elif top == "judge_missed":
            hints.append("judge_missed dominates: tighten judge prompt rubric or upgrade judge model.")
        elif top == "quote_unverified":
            hints.append("quote_unverified dominates: relax quote normalization or instruct judge to quote shorter verbatim spans.")
        elif top == "insufficient_search":
            hints.append("insufficient_search dominates: check source API keys, rate limits, and deadline budget.")
    if metrics.get("false_close_rate", 0.0) > 0:
        hints.append("false_close_rate > 0 on negatives: tighten judge strictness for same_idea.")
    if not hints:
        hints.append("No dominant failure mode detected in this run.")
    return hints


def load_dataset(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def select_cases(
    dataset: Dict[str, Any],
    *,
    split: str = "dev",
    case_ids: Optional[Iterable[str]] = None,
) -> Tuple[List[Dict[str, Any]], int]:
    all_cases = dataset.get("cases") or []
    wanted = {c.strip() for c in case_ids if c.strip()} if case_ids else None
    selected: List[Dict[str, Any]] = []
    excluded_unverified = 0
    for c in all_cases:
        if split != "all" and c.get("split") != split:
            continue
        if wanted is not None and c.get("id") not in wanted:
            continue
        if not c.get("verified", False):
            excluded_unverified += 1
            continue
        selected.append(c)
    return selected, excluded_unverified


def _git_commit() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True).strip()
    except Exception:
        return "unknown"


def render_report_md(
    metrics_by_split: Dict[str, Dict[str, Any]],
    rows: List[Dict[str, Any]],
    *,
    excluded_unverified: int,
    config: Dict[str, Any],
) -> str:
    lines: List[str] = [
        "# Prior-Art Evaluation Report",
        "",
        f"- **Date:** {config.get('date')}",
        f"- **Git commit:** `{config.get('git_commit')}`",
        f"- **Mode:** `{config.get('mode')}`",
        f"- **Provider / Model:** `{config.get('provider')}` / `{config.get('model')}` (judge: `{config.get('judge_model')}`)",
        f"- **PROMPT_VERSION:** `{config.get('prompt_version')}`",
        f"- **Excluded unverified cases:** {excluded_unverified}",
        "",
    ]

    for sp, m in metrics_by_split.items():
        lines.extend([
            f"## Summary ({sp})",
            "",
            "| Metric | Value |",
            "| --- | --- |",
            f"| Cases (pos / neg) | {m['total_cases']} ({m['positive_cases']} / {m['negative_cases']}) |",
            f"| Search recall@all | {m['search_recall_all']:.3f} |",
            f"| Search recall@12 | {m['search_recall_at_12']:.3f} |",
            f"| End-to-end recall | {m['e2e_recall']:.3f} |",
            f"| False-close rate (neg) | {m['false_close_rate']:.3f} |",
            f"| Partial rate (neg) | {m['neg_partial_rate']:.3f} |",
            f"| Insufficient-search rate | {m['insufficient_search_rate']:.3f} |",
            f"| Quote verification rate | {m['quote_verification_rate']:.3f} |",
            f"| Latency median / p95 (ms) | {m['latency_median_ms']} / {m['latency_p95_ms']} |",
            f"| Avg LLM calls | {m['avg_llm_calls']} |",
            f"| Unique source contrib | {json.dumps(m['unique_source_contribution'])} |",
            f"| Source errors | {json.dumps(m['source_errors'])} |",
            "",
            f"### Per-category ({sp})",
            "",
            "| Category | N | Search Recall | Recall@12 | E2E Recall | False-Close | Neg-Partial |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ])
        for cat, cm in m["by_category"].items():
            fmt = lambda v: "—" if v is None else f"{v:.3f}"
            lines.append(
                f"| {cat} | {cm['count']} | {fmt(cm['search_recall'])} | {fmt(cm['recall_at_12'])} | {fmt(cm['e2e_recall'])} | {fmt(cm['false_close_rate'])} | {fmt(cm['neg_partial_rate'])} |"
            )
        lines.extend(["", f"### Failure Buckets ({sp})", ""])
        if m["failure_buckets"]:
            for bk, ids in sorted(m["failure_buckets"].items()):
                lines.append(f"- **{bk}** ({len(ids)}): {', '.join(ids)}")
        else:
            lines.append("- None")
        lines.extend(["", f"### What to tune first ({sp})", ""])
        for h in tuning_hints(m):
            lines.append(f"- {h}")
        lines.append("")

    lines.extend([
        "## Per-case Results",
        "",
        "| Case | Split | Category | Verdict | Matched | Bucket | Best Rank | Latency ms |",
        "| --- | --- | --- | --- | --- | --- | ---: | ---: |",
    ])
    for r in rows:
        lines.append(
            f"| {r['id']} | {r['split']} | {r['category']} | {r['verdict']} | {'yes' if r['e2e_ok'] else 'no'} | {r['bucket']} | {r['best_rank'] if r['best_rank'] is not None else '—'} | {r['latency_ms']} |"
        )
    return "\n".join(lines) + "\n"


def _make_mock_runner(case: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Deterministic offline mock producing crafted traces covering every failure bucket."""
    cid = case["id"]
    exp = case["expected"]
    exp_papers = exp.get("papers") or []
    t0 = time.perf_counter()

    merged: List[Dict[str, Any]] = []
    candidates: List[Dict[str, Any]] = []
    judgements: List[Dict[str, Any]] = []
    closest: List[Dict[str, Any]] = []
    v_status = "no_close_match"

    if case["category"] in ("exists_classic", "exists_recent", "partial") and exp_papers:
        ep = exp_papers[0]
        p_dict = {
            "source": "semantic_scholar",
            "source_id": f"mock-{cid}",
            "title": ep["title"],
            "arxiv_id": ep.get("arxiv_id"),
            "doi": ep.get("doi"),
            "year": ep.get("year"),
            "rank": 1,
            "sources": ["semantic_scholar"] if cid.endswith("1") else ["semantic_scholar", "openalex"],
        }
        if cid in ("classic-05", "recent-04"):
            # Simulated search_miss
            v_status = "no_close_match"
        elif cid == "classic-07":
            # Simulated prefilter_drop
            p_dict["rank"] = 18
            merged = [p_dict]
            v_status = "no_close_match"
        elif cid == "partial-03":
            # Simulated quote_unverified downgrade
            merged = [p_dict]
            candidates = [p_dict]
            judgements = [{"key": "c1", "label": "partial_overlap", "quote": "bad quote", "quote_verified": False, "reason": "downgraded"}]
            v_status = "partial_overlap"
        elif cid == "classic-03":
            # Simulated judge_missed
            merged = [p_dict]
            candidates = [p_dict]
            judgements = [{"key": "c1", "label": "background", "quote": None, "quote_verified": False, "reason": "missed"}]
            v_status = "no_close_match"
        else:
            merged = [p_dict]
            candidates = [p_dict]
            lbl = exp.get("min_label") or "same_idea"
            judgements = [{"key": "c1", "label": lbl, "quote": "verbatim excerpt", "quote_verified": True, "reason": "match"}]
            closest = [p_dict]
            v_status = "close_match" if lbl == "same_idea" else "partial_overlap"
    elif case["category"] == "negative_vague":
        v_status = "close_match" if cid == "neg-vague-03" else "no_close_match"
    elif case["category"] == "negative_odd":
        v_status = "partial_overlap" if cid == "neg-odd-01" else "no_close_match"

    ms = round((time.perf_counter() - t0) * 1000.0 + 12.0, 1)
    timings = {"total_ms": ms, "llm_calls": 2, "prompt_tokens_est": 400, "output_tokens_est": 120}
    trace = {
        "queries": [case["idea"]["title"][:60]],
        "merged_papers": merged,
        "candidates": candidates,
        "sources": [
            {"name": "semantic_scholar", "status": "ok", "count": len(merged)},
            {"name": "openalex", "status": "ok", "count": len(merged)},
        ],
        "judgements": judgements,
        "verdict": {"status": v_status, "closest": closest},
        "timings": timings,
    }
    return trace, timings


async def run_eval(
    cases: List[Dict[str, Any]],
    *,
    live: bool,
    provider: Optional[str],
    model: Optional[str],
    judge_model: Optional[str],
    force: bool,
    max_cost_calls: int,
) -> List[Dict[str, Any]]:
    est_calls = len(cases) * 2
    if est_calls > max_cost_calls:
        raise RuntimeError(f"Estimated LLM calls ({est_calls}) exceeds --max-cost-calls ({max_cost_calls}).")

    rows: List[Dict[str, Any]] = []
    for case in cases:
        if live:
            trace: Dict[str, Any] = {}
            idea = IdeaInput(id=case["id"], **case["idea"])
            verdict, timings = await check_idea_with_timings(
                idea,
                provider=provider,
                model=(judge_model or model),
                force=force,
                trace=trace,
            )
            trace["verdict"] = verdict.model_dump()
            trace["timings"] = timings
        else:
            trace, _timings = _make_mock_runner(case)
        rows.append(attribute_case(case, trace))
    return rows


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Prior-art evaluation harness (Task 8 of 8)")
    parser.add_argument("--dataset", default=str(DEFAULT_DATASET_PATH))
    parser.add_argument("--live", action="store_true", help="Run real sources and real LLM")
    parser.add_argument("--mock", action="store_true", help="Run deterministic offline mock")
    parser.add_argument("--yes", action="store_true", help="Skip confirmation prompt in --live mode")
    parser.add_argument("--provider", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--judge-model", default=None)
    parser.add_argument("--split", choices=["dev", "holdout", "all"], default="dev")
    parser.add_argument("--cases", default=None, help="Comma-separated case ids")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--max-cost-calls", type=int, default=200)
    parser.add_argument("--out", default=None, help="Output markdown report path")
    args = parser.parse_args(argv)

    if not args.live and not args.mock:
        parser.print_help()
        return 0

    dataset = load_dataset(Path(args.dataset))
    case_ids = args.cases.split(",") if args.cases else None
    cases, excluded = select_cases(dataset, split=args.split, case_ids=case_ids)

    est_llm = len(cases) * 2
    if est_llm > args.max_cost_calls:
        print(f"Aborting: estimated {est_llm} LLM calls exceeds --max-cost-calls={args.max_cost_calls}.", file=sys.stderr)
        return 2

    if args.live and not args.yes:
        print(f"Live eval: {len(cases)} cases, ~{est_llm} LLM calls, ~{len(cases) * 2} Semantic Scholar requests.")
        ans = input("Proceed? [y/N]: ").strip().lower()
        if ans not in ("y", "yes"):
            print("Aborted.")
            return 0

    rows = asyncio.run(
        run_eval(
            cases,
            live=args.live,
            provider=args.provider,
            model=args.model,
            judge_model=args.judge_model,
            force=args.force,
            max_cost_calls=args.max_cost_calls,
        )
    )

    metrics_by_split: Dict[str, Dict[str, Any]] = {}
    for sp in ("dev", "holdout"):
        sp_rows = [r for r in rows if r["split"] == sp]
        if sp_rows:
            metrics_by_split[sp] = compute_metrics(sp_rows)

    config = {
        "date": datetime.now(timezone.utc).isoformat(),
        "git_commit": _git_commit(),
        "mode": "live" if args.live else "mock",
        "provider": args.provider or "default",
        "model": args.model or "default",
        "judge_model": args.judge_model or args.model or "default",
        "prompt_version": PROMPT_VERSION,
        "split": args.split,
    }
    md = render_report_md(metrics_by_split, rows, excluded_unverified=excluded, config=config)

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    out_md = Path(args.out) if args.out else (DEFAULT_REPORTS_DIR / f"{ts}.md")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_json = out_md.with_suffix(".json")
    out_md.write_text(md, encoding="utf-8")
    out_json.write_text(
        json.dumps({"config": config, "excluded_unverified": excluded, "metrics": metrics_by_split, "cases": rows}, indent=2),
        encoding="utf-8",
    )
    print(md)
    print(f"Saved: {out_md} and {out_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
