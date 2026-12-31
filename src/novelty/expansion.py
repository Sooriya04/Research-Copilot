"""
src/novelty/expansion.py
File use: Deterministic, domain-agnostic corpus expansion for Novelty generation (no LLM calls).
- Collects candidates from citations of selected papers (OpenAlex + Semantic Scholar)
  and related-work search across src/novelty/sources (including Europe PMC / PubMed).
- Selects sources dynamically by what returns results on the initial probe (no hardcoded topic keywords).
- Excludes seed papers by DOI, arXiv ID, OpenAlex ID, and normalized title; rejects future-dated papers.
- Drops title-only papers, requires >=1 multi-word seed keyphrase match, and scores relevance against seed
  title+abstract (using Ollama embeddings if available, else lexical overlap), returning kept + rejected papers.
- Tries Europe PMC full-text XML for PMC papers and all OA PDF locations (arXiv, PMC, OpenAlex locations,
  Semantic Scholar, AccessResolver), logging HTTP status + URL type for every failed download.
- Caches results in `novelty_corpus_expansion_cache`, separate from `library_papers`.
"""

import asyncio
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
import math
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple
from urllib.parse import urlparse
import xml.etree.ElementTree as ET

import aiosqlite
import httpx
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.config import settings
from src.core.database import get_sqlite_db_path
from src.core.logger import logger
from src.engines.access_resolver import AccessResolver
from src.ingest.pdf_source import verify_pdf_matches_paper
from src.ingest.safe_fetch import IngestError, safe_fetch_pdf
from src.novelty.expansion_llm import (
    LLMFilterCache,
    TypedRecord,
    extract_typed_records,
    filter_candidates_with_llm,
)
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
from src.rag.embeddings import EmbeddingUnavailable, get_embedding_provider

DEFAULT_MAX_EXPANDED = 50
DEFAULT_RECENT_MONTHS = 18
DEFAULT_MAX_FULL_TEXT = 50
DEFAULT_MIN_LEXICAL_RELEVANCE = 0.12
DEFAULT_MIN_EMBED_RELEVANCE = 0.35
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
_PMC_ID_RE = re.compile(r"(PMC\d+)", re.IGNORECASE)
_HTTP_STATUS_RE = re.compile(r"HTTP\s+(\d{3})", re.IGNORECASE)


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
    why_picked: str
    evidence_level: str = "abstract"
    full_text_fetched: bool = False
    excerpts_found: int = 0
    full_text_status: str = "no_oa_link"
    full_text_detail: Optional[str] = None
    full_text_attempts: List[Dict[str, str]] = Field(default_factory=list)
    abstract: Optional[str] = None
    excerpts: List[Dict[str, Any]] = Field(default_factory=list)
    relevance_score: float = 0.0
    relevance_label: str = "unverified"  # "core" | "adjacent" | "unverified"
    relevance_reason: str = ""
    matched_keyphrases: List[str] = Field(default_factory=list)
    recent: bool = False
    date_unknown: bool = False
    typed_records: List[TypedRecord] = Field(default_factory=list)


class RejectedPaper(BaseModel):
    title: str
    year: Optional[int] = None
    source: str
    why_picked: str
    relevance_score: float = 0.0
    reject_reason: str
    reject_detail: Optional[str] = None
    citation_count: Optional[int] = None
    url: Optional[str] = None


class CorpusExpansionResult(BaseModel):
    seed_paper_ids: List[str]
    queries: List[str] = Field(default_factory=list)
    seed_keyphrases: List[str] = Field(default_factory=list)
    active_sources: List[str] = Field(default_factory=list)
    relevance_method: str = "lexical"
    ollama_note: Optional[str] = None
    papers: List[ExpandedPaper] = Field(default_factory=list)
    rejected_papers: List[RejectedPaper] = Field(default_factory=list)
    label_counts: Dict[str, int] = Field(default_factory=dict)
    typed_records_by_type: Dict[str, int] = Field(default_factory=dict)
    typed_records_dropped_quote_check: int = 0
    sources_status: List[Dict[str, Any]] = Field(default_factory=list)
    warnings: List[str] = Field(default_factory=list)
    cached: bool = False
    total_candidates_seen: int = 0
    full_text_fetched_count: int = 0
    excerpts_found_papers_count: int = 0


def _content_tokens(text: Optional[str]) -> List[str]:
    if not text:
        return []
    return [
        tok.lower()
        for tok in _TOKEN_RE.findall(text)
        if tok.lower() not in _STOPWORDS and not tok.isdigit()
    ]


def _norm_phrase_text(text: Optional[str]) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def extract_seed_keyphrases(seed_papers: Sequence[Dict[str, Any]], *, max_phrases: int = 60) -> List[str]:
    """Extract multi-word domain-agnostic keyphrases (2-3 word content n-grams) from seed title+abstract."""
    phrase_counts: Counter[str] = Counter()
    for sp in seed_papers:
        for weight, field_txt in ((3, sp.get("title") or ""), (1, sp.get("abstract") or "")):
            norm = _norm_phrase_text(field_txt)
            words = [w for w in norm.split() if len(w) >= 2]
            for n in (2, 3):
                for i in range(len(words) - n + 1):
                    gram = words[i : i + n]
                    # Skip n-grams starting or ending with stopwords, or containing all stopwords
                    if gram[0] in _STOPWORDS or gram[-1] in _STOPWORDS:
                        continue
                    if sum(1 for w in gram if w not in _STOPWORDS and not w.isdigit()) < 2:
                        continue
                    phrase_counts[" ".join(gram)] += weight

    return [ph for ph, _cnt in phrase_counts.most_common(max_phrases)]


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
        best_oa = item.get("best_oa_location") if isinstance(item.get("best_oa_location"), dict) else {}
        oa_info = item.get("open_access") if isinstance(item.get("open_access"), dict) else {}
        oa_urls: List[str] = []
        for loc in [best_oa, prim] + [
            l for l in (item.get("locations") or []) if isinstance(l, dict) and (l.get("is_oa") or l.get("pdf_url"))
        ]:
            for k in ("pdf_url", "landing_page_url"):
                u = (loc.get(k) or "").strip()
                if u.lower().startswith(("http://", "https://")) and (k == "pdf_url" or ".pdf" in u.lower()):
                    if u not in oa_urls:
                        oa_urls.append(u)
        if oa_info.get("oa_url") and str(oa_info["oa_url"]).lower().startswith(("http://", "https://")):
            if oa_info["oa_url"] not in oa_urls:
                oa_urls.append(oa_info["oa_url"])
        arxiv_id = normalize_arxiv_id(ids.get("arxiv") or prim.get("landing_page_url"))
        if arxiv_id:
            arx_pdf = f"https://arxiv.org/pdf/{arxiv_id}.pdf"
            if arx_pdf not in oa_urls:
                oa_urls.append(arx_pdf)
        pdf_url = best_oa.get("pdf_url") or prim.get("pdf_url") or oa_info.get("oa_url") or (oa_urls[0] if oa_urls else None)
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
                oa_urls=oa_urls,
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
        oa_urls = [pdf_url] if pdf_url else []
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
                oa_urls=oa_urls,
                citation_count=item.get("citationCount") if isinstance(item.get("citationCount"), int) else None,
                kind="paper",
                query="citation",
                rank=rank,
                sources=["semantic_scholar"],
                abstract_is_snippet=False,
            )
        )
    return out


def _cosine_sim(a: Sequence[float], b: Sequence[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return max(0.0, min(1.0, dot / (na * nb)))


async def _compute_embedding_scores(
    seed_papers: Sequence[Dict[str, Any]],
    candidates: Sequence[SourcePaper],
) -> Tuple[Optional[Dict[int, float]], str, Optional[str]]:
    """Try Ollama embeddings to score candidate relevance; returns (scores_by_idx, method, note)."""
    if not candidates:
        return None, "lexical", None
    try:
        provider = get_embedding_provider()
        seed_texts = [
            f"{sp.get('title') or ''}. {sp.get('abstract') or ''}".strip()
            for sp in seed_papers
            if (sp.get("title") or sp.get("abstract"))
        ]
        if not seed_texts:
            return None, "lexical", "No seed text for embeddings"
        cand_texts = [f"{c.title}. {c.abstract or ''}".strip() for c in candidates]
        all_vecs = await provider.embed_batch(seed_texts + cand_texts)
        seed_vecs = all_vecs[: len(seed_texts)]
        cand_vecs = all_vecs[len(seed_texts) :]
        dim = len(seed_vecs[0])
        centroid = [sum(v[i] for v in seed_vecs) / len(seed_vecs) for i in range(dim)]
        scores = {idx: round(_cosine_sim(centroid, cv), 4) for idx, cv in enumerate(cand_vecs)}
        return scores, "ollama_embedding", None
    except EmbeddingUnavailable as exc:
        note = f"Ollama unavailable ({exc.reason}) — using lexical + multi-word keyphrase relevance scoring"
        logger.info("[Expansion] %s", note)
        return None, "lexical", note
    except Exception as exc:
        note = f"Embedding scoring failed ({type(exc).__name__}) — using lexical + multi-word keyphrase relevance scoring"
        logger.info("[Expansion] %s", note)
        return None, "lexical", note


def _is_seed_match(p: SourcePaper, seed_papers: Sequence[Dict[str, Any]]) -> bool:
    p_doi = normalize_doi(p.doi)
    p_arx = normalize_arxiv_id(p.arxiv_id)
    p_oa = normalize_openalex_id(p.openalex_id)
    p_title = normalize_title(p.title)
    for sp in seed_papers:
        if p_doi and p_doi == normalize_doi(sp.get("doi")):
            return True
        if p_arx and p_arx == normalize_arxiv_id(sp.get("arxiv_id")):
            return True
        if p_oa and p_oa == normalize_openalex_id(sp.get("openalex_id") or sp.get("id")):
            return True
        if p_title and p_title == normalize_title(sp.get("title")):
            return True
    return False


def _is_future_dated(p: SourcePaper, *, today: Optional[date] = None) -> bool:
    ref = today or date.today()
    if p.year is not None and int(p.year) > ref.year:
        return True
    if p.published_date and len(p.published_date) >= 10:
        if p.published_date[:10] > ref.isoformat():
            return True
    return False


def _rank_and_filter_candidates(
    candidates: List[SourcePaper],
    seed_papers: Sequence[Dict[str, Any]],
    *,
    citation_keys: Set[str],
    seed_keyphrases: Optional[List[str]] = None,
    max_candidates: int = DEFAULT_MAX_EXPANDED,
    recent_months: int = DEFAULT_RECENT_MONTHS,
    min_relevance: Optional[float] = None,
    embedding_scores: Optional[Dict[int, float]] = None,
    today: Optional[date] = None,
) -> Tuple[List[Tuple[SourcePaper, float, bool, str, List[str]]], List[RejectedPaper]]:
    """
    Exclude seeds (DOI/arXiv/OA/title), reject future-dated papers, drop title_only papers,
    require >=1 multi-word seed keyphrase match, score relevance, and rank.
    """
    seed_text = " ".join(
        f"{sp.get('title') or ''} {sp.get('abstract') or ''}"
        for sp in seed_papers
    )
    seed_tokens = set(_content_tokens(seed_text))
    if not seed_tokens:
        return [], []

    eff_keyphrases = seed_keyphrases if seed_keyphrases is not None else extract_seed_keyphrases(seed_papers)
    eff_threshold = (
        min_relevance
        if min_relevance is not None
        else (DEFAULT_MIN_EMBED_RELEVANCE if embedding_scores is not None else DEFAULT_MIN_LEXICAL_RELEVANCE)
    )

    accepted: List[Tuple[float, float, SourcePaper, bool, str, List[str]]] = []
    rejected: List[RejectedPaper] = []

    for idx, p in enumerate(candidates):
        if _is_seed_match(p, seed_papers):
            continue

        key = normalize_doi(p.doi) or normalize_arxiv_id(p.arxiv_id) or normalize_title(p.title)
        is_cit = key in citation_keys or p.query == "citation"
        is_rel = p.query != "citation"
        why = "citation+related_search" if (is_cit and is_rel) else ("citation" if is_cit else "related_search")

        if _is_future_dated(p, today=today):
            rejected.append(RejectedPaper(
                title=p.title,
                year=p.year,
                source=p.source,
                why_picked=why,
                relevance_score=0.0,
                reject_reason="future_publication_date",
                citation_count=p.citation_count,
                url=p.url,
            ))
            continue

        abs_clean = (p.abstract or "").strip()
        if not abs_clean:
            rejected.append(RejectedPaper(
                title=p.title,
                year=p.year,
                source=p.source,
                why_picked=why,
                relevance_score=0.0,
                reject_reason="no_abstract",
                citation_count=p.citation_count,
                url=p.url,
            ))
            continue

        p_tokens = set(_content_tokens(f"{p.title} {abs_clean}"))
        inter = len(seed_tokens & p_tokens)
        cov = inter / max(1, min(len(seed_tokens), 25))
        jacc = inter / max(1, len(seed_tokens | p_tokens))
        lex_rel = min(1.0, round(0.6 * cov + 0.4 * jacc, 4))

        if embedding_scores is not None and idx in embedding_scores:
            rel = round(0.7 * embedding_scores[idx] + 0.3 * lex_rel, 4)
        else:
            rel = lex_rel

        norm_cand = f" {_norm_phrase_text(f'{p.title} {abs_clean}')} "
        matched_kps = [kp for kp in eff_keyphrases if f" {kp} " in norm_cand][:5]

        if eff_keyphrases and not matched_kps:
            rejected.append(RejectedPaper(
                title=p.title,
                year=p.year,
                source=p.source,
                why_picked=why,
                relevance_score=rel,
                reject_reason="no_keyphrase_match",
                citation_count=p.citation_count,
                url=p.url,
            ))
            continue

        if rel < eff_threshold:
            rejected.append(RejectedPaper(
                title=p.title,
                year=p.year,
                source=p.source,
                why_picked=why,
                relevance_score=rel,
                reject_reason="below_relevance_threshold",
                citation_count=p.citation_count,
                url=p.url,
            ))
            continue

        date_unknown = (p.year is None and not (p.published_date or "").strip())
        rec = False if date_unknown else is_paper_recent(p, recent_months=recent_months, today=today)
        rec_bonus = 1.0 if rec else 0.0
        cites = max(0, int(p.citation_count or 0))
        cite_score = min(1.0, math.log1p(cites) / math.log1p(1000)) if cites > 0 else 0.0

        combined = round(0.65 * rel + 0.20 * rec_bonus + 0.15 * cite_score, 4)
        accepted.append((rel, combined, p, rec, why, matched_kps))

    accepted.sort(key=lambda item: (-item[0], -item[1], -(item[2].citation_count or 0)))

    kept: List[Tuple[SourcePaper, float, bool, str, List[str]]] = []
    for i, (rel, _comb, p, rec, why, kps) in enumerate(accepted):
        if i < max_candidates:
            kept.append((p, rel, rec, why, kps))
        else:
            rejected.append(RejectedPaper(
                title=p.title,
                year=p.year,
                source=p.source,
                why_picked=why,
                relevance_score=rel,
                reject_reason="over_cap",
                citation_count=p.citation_count,
                url=p.url,
            ))

    rejected.sort(key=lambda r: (-r.relevance_score, -(r.citation_count or 0)))
    return kept, rejected


def _classify_url_type(url: str) -> str:
    low = (url or "").lower()
    host = urlparse(low).netloc
    if "arxiv.org" in host:
        return "arxiv_pdf"
    if "europepmc.org" in host and "fulltextxml" in low:
        return "europepmc_xml"
    if "europepmc.org" in host:
        return "europepmc_pdf"
    if "ncbi.nlm.nih.gov/pmc" in low or "pmc.ncbi.nlm.nih.gov" in host:
        return "pmc_pdf"
    if "semanticscholar.org" in host:
        return "semanticscholar_oa"
    if "zenodo.org" in host or "biorxiv.org" in host or "medrxiv.org" in host or "ssrn.com" in host:
        return "preprint_repo_pdf"
    return "publisher_oa_pdf"


def _extract_http_status(exc: Exception) -> str:
    msg = str(exc)
    m = _HTTP_STATUS_RE.search(msg)
    if m:
        return m.group(1)
    if isinstance(exc, IngestError):
        return exc.code
    return type(exc).__name__


def _extract_pmcids(paper: SourcePaper) -> List[str]:
    out: List[str] = []
    for raw in [paper.source_id, paper.url, paper.pdf_url] + list(paper.oa_urls or []):
        if not raw:
            continue
        for m in _PMC_ID_RE.finditer(str(raw)):
            val = m.group(1).upper()
            if val not in out:
                out.append(val)
    return out


async def _fetch_europepmc_xml_chunks(pmcid: str, paper_id: str) -> Tuple[List[ChunkRow], Optional[str]]:
    """Fetch Europe PMC fullTextXML for a PMCID and parse sections/paragraphs into ChunkRows."""
    url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML"
    try:
        async with httpx.AsyncClient(timeout=15.0, headers={"User-Agent": "ResearchCopilot/2.0"}) as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                return [], f"HTTP {resp.status_code}"
            xml_text = resp.text or ""
            if "<article" not in xml_text and "<body" not in xml_text:
                return [], "no_xml_body"
            root = ET.fromstring(xml_text)
            chunks: List[ChunkRow] = []
            idx = 0
            for sec in root.findall(".//body//sec"):
                title_el = sec.find("title")
                sec_title = " ".join("".join(title_el.itertext()).split()) if title_el is not None else ""
                paras = [
                    " ".join("".join(p.itertext()).split())
                    for p in sec.findall("p")
                ]
                body = "\n".join(p for p in paras if p)
                if body.strip():
                    chunks.append(ChunkRow(
                        paper_id=paper_id,
                        page_number=idx + 1,
                        chunk_index=idx,
                        section=sec_title,
                        content=body,
                    ))
                    idx += 1
            return (chunks, None) if chunks else ([], "empty_xml_sections")
    except Exception as exc:
        return [], type(exc).__name__


def _collect_oa_pdf_urls(paper: SourcePaper) -> List[str]:
    """Collect known open-access PDF URLs from paper metadata (arXiv, OpenAlex locations, PMC, S2)."""
    urls: List[str] = []
    seen: Set[str] = set()

    def _add(u: Optional[str]) -> None:
        s = (u or "").strip()
        if s and s.lower().startswith(("http://", "https://")) and s not in seen:
            seen.add(s)
            urls.append(s)

    if paper.arxiv_id:
        _add(f"https://arxiv.org/pdf/{paper.arxiv_id}.pdf")
    for u in list(paper.oa_urls or []):
        _add(u)
    _add(paper.pdf_url)
    for pmcid in _extract_pmcids(paper):
        _add(f"https://europepmc.org/backend/ptpmcrender.fcgi?accid={pmcid}&blobtype=pdf")
        _add(f"https://www.ncbi.nlm.nih.gov/pmc/articles/{pmcid}/pdf/")
    return urls


async def _extract_oa_full_text_excerpts(
    paper: SourcePaper,
    *,
    resolver: Optional[AccessResolver] = None,
) -> Tuple[bool, str, Optional[str], List[Dict[str, Any]], List[Dict[str, str]]]:
    """
    Try Europe PMC XML (for PMCIDs) + all OA PDF locations (arXiv, OpenAlex locations, PMC, S2, AccessResolver).
    Logs HTTP status and URL type for every failed attempt.
    """
    attempts: List[Dict[str, str]] = []
    canon_id = paper.doi or paper.arxiv_id or paper.source_id

    # 1. Try Europe PMC full-text XML first for PMC papers (reliable, keyless, no Cloudflare PDF block)
    for pmcid in _extract_pmcids(paper):
        chunks, err_note = await _fetch_europepmc_xml_chunks(pmcid, canon_id)
        if chunks:
            excerpts = extract_excerpts_from_chunks(chunks)
            detail = None if excerpts else "Full-text XML parsed, no matching Limitations/Future Work/Conclusion heading"
            return True, "fetched", detail, excerpts, attempts
        attempts.append({
            "url_type": "europepmc_xml",
            "status": err_note or "empty",
            "url": f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML",
        })

    # 2. Collect OA PDF URLs + supplement via AccessResolver if DOI/OpenAlex available
    urls = _collect_oa_pdf_urls(paper)
    identifier = paper.doi or paper.openalex_id or paper.arxiv_id
    if identifier and resolver is not None and len(urls) < 2:
        try:
            acc = await asyncio.wait_for(resolver.resolve_identifier(identifier), timeout=8.0)
            for cand in getattr(acc, "access_candidates", None) or []:
                cu = getattr(cand, "url", None) or ""
                if cu.lower().startswith(("http://", "https://")) and getattr(cand, "format", "pdf") == "pdf":
                    if cu not in urls:
                        urls.append(cu)
            if acc.paper and acc.paper.pdf_url and str(acc.paper.pdf_url).lower().startswith(("http://", "https://")):
                if acc.paper.pdf_url not in urls:
                    urls.append(acc.paper.pdf_url)
        except Exception as exc:
            logger.debug("[Expansion] AccessResolver skipped for '%s': %s", identifier, exc)

    if not urls:
        return False, "no_oa_link", "No open-access PDF or XML link found", [], attempts

    resolved_stub = ResolvedPaper(
        requested_id=paper.source_id,
        canonical_id=canon_id,
        title=paper.title,
        authors=list(paper.authors or []),
        doi=paper.doi,
        arxiv_id=paper.arxiv_id,
        pdf_url=urls[0],
    )

    last_status = "download_failed"
    last_detail: Optional[str] = None

    for url in urls:
        u_type = _classify_url_type(url)
        try:
            data, _ = await safe_fetch_pdf(url)
            verify_pdf_matches_paper(data, resolved_stub)
        except IngestError as exc:
            http_st = _extract_http_status(exc)
            last_status = "pdf_mismatch" if exc.code == "pdf_title_mismatch" else "download_failed"
            last_detail = f"{u_type} HTTP/code={http_st}: {exc.message[:100]}"
            attempts.append({"url_type": u_type, "status": http_st, "url": url[:160]})
            continue
        except Exception as exc:
            http_st = _extract_http_status(exc)
            last_status = "download_failed"
            last_detail = f"{u_type} {http_st}"
            attempts.append({"url_type": u_type, "status": http_st, "url": url[:160]})
            continue

        try:
            import pymupdf
            pymupdf.TOOLS.mupdf_display_errors(False)
            doc = pymupdf.open(stream=data, filetype="pdf")
            try:
                chunks = []
                for p_idx in range(len(doc)):
                    txt = doc[p_idx].get_text("text") or ""
                    if txt.strip():
                        chunks.append(ChunkRow(
                            paper_id=canon_id,
                            page_number=p_idx + 1,
                            chunk_index=p_idx,
                            section="",
                            content=txt,
                        ))
            finally:
                doc.close()
        except Exception as exc:
            last_status = "no_text_extracted"
            last_detail = f"{u_type} parse failed ({type(exc).__name__})"
            attempts.append({"url_type": u_type, "status": "parse_error", "url": url[:160]})
            continue

        if not chunks:
            last_status = "no_text_extracted"
            last_detail = f"{u_type} had no extractable text"
            attempts.append({"url_type": u_type, "status": "empty_text", "url": url[:160]})
            continue

        excerpts = extract_excerpts_from_chunks(chunks)
        detail = None if excerpts else "Full text parsed, no matching Limitations/Future Work/Conclusion heading"
        return True, "fetched", detail, excerpts, attempts

    return False, last_status, last_detail, [], attempts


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
            if not row or row[1] < cutoff:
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
    focus: Optional[str] = None,
    max_candidates: int = DEFAULT_MAX_EXPANDED,
    recent_months: int = DEFAULT_RECENT_MONTHS,
    fetch_full_text: bool = True,
    max_full_text: int = DEFAULT_MAX_FULL_TEXT,
    sources: Optional[Iterable[str]] = None,
    use_llm_filter: bool = True,
    extract_records: bool = True,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    provider_instance: Optional[Any] = None,
    force: bool = False,
    cache: Optional[ExpansionCache] = None,
    llm_cache: Optional[LLMFilterCache] = None,
) -> CorpusExpansionResult:
    """
    Expand a corpus from `paper_ids` (or explicit `seed_metadata`) using citations + related-work search.
    Never modifies `library_papers` or `workspace_papers`.
    """
    clean_ids = [str(p).strip() for p in paper_ids if str(p).strip()]
    key_raw = json.dumps({
        "ids": sorted(clean_ids),
        "focus": (focus or "").strip(),
        "max": max_candidates,
        "recent": recent_months,
        "ft": fetch_full_text,
        "llm_filter": use_llm_filter,
        "extract_records": extract_records,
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
    seed_keyphrases = extract_seed_keyphrases(seeds)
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

    # 3. Data-driven source selection: probe all sources on queries[:2], keep those returning >0 results
    probe_res = await search_prior_art(
        queries[:2],
        source_names=sources,
        limit_per_source=10,
        exclude_ids=exclude_ids,
    )
    active_sources = [st.name for st in probe_res.statuses if st.status == "ok" and st.count > 0]
    for st in probe_res.statuses:
        source_statuses.append({"name": st.name, "status": st.status, "count": st.count})

    extra_results: List[SourcePaper] = []
    if active_sources:
        rem_queries = queries[2:]
        tasks_search = [
            search_prior_art(
                queries[:2],
                source_names=active_sources,
                limit_per_source=10,
                recent_months=recent_months,
                exclude_ids=exclude_ids,
            )
        ]
        if rem_queries:
            tasks_search.append(
                search_prior_art(
                    rem_queries,
                    source_names=active_sources,
                    limit_per_source=10,
                    exclude_ids=exclude_ids,
                )
            )
        follow_res = await asyncio.gather(*tasks_search)
        for fr in follow_res:
            extra_results.extend(fr.results)

    merged = merge_papers(citation_papers + probe_res.results + extra_results, exclude_ids=exclude_ids)

    # 4. Score relevance (Ollama embeddings if up, else lexical), require keyphrase, drop future/title_only
    emb_scores, rel_method, ollama_note = await _compute_embedding_scores(seeds, merged)
    # Keep full pool (all passing candidates) so LLM filter can refill from over_cap if off_topic dropped
    all_passing, pre_rejected = _rank_and_filter_candidates(
        merged,
        seeds,
        citation_keys=citation_keys,
        seed_keyphrases=seed_keyphrases,
        max_candidates=max(max_candidates * 2, 100),
        recent_months=recent_months,
        embedding_scores=emb_scores,
    )

    warnings: List[str] = []
    if ollama_note:
        warnings.append(ollama_note)

    label_counts: Dict[str, int] = {"core": 0, "adjacent": 0, "off_topic": 0, "unverified": 0}
    final_ranked: List[Tuple[SourcePaper, float, bool, str, List[str], str, str]] = []
    rejected = list(pre_rejected)

    if use_llm_filter and all_passing:
        pool_for_llm = [
            {
                "key": f"cand_{i}",
                "title": p.title,
                "abstract": p.abstract or "",
            }
            for i, (p, _rel, _rec, _why, _kps) in enumerate(all_passing)
        ]
        llm_labels, llm_err = await filter_candidates_with_llm(
            seeds,
            pool_for_llm,
            focus=focus,
            provider=provider,
            model=model,
            provider_instance=provider_instance,
            cache=llm_cache,
        )
        if llm_err:
            warnings.append(f"WARNING: LLM relevance filter failed ({llm_err}); keeping lexical results.")
            for p, rel, rec, why, kps in all_passing[:max_candidates]:
                final_ranked.append((p, rel, rec, why, kps, "unverified", ""))
                label_counts["unverified"] += 1
            for p, rel, rec, why, kps in all_passing[max_candidates:]:
                rejected.append(RejectedPaper(
                    title=p.title, year=p.year, source=p.source, why_picked=why,
                    relevance_score=rel, reject_reason="over_cap",
                    citation_count=p.citation_count, url=p.url,
                ))
        else:
            surviving: List[Tuple[SourcePaper, float, bool, str, List[str], str, str]] = []
            for i, (p, rel, rec, why, kps) in enumerate(all_passing):
                lbl, rsn = llm_labels.get(f"cand_{i}", ("adjacent", ""))
                label_counts[lbl] = label_counts.get(lbl, 0) + 1
                if lbl == "off_topic":
                    rejected.append(RejectedPaper(
                        title=p.title, year=p.year, source=p.source, why_picked=why,
                        relevance_score=rel, reject_reason="off_topic", reject_detail=rsn,
                        citation_count=p.citation_count, url=p.url,
                    ))
                else:
                    surviving.append((p, rel, rec, why, kps, lbl, rsn))
            surviving.sort(key=lambda item: (0 if item[5] == "core" else 1, -item[1]))
            final_ranked = surviving[:max_candidates]
            for p, rel, rec, why, kps, _lbl, _rsn in surviving[max_candidates:]:
                rejected.append(RejectedPaper(
                    title=p.title, year=p.year, source=p.source, why_picked=why,
                    relevance_score=rel, reject_reason="over_cap",
                    citation_count=p.citation_count, url=p.url,
                ))
    else:
        for p, rel, rec, why, kps in all_passing[:max_candidates]:
            final_ranked.append((p, rel, rec, why, kps, "unverified", ""))
            label_counts["unverified"] += 1

    rejected.sort(key=lambda r: (-r.relevance_score, -(r.citation_count or 0)))

    # 5. Try Europe PMC XML + all OA PDF locations + run Part A extractor
    oa_budget = max(0, int(max_full_text)) if fetch_full_text else 0
    oa_semaphore = asyncio.Semaphore(4)
    resolver = AccessResolver(timeout=8.0) if fetch_full_text else None

    async def _build_item(
        p: SourcePaper, rel: float, rec: bool, why: str, kps: List[str],
        rel_lbl: str, rel_rsn: str, try_ft: bool,
    ) -> ExpandedPaper:
        if try_ft:
            async with oa_semaphore:
                fetched, ft_status, ft_detail, ex, attempts = await _extract_oa_full_text_excerpts(p, resolver=resolver)
        else:
            fetched, ft_status, ft_detail, ex, attempts = False, "not_attempted", "Skipped (full_text cap or disabled)", [], []
        date_unk = (p.year is None and not (p.published_date or "").strip())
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
            evidence_level="full_text" if fetched else "abstract",
            full_text_fetched=fetched,
            excerpts_found=len(ex),
            full_text_status=ft_status,
            full_text_detail=ft_detail,
            full_text_attempts=attempts,
            abstract=p.abstract,
            excerpts=ex,
            relevance_score=rel,
            relevance_label=rel_lbl,
            relevance_reason=rel_rsn,
            matched_keyphrases=kps,
            recent=False if date_unk else rec,
            date_unknown=date_unk,
        )

    try:
        tasks = []
        for p, rel, rec, why, kps, rel_lbl, rel_rsn in final_ranked:
            do_ft = oa_budget > 0
            if do_ft:
                oa_budget -= 1
            tasks.append(_build_item(p, rel, rec, why, kps, rel_lbl, rel_rsn, do_ft))
        expanded_papers = list(await asyncio.gather(*tasks)) if tasks else []
    finally:
        if resolver is not None:
            try:
                await resolver.aclose()
            except Exception:
                pass

    # 5b. Part B: Extract typed records for kept papers with strict verbatim quote check
    typed_by_type: Dict[str, int] = {}
    dropped_quote_check = 0
    if extract_records and expanded_papers:
        rec_inputs = [
            {
                "paper_id": ep.doi or ep.arxiv_id or ep.openalex_id or f"p_{i}",
                "title": ep.title,
                "abstract": ep.abstract,
                "excerpts": ep.excerpts,
            }
            for i, ep in enumerate(expanded_papers)
        ]
        rec_map, dropped_quote_check, rec_err = await extract_typed_records(
            rec_inputs,
            provider=provider,
            model=model,
            provider_instance=provider_instance,
        )
        if rec_err:
            warnings.append(rec_err)
        for i, ep in enumerate(expanded_papers):
            r_pid = ep.doi or ep.arxiv_id or ep.openalex_id or f"p_{i}"
            recs = rec_map.get(r_pid, [])
            ep.typed_records = recs
            for rc in recs:
                typed_by_type[rc.type] = typed_by_type.get(rc.type, 0) + 1

    # 6. Field coverage diagnostics
    failed_search = [st.name for st in probe_res.statuses if st.status not in ("ok", "disabled")]
    if failed_search:
        warnings.append(f"Some sources failed or rate-limited on probe: {', '.join(failed_search)}.")
    zero_sources = [st.name for st in probe_res.statuses if st.status == "ok" and st.count == 0]
    if zero_sources:
        warnings.append(f"Sources returning 0 results (dropped for follow-ups): {', '.join(zero_sources)}.")
    if len(active_sources) < 2:
        warnings.append("Field coverage is thin: fewer than 2 search sources returned results.")
    if len(expanded_papers) < 10:
        warnings.append(f"Low expansion yield ({len(expanded_papers)} papers); current sources may cover this field poorly.")

    ft_fetched_cnt = sum(1 for ep in expanded_papers if ep.full_text_fetched)
    excerpts_cnt = sum(1 for ep in expanded_papers if ep.excerpts_found > 0)

    result = CorpusExpansionResult(
        seed_paper_ids=clean_ids,
        queries=queries,
        seed_keyphrases=seed_keyphrases,
        active_sources=active_sources,
        relevance_method=rel_method,
        ollama_note=ollama_note,
        papers=expanded_papers,
        rejected_papers=rejected,
        label_counts=label_counts,
        typed_records_by_type=typed_by_type,
        typed_records_dropped_quote_check=dropped_quote_check,
        sources_status=source_statuses,
        warnings=warnings,
        cached=False,
        total_candidates_seen=len(merged),
        full_text_fetched_count=ft_fetched_cnt,
        excerpts_found_papers_count=excerpts_cnt,
    )
    await eff_cache.set(cache_key, result.model_dump())
    return result
