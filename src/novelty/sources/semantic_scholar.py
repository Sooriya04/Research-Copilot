"""
src/novelty/sources/semantic_scholar.py
File use: Semantic Scholar paper search adapter with API key header, strict rate limiting,
Retry-After backoff, and normalized SourcePaper mapping.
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
)

S2_SEARCH_URL = "https://api.semanticscholar.org/graph/v1/paper/search"
S2_FIELDS = "title,abstract,year,authors,externalIds,url,venue,citationCount,openAccessPdf,publicationDate"
MAX_AUTHORS = 10
UNAUTH_MIN_INTERVAL_S = 3.0
_SHARED_S2_LIMITERS: Dict[float, MinIntervalLimiter] = {}
_SHARED_S2_CLIENTS: Dict[int, httpx.AsyncClient] = {}


def _get_shared_s2_limiter(interval_s: float) -> MinIntervalLimiter:
    lim = _SHARED_S2_LIMITERS.get(interval_s)
    if lim is None:
        lim = MinIntervalLimiter(min_interval_s=interval_s, concurrency=1)
        _SHARED_S2_LIMITERS[interval_s] = lim
    return lim


class SemanticScholarSource(SearchSource):
    """SearchSource adapter for Semantic Scholar Graph API."""

    name = "semantic_scholar"

    def __init__(
        self,
        api_key: Optional[str] = None,
        min_interval_s: Optional[float] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        limiter: Optional[MinIntervalLimiter] = None,
        sleeper: Optional[Any] = None,
    ) -> None:
        raw_key = api_key if api_key is not None else getattr(settings, "semantic_scholar_api_key", None)
        self._api_key = (raw_key or "").strip() or None
        self.configured = self._api_key is not None
        self.enabled = True
        self.note = None if self.configured else "no API key"

        base_interval = (
            min_interval_s
            if min_interval_s is not None
            else float(getattr(settings, "s2_min_interval_s", 1.1))
        )
        eff_interval = base_interval if self.configured else max(base_interval, UNAUTH_MIN_INTERVAL_S)
        self.limiter = limiter or _get_shared_s2_limiter(eff_interval)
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
            "query": query,
            "limit": capped,
            "fields": S2_FIELDS,
        }
        eff_year = year_from
        if eff_year is None and from_date and len(from_date) >= 4:
            try:
                eff_year = int(from_date[:4])
            except ValueError:
                eff_year = None
        if eff_year is not None:
            params["year"] = f"{int(eff_year)}-"

        headers: Dict[str, str] = {"User-Agent": "ResearchCopilot/2.0"}
        redact: List[str] = []
        if self._api_key:
            headers["x-api-key"] = self._api_key
            redact.append(self._api_key)

        if self._transport is not None:
            async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, transport=self._transport) as client:
                data = await fetch_json_with_retries(
                    client,
                    S2_SEARCH_URL,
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
            client = _SHARED_S2_CLIENTS.get(loop_id)
            if client is None or client.is_closed:
                client = httpx.AsyncClient(timeout=DEFAULT_TIMEOUT)
                _SHARED_S2_CLIENTS[loop_id] = client
            data = await fetch_json_with_retries(
                client,
                S2_SEARCH_URL,
                params=params,
                headers=headers,
                limiter=self.limiter,
                sleeper=self._sleeper,
                redact_values=redact,
                source_label=self.name,
            )

        items = data.get("data") or []
        results: List[SourcePaper] = []
        for rank, item in enumerate(items, start=1):
            if not isinstance(item, dict):
                continue
            title = (item.get("title") or "").strip()
            if not title:
                continue
            ext = item.get("externalIds") if isinstance(item.get("externalIds"), dict) else {}
            doi = normalize_doi(ext.get("DOI"))
            arxiv_id = normalize_arxiv_id(ext.get("ArXiv"))
            oa_pdf = item.get("openAccessPdf") if isinstance(item.get("openAccessPdf"), dict) else {}
            pdf_url = oa_pdf.get("url") or None
            authors = [
                str(a.get("name")).strip()
                for a in (item.get("authors") or [])
                if isinstance(a, dict) and a.get("name")
            ][:MAX_AUTHORS]
            year_val = item.get("year")
            cite_val = item.get("citationCount")
            results.append(
                SourcePaper(
                    source=self.name,
                    source_id=str(item.get("paperId") or doi or arxiv_id or title[:64]),
                    title=title,
                    abstract=(item.get("abstract") or None),
                    year=int(year_val) if isinstance(year_val, int) else None,
                    published_date=(item.get("publicationDate") or None),
                    authors=authors,
                    venue=(item.get("venue") or None),
                    doi=doi,
                    arxiv_id=arxiv_id,
                    openalex_id=None,
                    url=(item.get("url") or None),
                    pdf_url=pdf_url,
                    citation_count=int(cite_val) if isinstance(cite_val, int) else None,
                    kind="paper",
                    query=query,
                    rank=rank,
                    sources=[self.name],
                    abstract_is_snippet=False,
                )
            )
        return results
