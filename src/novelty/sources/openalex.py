"""
src/novelty/sources/openalex.py
File use: OpenAlex works search adapter with abstract_inverted_index reconstruction,
ID extraction (openalex_id, doi, arxiv_id), and concurrency-2 rate limiting.
"""

from typing import Any, Dict, List, Optional

import httpx

from src.core.config import settings
from src.novelty.sources.base import (
    DEFAULT_TIMEOUT,
    MinIntervalLimiter,
    SearchSource,
    fetch_json_with_retries,
)
from src.novelty.sources.schemas import (
    SourcePaper,
    normalize_arxiv_id,
    normalize_doi,
    normalize_openalex_id,
)

OPENALEX_WORKS_URL = "https://api.openalex.org/works"
OPENALEX_SELECT = (
    "id,doi,title,display_name,publication_year,publication_date,"
    "authorships,primary_location,best_oa_location,locations,open_access,abstract_inverted_index,cited_by_count,ids"
)
MAX_AUTHORS = 10


def reconstruct_abstract(inverted_index: Optional[Dict[str, List[int]]]) -> Optional[str]:
    """Reconstruct plain-text abstract from OpenAlex abstract_inverted_index."""
    if not isinstance(inverted_index, dict) or not inverted_index:
        return None
    pos_map: Dict[int, str] = {}
    for word, positions in inverted_index.items():
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int) and pos >= 0:
                pos_map[pos] = str(word)
    if not pos_map:
        return None
    text = " ".join(pos_map[i] for i in sorted(pos_map.keys())).strip()
    return text or None


def _extract_arxiv_from_openalex(item: Dict[str, Any]) -> Optional[str]:
    ids = item.get("ids") if isinstance(item.get("ids"), dict) else {}
    for candidate in (ids.get("arxiv"), ids.get("arXiv")):
        aid = normalize_arxiv_id(candidate)
        if aid:
            return aid
    prim = item.get("primary_location") if isinstance(item.get("primary_location"), dict) else {}
    for key in ("landing_page_url", "pdf_url"):
        aid = normalize_arxiv_id(prim.get(key))
        if aid:
            return aid
    for loc in item.get("locations") or []:
        if not isinstance(loc, dict):
            continue
        for key in ("landing_page_url", "pdf_url"):
            aid = normalize_arxiv_id(loc.get(key))
            if aid:
                return aid
    return None


_SHARED_OA_LIMITERS: Dict[tuple[float, int], MinIntervalLimiter] = {}
_SHARED_OA_CLIENTS: Dict[int, httpx.AsyncClient] = {}


def _get_shared_oa_limiter(interval_s: float, concurrency: int) -> MinIntervalLimiter:
    key = (interval_s, concurrency)
    lim = _SHARED_OA_LIMITERS.get(key)
    if lim is None:
        lim = MinIntervalLimiter(min_interval_s=interval_s, concurrency=concurrency)
        _SHARED_OA_LIMITERS[key] = lim
    return lim


class OpenAlexSource(SearchSource):
    """SearchSource adapter for OpenAlex /works API."""

    name = "openalex"

    def __init__(
        self,
        mailto: Optional[str] = None,
        api_key: Optional[str] = None,
        min_interval_s: float = 0.2,
        concurrency: int = 2,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        limiter: Optional[MinIntervalLimiter] = None,
        sleeper: Optional[Any] = None,
    ) -> None:
        raw_mail = (
            mailto
            if mailto is not None
            else (getattr(settings, "openalex_mailto", None) or getattr(settings, "openalex_email", None))
        )
        raw_key = api_key if api_key is not None else getattr(settings, "openalex_api_key", None)
        self._mailto = (raw_mail or "").strip() or None
        self._api_key = (raw_key or "").strip() or None
        self.configured = True
        self.enabled = True
        self.note = None if (self._mailto or self._api_key) else "no mailto or API key configured"
        self.limiter = limiter or _get_shared_oa_limiter(min_interval_s, concurrency)
        self._transport = transport
        self._sleeper = sleeper

    async def search(
        self,
        query: str,
        *,
        limit: int = 10,
        year_from: Optional[int] = None,
        from_date: Optional[str] = None,
    ) -> List[SourcePaper]:
        capped = max(1, min(int(limit), 25))
        params: Dict[str, Any] = {
            "search": query,
            "per-page": capped,
            "select": OPENALEX_SELECT,
        }
        eff_date = from_date or (f"{int(year_from)}-01-01" if year_from is not None else None)
        if eff_date:
            params["filter"] = f"from_publication_date:{eff_date}"
        if self._mailto:
            params["mailto"] = self._mailto

        headers = {"User-Agent": "ResearchCopilot/2.0"}
        redact: List[str] = []
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
            redact.append(self._api_key)
        if self._transport is not None:
            async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, transport=self._transport) as client:
                data = await fetch_json_with_retries(
                    client,
                    OPENALEX_WORKS_URL,
                    params=params,
                    headers=headers,
                    limiter=self.limiter,
                    sleeper=self._sleeper,
                    redact_values=redact,
                    source_label=self.name,
                )
        else:
            import asyncio
            loop_id = id(asyncio.get_running_loop())
            client = _SHARED_OA_CLIENTS.get(loop_id)
            if client is None or client.is_closed:
                client = httpx.AsyncClient(timeout=DEFAULT_TIMEOUT)
                _SHARED_OA_CLIENTS[loop_id] = client
            data = await fetch_json_with_retries(
                client,
                OPENALEX_WORKS_URL,
                params=params,
                headers=headers,
                limiter=self.limiter,
                sleeper=self._sleeper,
                redact_values=redact,
                source_label=self.name,
            )

        items = data.get("results") or []
        results: List[SourcePaper] = []
        for rank, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                continue
            title = (item.get("title") or item.get("display_name") or "").strip()
            if not title:
                continue
            oa_id = normalize_openalex_id(item.get("id"))
            doi = normalize_doi(item.get("doi"))
            arxiv_id = _extract_arxiv_from_openalex(item)
            abstract = reconstruct_abstract(item.get("abstract_inverted_index"))
            authors: List[str] = []
            for a in item.get("authorships") or []:
                if not isinstance(a, dict):
                    continue
                author_obj = a.get("author") if isinstance(a.get("author"), dict) else {}
                aname = (author_obj.get("display_name") or "").strip()
                if aname:
                    authors.append(aname)
                if len(authors) >= MAX_AUTHORS:
                    break
            prim = item.get("primary_location") if isinstance(item.get("primary_location"), dict) else {}
            best_oa = item.get("best_oa_location") if isinstance(item.get("best_oa_location"), dict) else {}
            src_obj = prim.get("source") if isinstance(prim.get("source"), dict) else {}
            oa_info = item.get("open_access") if isinstance(item.get("open_access"), dict) else {}
            url = prim.get("landing_page_url") or item.get("id") or None
            oa_urls: List[str] = []
            for cand_loc in [best_oa, prim] + [
                loc for loc in (item.get("locations") or []) if isinstance(loc, dict) and (loc.get("is_oa") or loc.get("pdf_url"))
            ]:
                for k in ("pdf_url", "landing_page_url"):
                    u = (cand_loc.get(k) or "").strip()
                    if u and u.lower().startswith(("http://", "https://")) and (k == "pdf_url" or ".pdf" in u.lower() or "arxiv.org/pdf" in u.lower()):
                        if u not in oa_urls:
                            oa_urls.append(u)
            if oa_info.get("oa_url"):
                u = str(oa_info["oa_url"]).strip()
                if u.lower().startswith(("http://", "https://")) and u not in oa_urls:
                    oa_urls.append(u)
            pdf_url = best_oa.get("pdf_url") or prim.get("pdf_url") or oa_info.get("oa_url") or (oa_urls[0] if oa_urls else None)
            year_val = item.get("publication_year")
            cite_val = item.get("cited_by_count")
            results.append(
                SourcePaper(
                    source=self.name,
                    source_id=str(oa_id or doi or arxiv_id or title[:64]),
                    title=title,
                    abstract=abstract,
                    year=int(year_val) if isinstance(year_val, int) else None,
                    published_date=(item.get("publication_date") or None),
                    authors=authors,
                    venue=(src_obj.get("display_name") or None),
                    doi=doi,
                    arxiv_id=arxiv_id,
                    openalex_id=oa_id,
                    url=url,
                    pdf_url=pdf_url,
                    oa_urls=oa_urls,
                    citation_count=int(cite_val) if isinstance(cite_val, int) else None,
                    kind="paper",
                    query=query,
                    rank=rank,
                    sources=[self.name],
                    abstract_is_snippet=False,
                )
            )
        return results
