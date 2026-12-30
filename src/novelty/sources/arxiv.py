"""
src/novelty/sources/arxiv.py
File use: Keyless arXiv Atom API adapter serialized at ~1 request per 3s per arXiv guidelines.
"""

import asyncio
import re
from typing import Any, Dict, List, Optional
import xml.etree.ElementTree as ET

import httpx

from src.novelty.sources.base import (
    DEFAULT_TIMEOUT,
    MinIntervalLimiter,
    SearchSource,
    fetch_text_with_retries,
)
from src.novelty.sources.schemas import (
    SourceError,
    SourcePaper,
    normalize_arxiv_id,
    normalize_doi,
)

ARXIV_API_URL = "https://export.arxiv.org/api/query"
ARXIV_MIN_INTERVAL_S = 3.0
MAX_AUTHORS = 10
_ATOM_NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}

_SHARED_ARXIV_LIMITERS: Dict[float, MinIntervalLimiter] = {}
_SHARED_ARXIV_CLIENTS: Dict[int, httpx.AsyncClient] = {}


def _get_shared_arxiv_limiter(interval_s: float) -> MinIntervalLimiter:
    lim = _SHARED_ARXIV_LIMITERS.get(interval_s)
    if lim is None:
        lim = MinIntervalLimiter(min_interval_s=interval_s, concurrency=1)
        _SHARED_ARXIV_LIMITERS[interval_s] = lim
    return lim


def _build_arxiv_search_query(query: str) -> str:
    terms = [t for t in re.findall(r"[a-zA-Z0-9\-]+", query or "") if t]
    if not terms:
        return f"all:{query.strip()}"
    return " AND ".join(f"all:{t}" for t in terms[:8])


class ArxivSource(SearchSource):
    """Keyless SearchSource adapter for arXiv Atom API (serialized 1 req / 3s)."""

    name = "arxiv"

    def __init__(
        self,
        min_interval_s: float = ARXIV_MIN_INTERVAL_S,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        limiter: Optional[MinIntervalLimiter] = None,
        sleeper: Optional[Any] = None,
    ) -> None:
        self.configured = True
        self.enabled = True
        self.note = "keyless (1 req / 3s)"
        eff_interval = max(0.0, float(min_interval_s))
        self.limiter = limiter or _get_shared_arxiv_limiter(eff_interval)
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
            "search_query": _build_arxiv_search_query(query),
            "start": 0,
            "max_results": capped,
            "sortBy": "relevance",
            "sortOrder": "descending",
        }
        headers = {"User-Agent": "ResearchCopilot/2.0"}

        if self._transport is not None:
            async with httpx.AsyncClient(timeout=DEFAULT_TIMEOUT, transport=self._transport) as client:
                xml_text = await fetch_text_with_retries(
                    client,
                    ARXIV_API_URL,
                    params=params,
                    headers=headers,
                    limiter=self.limiter,
                    sleeper=self._sleeper,
                    source_label=self.name,
                )
        else:
            loop_id = id(asyncio.get_running_loop())
            client = _SHARED_ARXIV_CLIENTS.get(loop_id)
            if client is None or client.is_closed:
                client = httpx.AsyncClient(timeout=DEFAULT_TIMEOUT)
                _SHARED_ARXIV_CLIENTS[loop_id] = client
            xml_text = await fetch_text_with_retries(
                client,
                ARXIV_API_URL,
                params=params,
                headers=headers,
                limiter=self.limiter,
                sleeper=self._sleeper,
                source_label=self.name,
            )

        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError as exc:
            raise SourceError("invalid_xml", "arxiv returned invalid Atom XML", retryable=False, status_kind="error") from exc

        eff_year = year_from
        if eff_year is None and from_date and len(from_date) >= 4:
            try:
                eff_year = int(from_date[:4])
            except ValueError:
                eff_year = None

        results: List[SourcePaper] = []
        for rank, entry in enumerate(root.findall("atom:entry", _ATOM_NS), start=1):
            title_el = entry.find("atom:title", _ATOM_NS)
            title = " ".join((title_el.text or "").split()) if title_el is not None else ""
            if not title:
                continue

            id_el = entry.find("atom:id", _ATOM_NS)
            entry_url = (id_el.text or "").strip() if id_el is not None else ""
            arxiv_id = normalize_arxiv_id(entry_url)

            pub_el = entry.find("atom:published", _ATOM_NS)
            pub_raw = (pub_el.text or "").strip() if pub_el is not None else ""
            pub_date = pub_raw[:10] if len(pub_raw) >= 10 else None
            year_val: Optional[int] = None
            if pub_raw and len(pub_raw) >= 4:
                try:
                    year_val = int(pub_raw[:4])
                except ValueError:
                    year_val = None

            if eff_year is not None and year_val is not None and year_val < eff_year:
                continue
            if from_date and pub_date and pub_date < from_date[:10]:
                continue

            abs_el = entry.find("atom:summary", _ATOM_NS)
            abstract = " ".join((abs_el.text or "").split()) if abs_el is not None else None

            authors: List[str] = []
            for a_el in entry.findall("atom:author", _ATOM_NS):
                n_el = a_el.find("atom:name", _ATOM_NS)
                if n_el is not None and (n_el.text or "").strip():
                    authors.append(n_el.text.strip())
                if len(authors) >= MAX_AUTHORS:
                    break

            doi_el = entry.find("arxiv:doi", _ATOM_NS)
            doi = normalize_doi(doi_el.text if doi_el is not None else None)

            pdf_url: Optional[str] = None
            for link_el in entry.findall("atom:link", _ATOM_NS):
                if link_el.attrib.get("title") == "pdf" or link_el.attrib.get("type") == "application/pdf":
                    pdf_url = link_el.attrib.get("href") or None
                    break
            if not pdf_url and arxiv_id:
                pdf_url = f"https://arxiv.org/pdf/{arxiv_id}.pdf"

            results.append(
                SourcePaper(
                    source=self.name,
                    source_id=str(arxiv_id or entry_url or title[:64]),
                    title=title,
                    abstract=abstract or None,
                    year=year_val,
                    published_date=pub_date,
                    authors=authors,
                    venue="arXiv",
                    doi=doi,
                    arxiv_id=arxiv_id,
                    openalex_id=None,
                    url=entry_url or (f"https://arxiv.org/abs/{arxiv_id}" if arxiv_id else None),
                    pdf_url=pdf_url,
                    citation_count=None,
                    kind="paper",
                    query=query,
                    rank=rank,
                    sources=[self.name],
                    abstract_is_snippet=False,
                )
            )
            if len(results) >= capped:
                break
        return results
