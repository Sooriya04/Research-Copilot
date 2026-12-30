"""
src/novelty/prior_art/prefilter.py
File use: Deterministic lexical + multi-source + rank + recency candidate prefilter
selecting top candidates (default 12, max 20) while preserving at least 3 recent candidates.
"""

from datetime import date, timedelta
import math
import re
from typing import List, Optional, Set

from src.novelty.prior_art.schemas import Candidate, IdeaInput, JudgedOn
from src.novelty.sources.schemas import SourcePaper

_STEM_STOP = frozenset({
    "the", "and", "for", "with", "from", "that", "this", "are", "was", "were",
    "into", "over", "under", "using", "use", "via", "based", "model", "models",
})


def _stems(text: Optional[str]) -> Set[str]:
    if not text:
        return set()
    out: Set[str] = set()
    for tok in re.findall(r"[a-z0-9]+", text.lower()):
        if len(tok) < 2 or tok in _STEM_STOP:
            continue
        # Lightweight deterministic suffix trimming
        if len(tok) > 5 and tok.endswith("ing"):
            tok = tok[:-3]
        elif len(tok) > 4 and tok.endswith("ed"):
            tok = tok[:-2]
        elif len(tok) > 4 and tok.endswith("s") and not tok.endswith("ss"):
            tok = tok[:-1]
        out.add(tok)
    return out


def _lexical_overlap(idea_tokens: Set[str], paper_tokens: Set[str]) -> float:
    if not idea_tokens or not paper_tokens:
        return 0.0
    inter = len(idea_tokens & paper_tokens)
    if inter == 0:
        return 0.0
    # Blend containment (idea coverage) and Jaccard for stability across short titles vs full abstracts
    coverage = inter / len(idea_tokens)
    jacc = inter / len(idea_tokens | paper_tokens)
    return 0.7 * coverage + 0.3 * jacc


def is_paper_recent(paper: SourcePaper, recent_months: int = 12, today: Optional[date] = None) -> bool:
    ref = today or date.today()
    cutoff = ref - timedelta(days=int(recent_months) * 30)
    if paper.published_date and len(paper.published_date) >= 4:
        try:
            d_str = paper.published_date[:10]
            if len(d_str) == 10:
                return date.fromisoformat(d_str) >= cutoff
            if len(d_str) >= 7:
                y, m = int(d_str[:4]), int(d_str[5:7])
                return date(y, m, 1) >= date(cutoff.year, cutoff.month, 1)
        except ValueError:
            pass
    if paper.year is not None:
        return int(paper.year) >= cutoff.year
    return False


def _judged_on_label(paper: SourcePaper) -> JudgedOn:
    abs_clean = (paper.abstract or "").strip()
    if not abs_clean:
        return "title_only"
    if paper.abstract_is_snippet:
        return "snippet"
    return "abstract"


def prefilter_candidates(
    idea: IdeaInput,
    papers: List[SourcePaper],
    *,
    max_candidates: int = 12,
    recent_months: int = 12,
    min_recent: int = 3,
    today: Optional[date] = None,
) -> List[Candidate]:
    """
    Score and select top `max_candidates` papers (3..20).
    Always retains at least `min_recent` recent papers when available.
    """
    cap = max(1, min(int(max_candidates), 20))
    idea_text = " ".join(p for p in (idea.title, idea.summary, idea.mechanism, idea.problem) if p)
    idea_tokens = _stems(idea_text)

    scored: List[Candidate] = []
    for p in papers:
        paper_tokens = _stems(f"{p.title} {p.abstract or ''}")
        lex = _lexical_overlap(idea_tokens, paper_tokens)
        n_src = max(1, len(p.sources or [p.source]))
        multi_bonus = min(1.0, (n_src - 1) / 2.0)
        best_rank = max(1, int(p.rank or 1))
        rank_score = 1.0 / (1.0 + best_rank)
        recent = is_paper_recent(p, recent_months=recent_months, today=today)
        recent_bonus = 1.0 if recent else 0.0
        cites = max(0, int(p.citation_count or 0))
        cite_bonus = min(1.0, math.log1p(cites) / math.log1p(1000)) if cites > 0 else 0.0

        score = round(
            0.45 * lex + 0.18 * multi_bonus + 0.17 * rank_score + 0.10 * recent_bonus + 0.10 * cite_bonus,
            4,
        )
        scored.append(
            Candidate(
                key="",  # assigned after final selection
                source=p.source,
                source_id=p.source_id,
                title=p.title,
                abstract=p.abstract,
                year=p.year,
                published_date=p.published_date,
                authors=list(p.authors or []),
                venue=p.venue,
                doi=p.doi,
                arxiv_id=p.arxiv_id,
                openalex_id=p.openalex_id,
                url=p.url,
                pdf_url=p.pdf_url,
                citation_count=p.citation_count,
                kind=p.kind,
                sources=list(p.sources or [p.source]),
                abstract_is_snippet=bool(p.abstract_is_snippet),
                recent=recent,
                best_rank=best_rank,
                prefilter_score=score,
                judged_on=_judged_on_label(p),
            )
        )

    scored.sort(key=lambda c: (-c.prefilter_score, c.best_rank, c.title.lower()))
    selected = scored[:cap]

    # Ensure at least `min_recent` recent candidates if enough exist in scored
    if min_recent > 0 and len(scored) > cap:
        recent_in_sel = sum(1 for c in selected if c.recent)
        if recent_in_sel < min_recent:
            sel_ids = {(c.source, c.source_id, c.title) for c in selected}
            extra_recent = [
                c for c in scored[cap:]
                if c.recent and (c.source, c.source_id, c.title) not in sel_ids
            ]
            needed = min(min_recent - recent_in_sel, len(extra_recent))
            if needed > 0:
                # Replace the lowest-scoring non-recent items in `selected`
                replace_idxs = [
                    i for i in range(len(selected) - 1, -1, -1)
                    if not selected[i].recent
                ][:needed]
                for r_idx, rec_cand in zip(replace_idxs, extra_recent[:needed]):
                    selected[r_idx] = rec_cand
                selected.sort(key=lambda c: (-c.prefilter_score, c.best_rank, c.title.lower()))

    for idx, c in enumerate(selected, start=1):
        c.key = f"c{idx}"
    return selected
