"""
src/novelty/sources/merge.py
File use: Deterministic deduplication, field merging, exclude_ids filtering,
and multi-source ranking for prior-art search results.
"""

from typing import Iterable, List, Optional, Set

from src.novelty.sources.schemas import (
    SourcePaper,
    normalize_arxiv_id,
    normalize_doi,
    normalize_openalex_id,
    normalize_title,
)


def _title_tokens(norm_title: str) -> Set[str]:
    return {tok for tok in norm_title.split() if tok}


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _has_strong_id(p: SourcePaper) -> bool:
    return bool(p.doi or p.arxiv_id or p.openalex_id)


def _exact_keys(p: SourcePaper) -> List[str]:
    keys: List[str] = []
    if p.doi:
        keys.append(f"doi:{p.doi.lower()}")
    if p.arxiv_id:
        keys.append(f"arxiv:{p.arxiv_id.lower()}")
    if p.openalex_id:
        keys.append(f"oa:{p.openalex_id.upper()}")
    nt = normalize_title(p.title)
    if nt:
        keys.append(f"title:{nt}")
    return keys


def _expand_exclude_ids(exclude_ids: Optional[Iterable[str]]) -> Set[str]:
    out: Set[str] = set()
    for raw in exclude_ids or ():
        s = str(raw or "").strip()
        if not s:
            continue
        out.add(s.lower())
        d = normalize_doi(s)
        if d:
            out.add(f"doi:{d}")
        a = normalize_arxiv_id(s)
        if a:
            out.add(f"arxiv:{a}")
        o = normalize_openalex_id(s)
        if o:
            out.add(f"oa:{o.upper()}")
    return out


def _is_excluded(p: SourcePaper, excluded: Set[str]) -> bool:
    if not excluded:
        return False
    if p.source_id.lower() in excluded:
        return True
    if p.doi and (p.doi.lower() in excluded or f"doi:{p.doi.lower()}" in excluded):
        return True
    if p.arxiv_id and (p.arxiv_id.lower() in excluded or f"arxiv:{p.arxiv_id.lower()}" in excluded):
        return True
    if p.openalex_id and (p.openalex_id.lower() in excluded or f"oa:{p.openalex_id.upper()}" in excluded):
        return True
    return False


def _merge_into(target: SourcePaper, incoming: SourcePaper) -> None:
    # Prefer longest non-snippet abstract
    t_abs = (target.abstract or "").strip()
    i_abs = (incoming.abstract or "").strip()
    if i_abs:
        if target.abstract_is_snippet and not incoming.abstract_is_snippet:
            target.abstract = i_abs
            target.abstract_is_snippet = False
        elif target.abstract_is_snippet == incoming.abstract_is_snippet and len(i_abs) > len(t_abs):
            target.abstract = i_abs
        elif not t_abs:
            target.abstract = i_abs
            target.abstract_is_snippet = incoming.abstract_is_snippet

    # Union IDs
    target.doi = target.doi or incoming.doi
    target.arxiv_id = target.arxiv_id or incoming.arxiv_id
    target.openalex_id = target.openalex_id or incoming.openalex_id

    # URLs (prefer pdf_url if available, union oa_urls)
    if not target.pdf_url and incoming.pdf_url:
        target.pdf_url = incoming.pdf_url
    if not target.url and incoming.url:
        target.url = incoming.url
    oa_merged = list(target.oa_urls or [])
    for u in ([incoming.pdf_url] if incoming.pdf_url else []) + list(incoming.oa_urls or []):
        if u and u not in oa_merged:
            oa_merged.append(u)
    target.oa_urls = oa_merged

    # Venue, year, published_date, authors
    if not target.venue and incoming.venue:
        target.venue = incoming.venue
    if target.year is None and incoming.year is not None:
        target.year = incoming.year
    if not target.published_date and incoming.published_date:
        target.published_date = incoming.published_date
    if len(incoming.authors) > len(target.authors):
        target.authors = list(incoming.authors)

    # Max citation count
    if incoming.citation_count is not None:
        if target.citation_count is None or incoming.citation_count > target.citation_count:
            target.citation_count = incoming.citation_count

    # Prefer "paper" kind over "web" if any source classified it as paper
    if target.kind == "web" and incoming.kind == "paper":
        target.kind = "paper"

    # Best (lowest) rank
    if incoming.rank < target.rank:
        target.rank = incoming.rank

    # Union sources preserving order
    src_list = list(target.sources or [target.source])
    for s in (incoming.sources or [incoming.source]):
        if s not in src_list:
            src_list.append(s)
    target.sources = src_list


def merge_papers(
    papers: List[SourcePaper],
    exclude_ids: Optional[Iterable[str]] = None,
) -> List[SourcePaper]:
    """Deduplicate, merge metadata, filter exclude_ids, and return deterministically ranked results."""
    excluded = _expand_exclude_ids(exclude_ids)
    merged: List[SourcePaper] = []
    key_to_idx: dict[str, int] = {}
    title_toks: List[Set[str]] = []

    for raw in papers:
        p = raw.model_copy(deep=True)
        if not p.sources:
            p.sources = [p.source]
        if _is_excluded(p, excluded):
            continue

        keys = _exact_keys(p)
        match_idx: Optional[int] = None
        for k in keys:
            if k in key_to_idx:
                match_idx = key_to_idx[k]
                break

        nt = normalize_title(p.title)
        toks = _title_tokens(nt)

        # Fuzzy match for items lacking strong IDs (Jaccard >= 0.9 AND year within 1)
        if match_idx is None and toks and not _has_strong_id(p):
            for idx, existing in enumerate(merged):
                if _has_strong_id(existing) and existing.year is not None and p.year is not None:
                    year_ok = abs(existing.year - p.year) <= 1
                elif existing.year is not None and p.year is not None:
                    year_ok = abs(existing.year - p.year) <= 1
                else:
                    year_ok = True
                if year_ok and _jaccard(toks, title_toks[idx]) >= 0.9:
                    match_idx = idx
                    break

        if match_idx is not None:
            _merge_into(merged[match_idx], p)
            for k in _exact_keys(merged[match_idx]):
                key_to_idx[k] = match_idx
        else:
            idx = len(merged)
            merged.append(p)
            title_toks.append(toks)
            for k in keys:
                key_to_idx[k] = idx

    # Deterministic ranking: most sources -> lowest rank -> highest citation_count -> normalized title
    merged.sort(
        key=lambda x: (
            -len(x.sources),
            x.rank,
            -(x.citation_count if x.citation_count is not None else -1),
            normalize_title(x.title),
        )
    )
    return merged
