"""
src/novelty/expansion.py
File use: Deterministic, domain-agnostic corpus expansion for Novelty generation (no LLM calls).
- Collects candidates from citations of selected papers (OpenAlex + Semantic Scholar)
  and related-work search (queries built from selected papers' titles, abstracts, and excerpts).
- Reuses src/novelty/sources (merge_papers, search_prior_art, reconstruct_abstract).
- Ranks by relevance first, then recency (default 18 months) and citations; keeps up to 50 without weak padding.
- Fetches full text ONLY for open-access PDFs and runs Part A `extract_excerpts_from_chunks` on them.
- Caches results in a dedicated SQLite table (`novelty_corpus_expansion_cache`), separate from `library_papers`.
"""

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import aiosqlite
import httpx
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import settings
from src.core.database import get_sqlite_db_path
from src.core.logger import logger
from src.ingest.pdf_source import verify_pdf_matches_paper
from src.ingest.safe_fetch import safe_fetch_pdf
from src.novelty.ideation.excerpts import ChunkRow, extract_excerpts_from_chunks, get_author_excerpts
from src.novelty.prior_art.prefilter import is_paper_recent
from src.novelty.sources import (
    SourcePaper,
    merge_papers,
    normalize_title,
    reconstruct_abstract,
    search_prior_art,
)
from src.novelty.sources.base import DEFAULT_TIMEOUT, fetch_json_with_retries
from src.novelty.sources.openalex import OPENALEX_SELECT, OPENALEX_WORKS_URL
from src.novelty.sources.schemas import normalize_arxiv_id, normalize_doi, normalize_openalex_id
from src.novelty.sources.semantic_scholar import S2_FIELDS
from src.papers.identity import ResolvedPaper, resolve_paper

DEFAULT_MAX_EXPANDED = 50
DEFAULT_RECENT_MONTHS = 18
DEFAULT_MAX_FULL_TEXT = 8
CACHE_TTL_HOURS = 24

_STOPWORDS = frozenset({
    "a", "an", "the", "and", "or", "but", "if", "then", "else", "for", "of", "to",
    "in", "on", "at", "by", "with", "from", "as", "is", "are", "was", "were", "be",
    "been", "being", "that", "this", "these", "those", "it", "its", "we", "our",
    "they", "their", "using", "use", "used", "via", "into", "over", "under", "through",
    "between", "without", "within", "during", "before", "after", "based", "approach",
    "method", "methods", "study", "studies", "paper", "propose", "proposed", "present",
    "show", "shows", "shown", "results", "result", "analysis", "data", "also", "more",
    "most", "less", "can", "will", "which", "where", "when", "what", "how", "such",
    "than", "both", "each", "other", "have", "has", "had", "not", "only", "well",
    "however", "therefore", "while", "although", "including", "across", "among",
})
_TOKEN_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9\-]{2,}")


class ExpandedPaper(BaseModel):
    title: str
    year: Optional[int] = None
    published_date: Optional[str] = None
    authors: List[str] = Field(default_factory=list)
    venue: Optional[str] = None
    doi: Optional[str] = None
    arxiv_id: Optional[str] = None
    openalex_id: Optional[str] = None
    url: Optional[str] = None
    pdf_url: Optional[str] = None
    citation_count: Optional[int] = None
    source: str
    sources: List[str] = Field(default_factory=list)
    why_picked: str  # "citation" | "related_search" | "citation+related_search"
    evidence_level: str = "abstract"  # "full_text" | "abstract" | "title_only"
    abstract: Optional[str] = None
    excerpts: List[Dict[str, Any]] = Field(default_factory=list)
    relevance_score: float = 0.0
    recent: bool = False


class CorpusExpansionResult(BaseModel):
    seed_paper_ids: List[str]
    queries: List[str] = Field(default_factory=list)
    papers: List[ExpandedPaper] = Field(default_factory=list)
    sources_status: List[Dict[str, Any]] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    cached: bool = False
    total_candidates_seen: int = 0
    full_text_count: int = 0


def _content_tokens(text: Optional[str]) -> List[str]:
    if not text:
        return []
    return [
        tok.lower()
        for tok in _TOKEN_RE.findall(text)
        if tok.lower() not in _STOPWORDS and not tok.isdigit()
    ]


def build_expansion_queries(
    seed_papers: Sequence[Dict[str, Any]],
    *,
    max_queries: int = 6,
) -> List[str]:
    """Deterministically build domain-agnostic search queries from seed titles, abstracts, and excerpts."""
    queries: List[str] = []
    seen: Set[str] = set()
    global_counts: Counter[str] = Counter()
    excerpt_counts: Counter[str] = Counter()

    def _add(q: str) -> None:
        clean = " ".join((q or "").split())[:120].strip()
        if not clean or len(clean.split()) < 2:
            return
        low = clean.lower()
        if low not in seen and len(queries) < max_queries:
            seen.add(low)
            queries.append(clean)

    for sp in seed_papers:
        title = sp.get("title") or ""
        abstract = sp.get("abstract") or ""
        excerpts = sp.get("excerpts") or []

        t_toks = _content_tokens(title)
        # Preserve order, dedupe within title
        uniq_t = list(dict.fromkeys(t_toks))
        if uniq_t:
            _add(" ".join(uniq_t[:6]))

        global_counts.update(t_toks * 2)
        global_counts.update(_content_tokens(abstract))
        for ex in excerpts:
            etoks = _content_tokens(ex.get("text") or "")
            excerpt_counts.update(etoks)
            global_counts.update(etoks)

    top_global = [w for w, _ in global_counts.most_common(8)]
    if len(top_global) >= 3:
        _add(" ".join(top_global[:5]))
    if len(top_global) >= 6:
        _add(" ".join(top_global[2:7]))

    top_ex = [w for w, _ in excerpt_counts.most_common(6)]
    if len(top_ex) >= 3:
        _add(" ".join(top_ex[:5]))

    return queries[:max_queries]


async def _fetch_openalex_citations(
    seed: Dict[str, Any],
    client: httpx.AsyncClient,
    *,
    limit: int = 15,
) -> List[SourcePaper]:
    oa_id = normalize_openalex_id(seed.get("openalex_id") or seed.get("id"))
    doi = normalize_doi(seed.get("doi"))
    if not oa_id and not doi:
        return []

    target_oa = oa_id
    params_base: Dict[str, Any] = {}
    if getattr(settings, "openalex_email", None):
        params_base["mailto"] = settings.openalex_email
    if getattr(settings, "openalex_api_key", None):
        params_base["api_key"] = settings.openalex_api_key

    if not target_oa and doi:
        try:
            meta = await fetch_json_with_retries(
                client,
                f"{OPENALEX_WORKS_URL}/https://doi.org/{doi}",
                params={**params_base, "select": "id"},
                source_label="openalex_citations",
            )
            target_oa = normalize_openalex_id(meta.get("id"))
        except Exception:
            return []

    if not target_oa:
        return []

    data = await fetch_json_with_retries(
        client,
        OPENALEX_WORKS_URL,
        params={
            **params_base,
            "filter": f"cites:{target_oa}",
            "sort": "cited_by_count:desc",
            "per-page": limit,
            "select": OPENALEX_SELECT,
        },
        source_label="openalex_citations",
    )
    out: List[SourcePaper] = []
    for rank, item in enumerate(data.get("results") or [], start=1):
        if not isinstance(item, dict):
            continue
        title = (item.get("display_name") or item.get("title") or "").strip()
        if not title:
            continue
        ids = item.get("ids") if isinstance(item.get("ids"), dict) else {}
        prim = item.get("primary_location") if isinstance(item.get("primary_location"), dict) else {}
        oa_info = item.get("open_access") if isinstance(item.get("open_access"), dict) else {}
        pdf_url = prim.get("pdf_url") or oa_info.get("oa_url") or None
        arxiv_id = normalize_arxiv_id(ids.get("arxiv") or prim.get("landing_page_url"))
        if not pdf_url and arxiv_id:
            pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"
        src = prim.get("source") if isinstance(prim.get("source"), dict) else {}
        authors = [
            str(a.get("author", {}).get("display_name")).strip()
            for a in (item.get("authorships") or [])
            if isinstance(a, dict) and isinstance(a.get("author"), dict) and a["author"].get("display_name")
        ][:10]
        out.append(
            SourcePaper(
                source="openalex",
                source_id=str(normalize_openalex_id(item.get("id")) or title[:64]),
                title=title,
                abstract=reconstruct_abstract(item.get("abstract_inverted_index")),
                year=item.get("publication_year"),
                published_date=item.get("publication_date"),
                authors=authors,
                venue=src.get("display_name") or None,
                doi=normalize_doi(item.get("doi")),
                arxiv_id=arxiv_id,
                openalex_id=normalize_openalex_id(item.get("id")),
                url=prim.get("landing_page_url") or item.get("id"),
                pdf_url=pdf_url,
                citation_count=item.get("cited_by_count"),
                kind="paper",
                query="citation",
                rank=rank,
                sources=["openalex"],
                abstract_is_snippet=False,
            )
        )
    return out


async def _fetch_s2_citations(
    seed: Dict[str, Any],
    client: httpx.AsyncClient,
    *,
    limit: int = 15,
) -> List[SourcePaper]:
    doi = normalize_doi(seed.get("doi"))
    arxiv_id = normalize_arxiv_id(seed.get("arxiv_id"))
    s2_id = f"DOI:{doi}" if doi else (f"ARXIV:{arxiv_id}" if arxiv_id else None)
    if not s2_id:
        return []

    headers: Dict[str, str] = {"User-Agent": "ResearchCopilot/2.0"}
    api_key = (getattr(settings, "semantic_scholar_api_key", None) or "").strip() or None
    redact = [api_key] if api_key else []
    if api_key:
        headers["x-api-key"] = api_key

    data = await fetch_json_with_retries(
        client,
        f"https://api.semanticscholar.org/graph/v1/paper/{s2_id}/citations",
        params={"fields": S2_FIELDS, "limit": limit},
        headers=headers,
        redact_values=redact,
        source_label="semantic_scholar_citations",
    )
    out: List[SourcePaper] = []
    for rank, row in enumerate(data.get("data") or [], start=1):
        item = row.get("citingPaper") if isinstance(row, dict) else None
        if not isinstance(item, dict):
            continue
        title = (item.get("title") or "").strip()
        if not title:
            continue
        ext = item.get("externalIds") if isinstance(item.get("externalIds"), dict) else {}
        c_doi = normalize_doi(ext.get("DOI"))
        c_arx = normalize_arxiv_id(ext.get("ArXiv"))
        oa_pdf = item.get("openAccessPdf") if isinstance(item.get("openAccessPdf"), dict) else {}
        pdf_url = oa_pdf.get("url") or (f"https://arxiv.org/pdf/{c_arx}.pdf" if c_arx else None)
        authors = [
            str(a.get("name")).strip()
            for a in (item.get("authors") or [])
            if isinstance(a, dict) and a.get("name")
        ][:10]
        out.append(
            SourcePaper(
                source="semantic_scholar",
                source_id=str(item.get("paperId") or c_doi or c_arx or title[:64]),
                title=title,
                abstract=item.get("abstract") or None,
                year=item.get("year") if isinstance(item.get("year"), int) else None,
                published_date=item.get("publicationDate") or None,
                authors=authors,
                venue=item.get("venue") or None,
                doi=c_doi,
                arxiv_id=c_arx,
                url=item.get("url") or None,
                pdf_url=pdf_url,
                citation_count=item.get("citationCount") if isinstance(item.get("citationCount"), int) else None,
                kind="paper",
                query="citation",
                rank=rank,
                sources=["semantic_scholar"],
                abstract_is_snippet=False,
            )
        )
    return out


def _rank_and_filter_candidates(
    candidates: List[SourcePaper],
    seed_papers: Sequence[Dict[str, Any]],
    *,
    citation_keys: Set[str],
    max_candidates: int = DEFAULT_MAX_EXPANDED,
    recent_months: int = DEFAULT_RECENT_MONTHS,
    min_relevance: float = 0.06,
) -> List[Tuple[SourcePaper, float, bool, str]]:
    """
    Rank candidates by relevance first, then recency and citations.
    Never pad with weak matches (drops candidates below `min_relevance`).
    Returns list of (paper, relevance_score, is_recent, why_picked).
    """
    seed_text = " ".join(
        f"{sp.get('title') or ''} {sp.get('abstract') or ''}"
        for sp in seed_papers
    )
    seed_tokens = set(_content_tokens(seed_text))
    if not seed_tokens:
        return []

    scored: List[Tuple[float, float, SourcePaper, bool, str]] = []
    for p in candidates:
        p_tokens = set(_content_tokens(f"{p.title} {p.abstract or ''}"))
        inter = len(seed_tokens & p_tokens)
        if inter == 0:
            continue
        # Relevance: blend seed-token coverage and candidate-token precision
        rel = 0.6 * (inter / max(1, min(len(seed_tokens), 25))) + 0.4 * (inter / max(1, len(p_tokens)))
        rel = min(1.0, round(rel, 4))

        key = normalize_doi(p.doi) or normalize_arxiv_id(p.arxiv_id) or normalize_title(p.title)
        is_cit = key in citation_keys or p.query == "citation"
        is_rel = p.query != "citation"
        why = "citation+related_search" if (is_cit and is_rel) else ("citation" if is_cit else "related_search")

        # Never pad with weak matches
        if rel < min_relevance and not (is_cit and inter >= 2):
            continue

        rec = is_paper_recent(p, recent_months=recent_months)
        rec_bonus = 1.0 if rec else 0.0
        cites = max(0, int(p.citation_count or 0))
        cite_score = min(1.0, math.log1p(cites) / math.log1p(1000)) if cites > 0 else 0.0

        # Relevance dominates; recency and citations break ties / surface recent & key older papers
        combined = round(0.65 * rel + 0.20 * rec_bonus + 0.15 * cite_score, 4)
        scored.append((rel, combined, p, rec, why))

    scored.sort(key=lambda item: (-item[1], -item[0], -(item[2].citation_count or 0)))
    return [(p, rel, rec, why) for rel, _comb, p, rec, why in scored[:max_candidates]]


async def _extract_oa_full_text_excerpts(paper: SourcePaper) -> Tuple[str, List[Dict[str, Any]]]:
    """Fetch open-access PDF, verify title/authors, parse pages, and run Part A extractor."""
    pdf_url = paper.pdf_url or (f"https://arxiv.org/pdf/{paper.arxiv_id}.pdf" if paper.arxiv_id else None)
    if not pdf_url:
        return ("abstract" if paper.abstract else "title_only"), []
    try:
        data, _ = await safe_fetch_pdf(pdf_url)
        resolved_stub = ResolvedPaper(
            requested_id=paper.source_id,
            canonical_id=paper.doi or paper.arxiv_id or paper.source_id,
            title=paper.title,
            authors=list(paper.authors or []),
            doi=paper.doi,
            arxiv_id=paper.arxiv_id,
            pdf_url=pdf_url,
        )
        verify_pdf_matches_paper(data, resolved_stub)
        import fitz
        doc = fitz.open(stream=data, filetype="pdf")
        try:
            chunks: List[ChunkRow] = []
            for p_idx in range(len(doc)):
                txt = doc[p_idx].get_text("text") or ""
                if txt.strip():
                    chunks.append(ChunkRow(
                        paper_id=resolved_stub.canonical_id,
                        page_number=p_idx + 1,
                        chunk_index=p_idx,
                        section="",
                        content=txt,
                    ))
        finally:
            doc.close()
        if not chunks:
            return ("abstract" if paper.abstract else "title_only"), []
        excerpts = extract_excerpts_from_chunks(chunks)
        return "full_text", excerpts
    except Exception as exc:
        logger.debug("[Expansion] OA full-text skipped for '%s': %s", paper.title[:60], exc)
        return ("abstract" if paper.abstract else "title_only"), []


class ExpansionCache:
    """Dedicated SQLite cache for corpus expansion, separate from user library_papers."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or get_sqlite_db_path()
        self._initialized = False

    async def ensure_table(self) -> None:
        if self._initialized:
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.db_path)), exist_ok=True)
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                CREATE TABLE IF NOT EXISTS novelty_corpus_expansion_cache (
                    cache_key TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )
            await db.commit()
        self._initialized = True

    async def get(self, key: str) -> Optional[Dict[str, Any]]:
        await self.ensure_table()
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=CACHE_TTL_HOURS)).isoformat()
        async with aiosqlite.connect(self.db_path) as db:
            async with db.execute(
                "SELECT payload_json, created_at FROM novelty_corpus_expansion_cache WHERE cache_key = ?",
                (key,),
            ) as cur:
                row = await cur.fetchone()
            if not row:
                return None
            if row[1] < cutoff:
                return None
            try:
                return json.loads(row[0])
            except Exception:
                return None

    async def set(self, key: str, payload: Dict[str, Any]) -> None:
        await self.ensure_table()
        now = datetime.now(timezone.utc).isoformat()
        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT OR REPLACE INTO novelty_corpus_expansion_cache (cache_key, payload_json, created_at)
                VALUES (?, ?, ?)
                """,
                (key, json.dumps(payload), now),
            )
            await db.commit()


async def expand_corpus(
    paper_ids: Sequence[str],
    *,
    db: Optional[AsyncSession] = None,
    seed_metadata: Optional[Sequence[Dict[str, Any]]] = None,
    max_candidates: int = DEFAULT_MAX_EXPANDED,
    recent_months: int = DEFAULT_RECENT_MONTHS,
    fetch_full_text: bool = True,
    max_full_text: int = DEFAULT_MAX_FULL_TEXT,
    sources: Optional[Iterable[str]] = None,
    force: bool = False,
    cache: Optional[ExpansionCache] = None,
) -> CorpusExpansionResult:
    """
    Expand a corpus from `paper_ids` (or explicit `seed_metadata`) using citations + related-work search.
    Never modifies `library_papers` or `workspace_papers`.
    """
    clean_ids = [str(p).strip() for p in paper_ids if str(p).strip()]
    key_raw = json.dumps({
        "ids": sorted(clean_ids),
        "max": max_candidates,
        "recent": recent_months,
        "ft": fetch_full_text,
        "sources": sorted(list(sources)) if sources else None,
    }, sort_keys=True)
    cache_key = hashlib.sha256(key_raw.encode("utf-8")).hexdigest()
    eff_cache = cache or ExpansionCache()

    if not force:
        cached_payload = await eff_cache.get(cache_key)
        if isinstance(cached_payload, dict):
            cached_payload["cached"] = True
            return CorpusExpansionResult(**cached_payload)

    # 1. Gather seed metadata + Part A excerpts
    seeds: List[Dict[str, Any]] = []
    exclude_ids: List[str] = list(clean_ids)
    if seed_metadata:
        for sm in seed_metadata:
            seeds.append(dict(sm))
            for k in ("id", "doi", "arxiv_id", "openalex_id"):
                if sm.get(k):
                    exclude_ids.append(str(sm[k]))
    elif db is not None:
        for pid in clean_ids:
            res = await resolve_paper(db, pid)
            ex = await get_author_excerpts(res.canonical_id if res else pid, db=db)
            seeds.append({
                "id": res.canonical_id if res else pid,
                "title": (res.title if res else pid) or pid,
                "abstract": (res.abstract if res else "") or "",
                "doi": res.doi if res else None,
                "arxiv_id": res.arxiv_id if res else None,
                "openalex_id": res.openalex_id if res else None,
                "excerpts": ex,
            })
            if res:
                for k in (res.canonical_id, res.requested_id, res.doi, res.arxiv_id, res.openalex_id):
                    if k:
                        exclude_ids.append(str(k))

    queries = build_expansion_queries(seeds)
    if not queries:
        return CorpusExpansionResult(
            seed_paper_ids=clean_ids,
            warnings=["Could not build search queries from seed papers."],
        )

    # 2. Collect citations (OpenAlex + Semantic Scholar) — isolated per source
    citation_papers: List[SourcePaper] = []
    citation_keys: Set[str] = set()
    source_statuses: List[Dict[str, Any]] = []

    async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT) as client:
        oa_cit_ok = 0
        s2_cit_ok = 0
        for sp in seeds[:5]:
            try:
                oa_items = await _fetch_openalex_citations(sp, client, limit=15)
                citation_papers.extend(oa_items)
                oa_cit_ok += len(oa_items)
            except Exception as exc:
                logger.debug("[Expansion] OpenAlex citations failed for '%s': %s", sp.get("id"), exc)
            try:
                s2_items = await _fetch_s2_citations(sp, client, limit=15)
                citation_papers.extend(s2_items)
                s2_cit_ok += len(s2_items)
            except Exception as exc:
                logger.debug("[Expansion] S2 citations failed for '%s': %s", sp.get("id"), exc)

        source_statuses.append({"name": "openalex_citations", "status": "ok" if oa_cit_ok > 0 else "empty", "count": oa_cit_ok})
        source_statuses.append({"name": "semantic_scholar_citations", "status": "ok" if s2_cit_ok > 0 else "empty", "count": s2_cit_ok})

    for cp in citation_papers:
        k = normalize_doi(cp.doi) or normalize_arxiv_id(cp.arxiv_id) or normalize_title(cp.title)
        if k:
            citation_keys.add(k)

    # 3. Related-work search (full range + recent_months window)
    main_res, recent_res = await asyncio.gather(
        search_prior_art(
            queries,
            source_names=sources,
            limit_per_source=10,
            exclude_ids=exclude_ids,
        ),
        search_prior_art(
            queries[:2],
            source_names=sources,
            limit_per_source=10,
            recent_months=recent_months,
            exclude_ids=exclude_ids,
        ),
    )

    for st in main_res.statuses:
        source_statuses.append({"name": st.name, "status": st.status, "count": st.count})

    merged = merge_papers(citation_papers + main_res.results + recent_res.results, exclude_ids=exclude_ids)
    ranked = _rank_and_filter_candidates(
        merged,
        seeds,
        citation_keys=citation_keys,
        max_candidates=max_candidates,
        recent_months=recent_months,
    )

    # 4. OA full-text extraction (bounded) + Part A excerpts
    oa_budget = max(0, int(max_full_text)) if fetch_full_text else 0
    oa_semaphore = asyncio.Semaphore(3)

    async def _build_item(p: SourcePaper, rel: float, rec: bool, why: str, try_ft: bool) -> ExpandedPaper:
        ev_level = "abstract" if p.abstract else "title_only"
        ex: List[Dict[str, Any]] = []
        if try_ft and (p.pdf_url or p.arxiv_id):
            async with oa_semaphore:
                ev_level, ex = await _extract_oa_full_text_excerpts(p)
        return ExpandedPaper(
            title=p.title,
            year=p.year,
            published_date=p.published_date,
            authors=list(p.authors or [])[:5],
            venue=p.venue,
            doi=p.doi,
            arxiv_id=p.arxiv_id,
            openalex_id=p.openalex_id,
            url=p.url,
            pdf_url=p.pdf_url,
            citation_count=p.citation_count,
            source=p.source,
            sources=list(p.sources or [p.source]),
            why_picked=why,
            evidence_level=ev_level,
            abstract=p.abstract,
            excerpts=ex,
            relevance_score=rel,
            recent=rec,
        )

    ft_used = 0
    tasks = []
    for p, rel, rec, why in ranked:
        do_ft = False
        if oa_budget > 0 and (p.pdf_url or p.arxiv_id):
            do_ft = True
            oa_budget -= 1
            ft_used += 1
        tasks.append(_build_item(p, rel, rec, why, do_ft))

    expanded_papers = await asyncio.gather(*tasks) if tasks else []

    # 5. Field coverage diagnostics
    warnings: List[str] = []
    ok_search = [st for st in main_res.statuses if st.status == "ok" and st.count > 0]
    failed_search = [st.name for st in main_res.statuses if st.status not in ("ok", "disabled")]
    if failed_search:
        warnings.append(f"Some sources failed or rate-limited: {', '.join(failed_search)}.")
    if len(ok_search) < 2:
        warnings.append("Field coverage is thin: fewer than 2 search sources returned results.")
    if len(expanded_papers) < 10:
        warnings.append(f"Low expansion yield ({len(expanded_papers)} papers); current sources may cover this field poorly.")
    arxiv_st = next((st for st in main_res.statuses if st.name == "arxiv"), None)
    if arxiv_st and arxiv_st.status == "ok" and arxiv_st.count == 0:
        warnings.append("arXiv returned 0 results (expected for non-CS/biomedical/social-science topics).")

    full_text_cnt = sum(1 for ep in expanded_papers if ep.evidence_level == "full_text")
    result = CorpusExpansionResult(
        seed_paper_ids=clean_ids,
        queries=queries,
        papers=list(expanded_papers),
        sources_status=source_statuses,
        warnings=warnings,
        cached=False,
        total_candidates_seen=len(merged),
        full_text_count=full_text_cnt,
    )
    await eff_cache.set(cache_key, result.model_dump())
    return result
