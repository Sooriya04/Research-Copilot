"""
src/novelty/prior_art/verdict.py
File use: Deterministic in-code prior-art verdict calculation and fixed summary templates.
Never outputs claims of originality as fact.
"""

from typing import Dict, List

from src.novelty.prior_art.schemas import (
    Candidate,
    ClosestPaper,
    Coverage,
    Judgement,
    Verdict,
    VerdictStatus,
)

_LABEL_RANK = {
    "same_idea": 0,
    "partial_overlap": 1,
    "background": 2,
    "unrelated": 3,
}


def compute_verdict(
    *,
    candidates: List[Candidate],
    judgements: List[Judgement],
    coverage: Coverage,
    judge_failed: bool = False,
) -> Verdict:
    """Compute Verdict deterministically from verified judgements and search adequacy."""
    cand_by_key: Dict[str, Candidate] = {c.key: c for c in candidates}
    judged_pairs = [
        (cand_by_key[j.key], j)
        for j in judgements
        if j.key in cand_by_key
    ]

    same_matches = [(c, j) for c, j in judged_pairs if j.label == "same_idea"]
    partial_matches = [(c, j) for c, j in judged_pairs if j.label == "partial_overlap"]
    background_matches = [(c, j) for c, j in judged_pairs if j.label == "background"]

    # Sort each bucket by prefilter_score descending
    same_matches.sort(key=lambda x: -x[0].prefilter_score)
    partial_matches.sort(key=lambda x: -x[0].prefilter_score)
    background_matches.sort(key=lambda x: -x[0].prefilter_score)

    strong = same_matches + partial_matches
    selected = list(strong[:5])
    if not strong:
        selected = list(background_matches[:3])
    elif len(selected) < 3 and background_matches:
        selected.extend(background_matches[: 3 - len(selected)])

    closest: List[ClosestPaper] = [
        ClosestPaper(
            title=c.title,
            year=c.year,
            authors=list(c.authors or [])[:3],
            venue=c.venue,
            url=c.url,
            pdf_url=c.pdf_url,
            doi=c.doi,
            arxiv_id=c.arxiv_id,
            citation_count=c.citation_count,
            sources=list(c.sources or [c.source]),
            label=j.label,
            overlaps=list(j.overlaps or []),
            quote=j.quote if j.quote_verified else None,
            quote_verified=bool(j.quote_verified),
            differs=j.differs,
            recent=bool(c.recent),
            judged_on=j.judged_on,
        )
        for c, j in selected[:5]
    ]

    # Adequacy check for "no_close_match" and honest coverage reporting
    ok_sources = [s.name for s in coverage.sources if s.status == "ok"]
    degraded_sources = [
        f"{s.name} {s.status}"
        for s in coverage.sources
        if s.status in ("rate_limited", "circuit_open", "error")
    ]
    judged_count = len(judged_pairs)
    with_abs_count = sum(1 for c, _ in judged_pairs if c.judged_on != "title_only")
    abs_ratio = (with_abs_count / judged_count) if judged_count > 0 else 0.0

    lack_reasons: List[str] = []
    if judge_failed:
        lack_reasons.append("judge call failed")
    if coverage.queries and len(coverage.queries) < 2:
        lack_reasons.append("fewer than 2 search queries")
    if len(ok_sources) < 2:
        lack_reasons.append(f"only {len(ok_sources)} source responded" if len(ok_sources) == 1 else "no sources responded")
    if coverage.papers_searched < 20:
        lack_reasons.append("fewer than 20 papers found")
    if judged_count < 5:
        lack_reasons.append("fewer than 5 candidates judged")
    if judged_count > 0 and abs_ratio < 0.5:
        lack_reasons.append("most candidates had no abstract")

    for r in lack_reasons + degraded_sources:
        if r not in coverage.caveats:
            coverage.caveats.append(r)

    cov_note = f" (limited search coverage: {'; '.join(lack_reasons)})" if lack_reasons else ""
    status: VerdictStatus
    if same_matches:
        status = "close_match"
        top_c, top_j = same_matches[0]
        ov_txt = ", ".join(top_j.overlaps) if top_j.overlaps else "core idea"
        diff_txt = f"; {top_j.differs}" if top_j.differs else ""
        summary = f"Closest: {top_c.title} ({top_c.year or 'n/d'}) — overlaps on {ov_txt}{diff_txt}.{cov_note}"
    elif partial_matches:
        status = "partial_overlap"
        top_c, top_j = partial_matches[0]
        ov_txt = ", ".join(top_j.overlaps) if top_j.overlaps else "related elements"
        diff_txt = f"; {top_j.differs}" if top_j.differs else ""
        summary = f"Closest: {top_c.title} ({top_c.year or 'n/d'}) — overlaps on {ov_txt}{diff_txt}.{cov_note}"
    elif not lack_reasons:
        status = "no_close_match"
        src_txt = ", ".join(ok_sources) if ok_sources else "configured sources"
        summary = (
            f"No close match among {coverage.papers_searched} papers searched across {src_txt} "
            f"(last {coverage.recent_window_months} months included). This does not guarantee originality."
        )
    else:
        status = "insufficient_search"
        reason_txt = "; ".join(lack_reasons)
        summary = f"Search coverage was insufficient to rule out overlap ({reason_txt})."

    return Verdict(
        status=status,
        closest=closest,
        summary=summary,
        coverage=coverage,
    )
